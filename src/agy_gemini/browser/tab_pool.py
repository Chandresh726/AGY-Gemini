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
from agy_gemini.core import config, winplat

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


# ---------------------------------------------------------------- Tab create/close (sole owner)
def close_cdp_target(target_id: str, port: int | None = None) -> bool:
    """Close a Chromium target, anchoring ``about:blank`` first when it is the last remaining tab."""
    if not target_id:
        return False
    p = port if port is not None else config.cdp_port()
    try:
        with config.file_lock(config.STATE_DIR / "chrome-close.lock", timeout=5.0):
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


def forget_session_tab(chat_url: str | None) -> None:
    cid = conversation_id(chat_url or "") or (chat_url or "").strip()
    if not cid:
        return
    try:
        with config.file_lock(config.SESSION_TABS_FILE.with_suffix(".lock")):
            tabs = read_session_tabs()
            if cid in tabs:
                tabs.pop(cid, None)
                write_session_tabs(tabs)
    except (OSError, TimeoutError, ValueError):
        pass


def close_chat_tabs(chat_url: str | None, *, skip_targets: set[str] | None = None) -> int:
    wanted = conversation_id(chat_url or "")
    if not wanted:
        return 0
    skip = skip_targets or set()
    all_pages = launcher.cdp_pages()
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
            cdp.create_tab(config.cdp_port(), "about:blank", timeout=5.0)
        except cdp.CDPError:
            to_close = to_close[:-1]
            kept_protected = True
    for tid in to_close:
        close_cdp_target(tid)
    if not kept_protected:
        forget_session_tab(wanted)
    return len(to_close)


def open_tab(url: str, session: str = "agyg-open", timeout: int = 30) -> subprocess.CompletedProcess:
    del session
    try:
        tid, _ = cdp.create_tab(config.cdp_port(), url, timeout=float(timeout))
        return subprocess.CompletedProcess(["cdp", "tab", "new", url], 0, tid, "")
    except cdp.CDPError as exc:
        return subprocess.CompletedProcess(["cdp", "tab", "new", url], 1, "", str(exc))


# ---------------------------------------------------------------- Warm tab & LRU session tab pools
def read_warm_state() -> dict:
    data = config.read_json(config.WARM_TAB_FILE, {})
    return data if isinstance(data, dict) else {}


def write_warm_state(data: dict) -> None:
    config.write_json(config.WARM_TAB_FILE, data, fsync=False)


def read_session_tabs() -> dict:
    data = config.read_json(config.SESSION_TABS_FILE, {})
    return data if isinstance(data, dict) else {}


def write_session_tabs(data: dict) -> None:
    config.write_json(config.SESSION_TABS_FILE, data, fsync=False)


def claim_warm_tab(account: str = "", owner: str = "") -> bool:
    if not config.warm_tab_enabled() or not launcher.cdp_up():
        return False
    want_acct = (account or config.setting("AGY_GEMINI_ACCOUNT").strip()).strip().lower()
    now = time.time()
    try:
        with config.file_lock(config.WARM_TAB_FILE.with_suffix(".lock")):
            st = read_warm_state()
            if not st or (st.get("busy") and winplat.pid_alive(int(st.get("pid") or 0))):
                return False
            if now - float(st.get("created") or 0) > _WARM_MAX_AGE or (st.get("account") or "").strip().lower() != want_acct:
                return False
            tab = next((p for p in launcher.cdp_pages() if p.get("id") == str(st.get("target_id") or "")), None)
            if not tab or not _is_blank_gemini_url(str(tab.get("url") or "")):
                config.WARM_TAB_FILE.unlink(missing_ok=True)
                return False
            st.update({"busy": True, "pid": os.getpid(), "owner": owner or f"pid-{os.getpid()}"})
            write_warm_state(st)
            return True
    except (OSError, TimeoutError, ValueError):
        return False


def claimed_warm_target_id(owner: str = "") -> str:
    st = read_warm_state()
    return "" if (not st or (owner and st.get("owner") != owner)) else str(st.get("target_id") or "")


def release_warm_tab(*, owner: str = "", discard: bool = False) -> None:
    try:
        with config.file_lock(config.WARM_TAB_FILE.with_suffix(".lock")):
            st = read_warm_state()
            if not st or (owner and st.get("owner") != owner):
                return
            if discard:
                close_cdp_target(str(st.get("target_id") or ""))
            config.WARM_TAB_FILE.unlink(missing_ok=True)
    except (OSError, TimeoutError, ValueError, subprocess.SubprocessError):
        pass


def find_open_chat_target(chat_url: str) -> str | None:
    cid = conversation_id(chat_url or "")
    if not cid or not launcher.cdp_up():
        return None
    return next(
        (str(p.get("id") or "") for p in launcher.cdp_pages()
         if conversation_id(str(p.get("url") or "")) == cid and p.get("id")),
        None,
    )


def record_session_tab(chat_url: str, target_id: str) -> None:
    cid = conversation_id(chat_url or "")
    if not cid or not target_id:
        return
    try:
        with config.file_lock(config.SESSION_TABS_FILE.with_suffix(".lock")):
            tabs = read_session_tabs()
            tabs[cid] = {"target_id": target_id, "url": chat_url, "ts": time.time()}
            if len(tabs) > _MAX_KEPT_SESSION_TABS:
                protected = config.active_tab_targets()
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
                        close_cdp_target(old_tid)
            write_session_tabs(tabs)
    except (OSError, TimeoutError, ValueError):
        pass


def _prewarm_in_progress() -> bool:
    try:
        with config.file_lock(config.CACHE_DIR / "warm-prewarm.lock", blocking=False):
            return False
    except (BlockingIOError, TimeoutError):
        return True
    except OSError:
        return False


def prune_idle_tabs() -> None:
    pid = config.read_pid(config.BROWSER_PID)
    if not pid or not winplat.pid_alive(pid):
        return
    if (config.CACHE_DIR / "verify-visible.flag").exists():
        return
    protected = config.active_tab_targets()
    pages = launcher.cdp_pages()
    closed_ids: set[str] = set()
    try:
        with config.file_lock(config.SESSION_TABS_FILE.with_suffix(".lock")):
            tabs = read_session_tabs()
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
                        if close_cdp_target(tid):
                            open_ids.discard(tid)
                            closed_ids.add(tid)
                            tabs.pop(cid, None)
                            changed = True
                if changed:
                    write_session_tabs(tabs)
    except (OSError, TimeoutError, ValueError):
        pass
    try:
        with config.file_lock(config.WARM_TAB_FILE.with_suffix(".lock")):
            remaining_pages = [p for p in pages if str(p.get("id") or "") not in closed_ids]
            state = read_warm_state()
            if state.get("busy") and winplat.pid_alive(int(state.get("pid") or 0)):
                return
            prewarming = _prewarm_in_progress()
            empty = [p for p in remaining_pages if p.get("url") == "about:blank" or _is_blank_gemini_url(str(p.get("url") or ""))]
            keep = next((p for p in empty if p.get("id") == state.get("target_id")), None)
            if not keep and len(empty) == len(remaining_pages):
                keep = next((p for p in empty if p.get("url") == "about:blank"), None) or next(iter(empty), None)
            for tab in empty:
                tid = str(tab.get("id") or "")
                if prewarming and _is_blank_gemini_url(str(tab.get("url") or "")):
                    continue
                if tab is not keep and tid not in protected:
                    close_cdp_target(tid)
    except (OSError, TimeoutError):
        pass


def is_verification_url(url: str) -> bool:
    return isinstance(url, str) and bool(_GOOGLE_VERIFICATION_URL_RE.match(url))


def verification_active() -> bool:
    """Return True when a Google browser verification challenge or recovery lock is active."""
    lock_path = config.CACHE_DIR / "verification.lock"
    try:
        with config.file_lock(lock_path, blocking=False):
            pass
    except (BlockingIOError, TimeoutError):
        return True
    except OSError:
        pass
    if launcher.cdp_up():
        try:
            for page in launcher.cdp_pages():
                if is_verification_url(str(page.get("url") or "")):
                    return True
        except Exception:
            pass
    return False


def new_tab_cooldown_remaining() -> float:
    """Return seconds remaining on AGY_GEMINI_NEW_TAB_COOLDOWN (0.0 if ready)."""
    cooldown = config.new_tab_cooldown()
    if cooldown <= 0:
        return 0.0
    stamp = config.CACHE_DIR / "last-new-tab.ts"
    try:
        if stamp.exists():
            rem = cooldown - (time.time() - float(stamp.read_text(encoding="utf-8").strip()))
            if rem > 0:
                return min(rem, cooldown)
    except (OSError, ValueError):
        pass
    return 0.0


def mark_new_tab_opened() -> None:
    try:
        config.write_private(config.CACHE_DIR / "last-new-tab.ts", f"{time.time():.3f}\n", fsync=False)
    except OSError:
        pass


def pace_new_tab(*, abort_fn: Callable[[], bool] | None = None) -> bool:
    """Enforce AGY_GEMINI_NEW_TAB_COOLDOWN across all Gemini tab opens.

    Returns False if aborted via ``abort_fn`` before the cooldown elapsed.
    """
    wait = new_tab_cooldown_remaining()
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
    mark_new_tab_opened()
    return True


def open_gemini_tab_count(*, exclude_warm: bool = True) -> int:
    """Count open gemini.google.com tabs, optionally excluding an idle blank warm tab."""
    if not launcher.cdp_up():
        return 0
    warm_tid = ""
    if exclude_warm:
        st = read_warm_state()
        if st and not (st.get("busy") and winplat.pid_alive(int(st.get("pid") or 0))):
            warm_tid = str(st.get("target_id") or "")
    count = 0
    for page in launcher.cdp_pages():
        url = str(page.get("url") or "")
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        if host != "gemini.google.com":
            continue
        if exclude_warm and warm_tid and str(page.get("id") or "") == warm_tid and _is_blank_gemini_url(url):
            continue
        count += 1
    return count


def prewarm_tab(account: str | None = None, *, sync: bool = False) -> bool:
    if not config.warm_tab_enabled() or not launcher.cdp_up() or verification_active():
        return False
    acct = (config.setting("AGY_GEMINI_ACCOUNT").strip() if account is None else account).strip()
    prewarm_lock = config.CACHE_DIR / "warm-prewarm.lock"
    if not sync:
        if _prewarm_in_progress():
            return False
        log_fd = None
        try:
            try:
                log_fd = config.open_log_file(config.HOUSEKEEPING_LOG, 1 * 1024 * 1024)
            except OSError:
                log_fd = None
            argv = [winplat.pythonw_executable(config.BRIDGE_CMD[0]), *config.BRIDGE_CMD[1:],
                    "--prewarm", *(["--account", acct] if acct else [])]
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
            with config.file_lock(config.WARM_TAB_FILE.with_suffix(".lock")):
                st = read_warm_state()
                if st:
                    if st.get("busy") and winplat.pid_alive(int(st.get("pid") or 0)):
                        return False
                    tab = next((p for p in launcher.cdp_pages() if p.get("id") == st.get("target_id")), None)
                    if tab and _is_blank_gemini_url(str(tab.get("url") or "")):
                        if (st.get("account") or "").strip().lower() == acct.lower():
                            return True
                        close_cdp_target(str(tab["id"]))
                        config.WARM_TAB_FILE.unlink(missing_ok=True)
            if not pace_new_tab(abort_fn=lambda: not config.warm_tab_enabled() or verification_active()):
                return False
            if not config.warm_tab_enabled() or not launcher.cdp_up() or verification_active():
                return False
            before = {p.get("id") for p in launcher.cdp_pages()}
            from agy_gemini.browser import chrome

            br = chrome.Browser(session=WARM_SESSION)
            keep_target = False
            try:
                br.run("tab", "new", gemini_chat_url(acct), check=False, timeout=30)
                br.wait_fn(_PREWARM_READY_JS, 25000)
                landed = br.run("get", "url", check=False) or ""
                if is_verification_url(landed):
                    return False
                target_id = br.target_id or ""
                if not target_id:
                    new_tabs = [p for p in launcher.cdp_pages() if p.get("id") not in before and _is_blank_gemini_url(str(p.get("url") or ""))]
                    if not new_tabs:
                        return False
                    target_id = str(new_tabs[-1]["id"])
                with config.file_lock(config.WARM_TAB_FILE.with_suffix(".lock")):
                    live_pages = launcher.cdp_pages()
                    if not any(p.get("id") == target_id for p in live_pages):
                        return False
                    existing = read_warm_state()
                    if existing:
                        if existing.get("busy") and winplat.pid_alive(int(existing.get("pid") or 0)):
                            return False
                        ex_tab = next((p for p in live_pages if p.get("id") == existing.get("target_id")), None)
                        if ex_tab and _is_blank_gemini_url(str(ex_tab.get("url") or "")) and (existing.get("account") or "").strip().lower() == acct.lower():
                            return True
                    write_warm_state({"session": WARM_SESSION, "target_id": target_id, "account": acct,
                                      "created": time.time(), "busy": False, "pid": 0, "owner": ""})
                    keep_target = True
                return True
            finally:
                br.close(close_target=not keep_target)
    except (BlockingIOError, TimeoutError):
        return False
    except Exception:
        return False
