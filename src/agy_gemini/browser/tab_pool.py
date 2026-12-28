"""Tab lifecycle, universal last-tab close guard, warm-tab pool, and LRU session-tab pool."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path

from agy_gemini.browser import cdp, gemini_dom, launcher
from agy_gemini.core import accounts, config, winplat

WARM_SESSION = "agyg-warm"
_WARM_MAX_AGE = 30 * 60
_MAX_KEPT_SESSION_TABS = 4
_GOOGLE_VERIFICATION_URL_RE = re.compile(r"^https://(?:www\.)?google\.[^/]+/sorry(?:[/?#]|$)")
_PREWARM_READY_JS = f"({gemini_dom.EDITOR_READY_JS}) || /^https:\\/\\/(?:www\\.)?google\\.[^/]+\\/sorry(?:[/?#]|$)/.test(location.href)"


def normalize_url(url: str | None) -> str:
    if not url:
        return ""
    p = urllib.parse.urlsplit(str(url).strip())
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path.rstrip("/"), "", ""))


def browser_session(project: Path, run_key: str | None = None) -> str:
    base = str(Path(project).resolve())
    if run_key:
        return "agyg-" + hashlib.sha1(f"{base}|{run_key}".encode()).hexdigest()[:10]
    return "agyg-" + hashlib.sha1(base.encode()).hexdigest()[:8]


def _is_blank_gemini_url(url: str) -> bool:
    p = urllib.parse.urlsplit(url or "")
    return p.netloc.lower() == "gemini.google.com" and bool(re.fullmatch(r"(?:/u/\d+)?/app/?", p.path or ""))


def with_ui_lang(url: str) -> str:
    lang = config.setting("AGY_GEMINI_UI_LANG").strip()
    if not lang or not url:
        return url
    p = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qsl(p.query, keep_blank_values=True)
    if any(k == "hl" for k, _ in q):
        return url
    q.append(("hl", lang))
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, urllib.parse.urlencode(q), p.fragment))


def gemini_chat_url(account: str) -> str:
    base = f"https://gemini.google.com/app?authuser={urllib.parse.quote(account)}" if account else "https://gemini.google.com/app"
    return with_ui_lang(base)


def conversation_id(url: str) -> str | None:
    m = re.fullmatch(r"https://gemini\.google\.com/(?:u/\d+/)?app/([0-9a-f]+)/?(?:[?#][^\s]*)?", url)
    return m.group(1) if m else None


def _ctx(acct: accounts.AccountContext | str | None = None) -> accounts.AccountContext | None:
    return accounts.resolve_account(acct) if acct is not None else None


def _warm_file(ctx: accounts.AccountContext | None) -> Path:
    return ctx.warm_tab_file if ctx is not None else config.WARM_TAB_FILE


def _session_tabs_file(ctx: accounts.AccountContext | None) -> Path:
    return ctx.session_tabs_file if ctx is not None else config.SESSION_TABS_FILE


def _cdp_up(ctx: accounts.AccountContext | None) -> bool:
    return launcher.cdp_up(acct=ctx) if ctx is not None else launcher.cdp_up()


def _cdp_pages(ctx: accounts.AccountContext | None) -> list[dict]:
    return launcher.cdp_pages(acct=ctx) if ctx is not None else launcher.cdp_pages()


# ---------------------------------------------------------------- Tab create/close (sole owner)
def close_cdp_target(
    target_id: str,
    port: int | None = None,
    *,
    acct: accounts.AccountContext | str | None = None,
) -> bool:
    """Close a Chromium target, anchoring ``about:blank`` first when it is the last remaining tab."""
    if not target_id:
        return False
    ctx = _ctx(acct)
    p = port if port is not None else (ctx.cdp_port if ctx is not None else config.cdp_port())
    if ctx is not None and not ctx.is_primary:
        ctx.cache_dir.mkdir(parents=True, exist_ok=True)
        lock_file = ctx.lock_path("chrome-close.lock")
    else:
        lock_file = config.STATE_DIR / "chrome-close.lock"
    try:
        with config.file_lock(lock_file, timeout=5.0):
            pages = launcher.cdp_pages(p)
            if not pages:
                return False
            if len(pages) == 1 and str(pages[0].get("id") or "") == target_id:
                # Never close the last remaining tab in Chrome (closing it exits the browser process).
                try:
                    cdp.create_tab(p, "about:blank", timeout=5.0)
                except cdp.CDPError:
                    return False
            return cdp.close_tab(p, target_id, timeout=2.5)
    except (OSError, TimeoutError):
        return False


def forget_session_tab(chat_url: str | None, *, acct: accounts.AccountContext | str | None = None) -> None:
    cid = conversation_id(chat_url or "") or (chat_url or "").strip()
    if not cid:
        return
    ctx = _ctx(acct)
    st_file = _session_tabs_file(ctx)
    try:
        with config.file_lock(st_file.with_suffix(".lock")):
            tabs = read_session_tabs(acct=ctx) if ctx is not None else read_session_tabs()
            if cid in tabs:
                tabs.pop(cid, None)
                if ctx is not None:
                    write_session_tabs(tabs, acct=ctx)
                else:
                    write_session_tabs(tabs)
    except (OSError, TimeoutError, ValueError):
        pass


def close_chat_tabs(
    chat_url: str | None,
    *,
    skip_targets: set[str] | None = None,
    acct: accounts.AccountContext | str | None = None,
) -> int:
    wanted = conversation_id(chat_url or "")
    if not wanted:
        return 0
    ctx = _ctx(acct)
    port = ctx.cdp_port if ctx is not None else config.cdp_port()
    skip = skip_targets or set()
    all_pages = _cdp_pages(ctx)
    hits = [t for t in all_pages if conversation_id(str(t.get("url") or "")) == wanted]
    to_close: list[str] = []
    kept_protected = False
    for t in hits:
        tid = str(t.get("id") or "")
        if tid and tid in skip:
            kept_protected = True
            continue
        if tid:
            to_close.append(tid)
    if to_close and len(all_pages) - len(to_close) < 1:
        # Never close the last remaining tab in Chrome (closing it exits the browser process).
        try:
            cdp.create_tab(port, "about:blank", timeout=5.0)
        except cdp.CDPError:
            to_close = to_close[:-1]
            kept_protected = True
    for tid in to_close:
        if ctx is not None:
            close_cdp_target(tid, acct=ctx)
        else:
            close_cdp_target(tid)
    if not kept_protected:
        if ctx is not None:
            forget_session_tab(wanted, acct=ctx)
        else:
            forget_session_tab(wanted)
    return len(to_close)


def open_tab(
    url: str,
    session: str = "agyg-open",
    timeout: int = 30,
    *,
    acct: accounts.AccountContext | str | None = None,
) -> subprocess.CompletedProcess:
    del session
    ctx = _ctx(acct)
    port = ctx.cdp_port if ctx is not None else config.cdp_port()
    try:
        tid, _ = cdp.create_tab(port, url, timeout=float(timeout))
        return subprocess.CompletedProcess(["cdp", "tab", "new", url], 0, tid, "")
    except cdp.CDPError as exc:
        return subprocess.CompletedProcess(["cdp", "tab", "new", url], 1, "", str(exc))


# ---------------------------------------------------------------- Warm tab & LRU session tab pools
def read_warm_state(*, acct: accounts.AccountContext | str | None = None) -> dict:
    data = config.read_json(_warm_file(_ctx(acct)), {})
    return data if isinstance(data, dict) else {}


def write_warm_state(data: dict, *, acct: accounts.AccountContext | str | None = None) -> None:
    config.write_json(_warm_file(_ctx(acct)), data, fsync=False)


def read_session_tabs(*, acct: accounts.AccountContext | str | None = None) -> dict:
    data = config.read_json(_session_tabs_file(_ctx(acct)), {})
    return data if isinstance(data, dict) else {}


def write_session_tabs(data: dict, *, acct: accounts.AccountContext | str | None = None) -> None:
    config.write_json(_session_tabs_file(_ctx(acct)), data, fsync=False)


def claim_warm_tab(
    account: str = "",
    owner: str = "",
    *,
    acct: accounts.AccountContext | str | None = None,
) -> bool:
    ctx = _ctx(acct)
    if not config.warm_tab_enabled() or not _cdp_up(ctx):
        return False
    want_acct = (
        account or (ctx.email if ctx is not None else config.setting("AGY_GEMINI_ACCOUNT").strip())
    ).strip().lower()
    warm_path = _warm_file(ctx)
    now = time.time()
    try:
        with config.file_lock(warm_path.with_suffix(".lock")):
            st = read_warm_state(acct=ctx) if ctx is not None else read_warm_state()
            if not st or (st.get("busy") and winplat.pid_alive(int(st.get("pid") or 0))):
                return False
            if now - float(st.get("created") or 0) > _WARM_MAX_AGE or (st.get("account") or "").strip().lower() != want_acct:
                return False
            tab = next((p for p in _cdp_pages(ctx) if p.get("id") == str(st.get("target_id") or "")), None)
            if not tab or not _is_blank_gemini_url(str(tab.get("url") or "")):
                warm_path.unlink(missing_ok=True)
                return False
            st.update({"busy": True, "pid": os.getpid(), "owner": owner or f"pid-{os.getpid()}"})
            if ctx is not None:
                write_warm_state(st, acct=ctx)
            else:
                write_warm_state(st)
            return True
    except (OSError, TimeoutError, ValueError):
        return False


def claimed_warm_target_id(owner: str = "", *, acct: accounts.AccountContext | str | None = None) -> str:
    ctx = _ctx(acct)
    st = read_warm_state(acct=ctx) if ctx is not None else read_warm_state()
    return "" if (not st or (owner and st.get("owner") != owner)) else str(st.get("target_id") or "")


def release_warm_tab(
    *,
    owner: str = "",
    discard: bool = False,
    acct: accounts.AccountContext | str | None = None,
) -> None:
    ctx = _ctx(acct)
    warm_path = _warm_file(ctx)
    try:
        with config.file_lock(warm_path.with_suffix(".lock")):
            st = read_warm_state(acct=ctx) if ctx is not None else read_warm_state()
            if not st or (owner and st.get("owner") != owner):
                return
            if discard:
                tid = str(st.get("target_id") or "")
                if ctx is not None:
                    close_cdp_target(tid, acct=ctx)
                else:
                    close_cdp_target(tid)
            warm_path.unlink(missing_ok=True)
    except (OSError, TimeoutError, ValueError, subprocess.SubprocessError):
        pass


def find_open_chat_target(chat_url: str, *, acct: accounts.AccountContext | str | None = None) -> str | None:
    cid = conversation_id(chat_url or "")
    ctx = _ctx(acct)
    if not cid or not _cdp_up(ctx):
        return None
    return next(
        (str(p.get("id") or "") for p in _cdp_pages(ctx)
         if conversation_id(str(p.get("url") or "")) == cid and p.get("id")),
        None,
    )


def record_session_tab(
    chat_url: str,
    target_id: str,
    *,
    acct: accounts.AccountContext | str | None = None,
) -> None:
    cid = conversation_id(chat_url or "")
    if not cid or not target_id:
        return
    ctx = _ctx(acct)
    st_file = _session_tabs_file(ctx)
    try:
        with config.file_lock(st_file.with_suffix(".lock")):
            tabs = read_session_tabs(acct=ctx) if ctx is not None else read_session_tabs()
            tabs[cid] = {"target_id": target_id, "url": chat_url, "ts": time.time()}
            if len(tabs) > _MAX_KEPT_SESSION_TABS:
                protected = config.active_tab_targets(account_id=ctx.id) if ctx is not None else config.active_tab_targets()
                protected.add(target_id)
                idle = [
                    (old_cid, info)
                    for old_cid, info in sorted(tabs.items(), key=lambda kv: float((kv[1] or {}).get("ts") or 0))
                    if str((info or {}).get("target_id") or "") not in protected
                ]
                excess = len(tabs) - _MAX_KEPT_SESSION_TABS
                for old_cid, info in idle[:excess]:
                    tabs.pop(old_cid, None)
                    old_tid = str((info or {}).get("target_id") or "")
                    if old_tid and old_tid != target_id:
                        if ctx is not None:
                            close_cdp_target(old_tid, acct=ctx)
                        else:
                            close_cdp_target(old_tid)
            if ctx is not None:
                write_session_tabs(tabs, acct=ctx)
            else:
                write_session_tabs(tabs)
    except (OSError, TimeoutError, ValueError):
        pass


def _prewarm_in_progress(*, acct: accounts.AccountContext | str | None = None) -> bool:
    ctx = _ctx(acct)
    lock_path = ctx.lock_path("warm-prewarm.lock") if ctx is not None else (config.CACHE_DIR / "warm-prewarm.lock")
    try:
        with config.file_lock(lock_path, blocking=False):
            return False
    except (BlockingIOError, TimeoutError):
        return True
    except OSError:
        return False


def prune_idle_tabs(*, acct: accounts.AccountContext | str | None = None) -> None:
    ctx = _ctx(acct)
    pid_file = ctx.browser_pid if ctx is not None else config.BROWSER_PID
    pid = config.read_pid(pid_file)
    if not pid or not winplat.pid_alive(pid):
        return
    verify_flag = ctx.verify_flag if ctx is not None else (config.CACHE_DIR / "verify-visible.flag")
    if verify_flag.exists():
        return
    protected = config.active_tab_targets(account_id=ctx.id) if ctx is not None else config.active_tab_targets()
    pages = _cdp_pages(ctx)
    closed_ids: set[str] = set()
    st_file = _session_tabs_file(ctx)
    warm_file = _warm_file(ctx)
    try:
        with config.file_lock(st_file.with_suffix(".lock")):
            tabs = read_session_tabs(acct=ctx) if ctx is not None else read_session_tabs()
            if tabs:
                now, ttl = time.time(), config.session_tab_ttl()
                open_ids = {str(p.get("id") or "") for p in pages}
                changed = False
                for cid, info in list(tabs.items()):
                    tid, ts = str((info or {}).get("target_id") or ""), float((info or {}).get("ts") or 0)
                    if not tid or tid not in open_ids:
                        tabs.pop(cid, None)
                        changed = True
                    elif tid not in protected and now - ts > ttl:
                        closed = close_cdp_target(tid, acct=ctx) if ctx is not None else close_cdp_target(tid)
                        if closed:
                            open_ids.discard(tid)
                            closed_ids.add(tid)
                            tabs.pop(cid, None)
                            changed = True
                if changed:
                    if ctx is not None:
                        write_session_tabs(tabs, acct=ctx)
                    else:
                        write_session_tabs(tabs)
    except (OSError, TimeoutError, ValueError):
        pass
    try:
        with config.file_lock(warm_file.with_suffix(".lock")):
            remaining_pages = [p for p in pages if str(p.get("id") or "") not in closed_ids]
            state = read_warm_state(acct=ctx) if ctx is not None else read_warm_state()
            if state.get("busy") and winplat.pid_alive(int(state.get("pid") or 0)):
                return
            prewarming = _prewarm_in_progress(acct=ctx) if ctx is not None else _prewarm_in_progress()
            empty = [p for p in remaining_pages if p.get("url") == "about:blank" or _is_blank_gemini_url(str(p.get("url") or ""))]
            keep = next((p for p in empty if p.get("id") == state.get("target_id")), None)
            if not keep and len(empty) == len(remaining_pages):
                keep = next((p for p in empty if p.get("url") == "about:blank"), None) or next(iter(empty), None)
            for tab in empty:
                tid = str(tab.get("id") or "")
                if prewarming and _is_blank_gemini_url(str(tab.get("url") or "")):
                    continue
                if tab is not keep and tid not in protected:
                    if ctx is not None:
                        close_cdp_target(tid, acct=ctx)
                    else:
                        close_cdp_target(tid)
    except (OSError, TimeoutError):
        pass


def is_verification_url(url: str) -> bool:
    return isinstance(url, str) and bool(_GOOGLE_VERIFICATION_URL_RE.match(url))


def verification_active(*, acct: accounts.AccountContext | str | None = None) -> bool:
    """Return True when a Google browser verification challenge or recovery lock is active."""
    ctx = _ctx(acct)
    lock_path = ctx.lock_path("verification.lock") if ctx is not None else (config.CACHE_DIR / "verification.lock")
    try:
        with config.file_lock(lock_path, blocking=False):
            pass
    except (BlockingIOError, TimeoutError):
        return True
    except OSError:
        pass
    if _cdp_up(ctx):
        try:
            for page in _cdp_pages(ctx):
                if is_verification_url(str(page.get("url") or "")):
                    return True
        except Exception:
            pass
    return False


def new_tab_cooldown_remaining(*, acct: accounts.AccountContext | str | None = None) -> float:
    """Return seconds remaining on AGY_GEMINI_NEW_TAB_COOLDOWN (0.0 if ready)."""
    cooldown = config.new_tab_cooldown()
    if cooldown <= 0:
        return 0.0
    ctx = _ctx(acct)
    stamp = ctx.last_new_tab_file if ctx is not None else (config.CACHE_DIR / "last-new-tab.ts")
    try:
        if stamp.exists():
            rem = cooldown - (time.time() - float(stamp.read_text(encoding="utf-8").strip()))
            if rem > 0:
                return min(rem, cooldown)
    except (OSError, ValueError):
        pass
    return 0.0


def mark_new_tab_opened(*, acct: accounts.AccountContext | str | None = None) -> None:
    ctx = _ctx(acct)
    stamp = ctx.last_new_tab_file if ctx is not None else (config.CACHE_DIR / "last-new-tab.ts")
    try:
        config.write_private(stamp, f"{time.time():.3f}\n", fsync=False)
    except OSError:
        pass


def pace_new_tab(
    *,
    abort_fn: Callable[[], bool] | None = None,
    acct: accounts.AccountContext | str | None = None,
) -> bool:
    """Enforce AGY_GEMINI_NEW_TAB_COOLDOWN across all Gemini tab opens.

    Returns False if aborted via ``abort_fn`` before the cooldown elapsed.
    """
    ctx = _ctx(acct)
    wait = new_tab_cooldown_remaining(acct=ctx) if ctx is not None else new_tab_cooldown_remaining()
    if wait > 0:
        if abort_fn is None:
            time.sleep(wait)
        else:
            deadline = time.monotonic() + wait
            while True:
                if abort_fn():
                    return False
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                time.sleep(min(0.5, left))
    if abort_fn and abort_fn():
        return False
    if ctx is not None:
        mark_new_tab_opened(acct=ctx)
    else:
        mark_new_tab_opened()
    return True


def open_gemini_tab_count(
    *,
    exclude_warm: bool = True,
    acct: accounts.AccountContext | str | None = None,
) -> int:
    """Count open gemini.google.com tabs, optionally excluding an idle blank warm tab."""
    ctx = _ctx(acct)
    if not _cdp_up(ctx):
        return 0
    warm_tid = ""
    if exclude_warm:
        st = read_warm_state(acct=ctx) if ctx is not None else read_warm_state()
        if st and not (st.get("busy") and winplat.pid_alive(int(st.get("pid") or 0))):
            warm_tid = str(st.get("target_id") or "")
    count = 0
    for page in _cdp_pages(ctx):
        url = str(page.get("url") or "")
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        if host != "gemini.google.com":
            continue
        if exclude_warm and warm_tid and str(page.get("id") or "") == warm_tid and _is_blank_gemini_url(url):
            continue
        count += 1
    return count


def prewarm_tab(
    account: str | None = None,
    *,
    sync: bool = False,
    acct: accounts.AccountContext | str | None = None,
) -> bool:
    ctx = _ctx(acct)
    verifying = verification_active(acct=ctx) if ctx is not None else verification_active()
    if not config.warm_tab_enabled() or not _cdp_up(ctx) or verifying:
        return False
    acct_email = (
        (ctx.email if ctx is not None else config.setting("AGY_GEMINI_ACCOUNT").strip())
        if account is None
        else account
    ).strip()
    prewarm_lock = ctx.lock_path("warm-prewarm.lock") if ctx is not None else (config.CACHE_DIR / "warm-prewarm.lock")
    warm_file = _warm_file(ctx)
    if not sync:
        if (_prewarm_in_progress(acct=ctx) if ctx is not None else _prewarm_in_progress()):
            return False
        log_fd = None
        try:
            try:
                log_fd = config.open_log_file(config.HOUSEKEEPING_LOG, 1 * 1024 * 1024)
            except OSError:
                log_fd = None
            argv = [winplat.pythonw_executable(config.BRIDGE_CMD[0]), *config.BRIDGE_CMD[1:],
                    "--prewarm", *(["--account", acct_email] if acct_email else [])]
            if ctx is not None and not ctx.is_primary:
                argv.extend(["--account-id", ctx.id])
            winplat.popen_detached(argv, stdout=subprocess.DEVNULL,
                                   stderr=log_fd if log_fd is not None else subprocess.DEVNULL,
                                   stdin=subprocess.DEVNULL, env=launcher.browser_env(), breakaway=True)
            return True
        except OSError:
            return False
        finally:
            if log_fd is not None:
                try:
                    os.close(log_fd)
                except OSError:
                    pass
    try:
        with config.file_lock(prewarm_lock, blocking=False):
            with config.file_lock(warm_file.with_suffix(".lock")):
                st = read_warm_state(acct=ctx) if ctx is not None else read_warm_state()
                if st:
                    if st.get("busy") and winplat.pid_alive(int(st.get("pid") or 0)):
                        return False
                    tab = next((p for p in _cdp_pages(ctx) if p.get("id") == st.get("target_id")), None)
                    if tab and _is_blank_gemini_url(str(tab.get("url") or "")):
                        if (st.get("account") or "").strip().lower() == acct_email.lower():
                            return True
                        if ctx is not None:
                            close_cdp_target(str(tab["id"]), acct=ctx)
                        else:
                            close_cdp_target(str(tab["id"]))
                        warm_file.unlink(missing_ok=True)
            abort = lambda: not config.warm_tab_enabled() or (verification_active(acct=ctx) if ctx is not None else verification_active())  # noqa: E731
            paced = pace_new_tab(abort_fn=abort, acct=ctx) if ctx is not None else pace_new_tab(abort_fn=abort)
            if not paced:
                return False
            if not config.warm_tab_enabled() or not _cdp_up(ctx) or (verification_active(acct=ctx) if ctx is not None else verification_active()):
                return False
            before = {p.get("id") for p in _cdp_pages(ctx)}
            from agy_gemini.browser import chrome

            br = chrome.Browser(session=WARM_SESSION, acct=ctx) if ctx is not None else chrome.Browser(session=WARM_SESSION)
            keep_target = False
            try:
                br.run("tab", "new", gemini_chat_url(acct_email), check=False, timeout=30)
                br.wait_fn(_PREWARM_READY_JS, 25000)
                landed = br.run("get", "url", check=False) or ""
                if is_verification_url(landed):
                    return False
                target_id = br.target_id or ""
                if not target_id:
                    new_tabs = [p for p in _cdp_pages(ctx) if p.get("id") not in before and _is_blank_gemini_url(str(p.get("url") or ""))]
                    if not new_tabs:
                        return False
                    target_id = str(new_tabs[-1]["id"])
                with config.file_lock(warm_file.with_suffix(".lock")):
                    live_pages = _cdp_pages(ctx)
                    if not any(p.get("id") == target_id for p in live_pages):
                        return False
                    existing = read_warm_state(acct=ctx) if ctx is not None else read_warm_state()
                    if existing:
                        if existing.get("busy") and winplat.pid_alive(int(existing.get("pid") or 0)):
                            return False
                        ex_tab = next((p for p in live_pages if p.get("id") == existing.get("target_id")), None)
                        if ex_tab and _is_blank_gemini_url(str(ex_tab.get("url") or "")) and (existing.get("account") or "").strip().lower() == acct_email.lower():
                            return True
                    payload = {"session": WARM_SESSION, "target_id": target_id, "account": acct_email,
                               "created": time.time(), "busy": False, "pid": 0, "owner": ""}
                    if ctx is not None:
                        write_warm_state(payload, acct=ctx)
                    else:
                        write_warm_state(payload)
                    keep_target = True
                return True
            finally:
                br.close(close_target=not keep_target)
    except (BlockingIOError, TimeoutError):
        return False
    except Exception:
        return False
