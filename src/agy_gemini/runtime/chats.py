"""Gemini web UI chat cleanup queue, idle TTL sweeper, and CDP deletion engine."""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path

from agy_gemini.browser import chrome
from agy_gemini.core import accounts, config, winplat

_MAX_ATTEMPTS = 5
_DELETE_SESSION = "agyg-chat-delete"

_CLICK_ACTIONS_MENU_JS = (
    '(()=>{const b=document.querySelector(\'button[aria-label*="conversation actions"]\');'
    'if(b&&!b.disabled){b.click();return true;}return false;})()'
)
_CLICK_DELETE_MENUITEM_JS = (
    '(()=>{const el=document.querySelector(\'[role="menuitem"][data-test-id="delete-button"]\')'
    '||[...document.querySelectorAll(\'[role="menuitem"]\')]'
    '.find(m=>m.offsetParent!==null&&/^delete$/i.test((m.innerText||"").trim()));'
    'if(el){el.click();return true;}return false;})()'
)
_CLICK_CONFIRM_DELETE_JS = (
    '(()=>{const btns=[...document.querySelectorAll(\'[role="dialog"] button, mat-dialog-container button\')];'
    'const b=btns.find(el=>el.offsetParent!==null&&!el.disabled&&/^delete$/i.test((el.innerText||"").trim()));'
    'if(b){b.click();return true;}return false;})()'
)
_CHAT_DELETED_JS = (
    '(()=>{const txt=(document.body?.innerText||"");'
    'if(/chat deleted|conversation deleted/i.test(txt))return true;'
    'const hasDlg=!!document.querySelector(\'[role="dialog"], mat-dialog-container\');'
    'const hasMenu=!!document.querySelector(\'button[aria-label*="conversation actions"]\');'
    'return !hasDlg && !hasMenu;})()'
)


def read_queue() -> dict[str, dict]:
    data = config.read_json(config.DELETE_QUEUE_FILE, {})
    return {str(k): v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def write_queue(data: dict[str, dict]) -> None:
    if not data:
        config.DELETE_QUEUE_FILE.unlink(missing_ok=True)
        return
    config.write_json(config.DELETE_QUEUE_FILE, data, fsync=False)


def item_account_id(item: dict) -> str:
    """Return the canonical account ID owning ``item`` (consistent with drain routing)."""
    ctx, missing = _resolve_item_account(item)
    if ctx is not None:
        return ctx.id
    if missing:
        return str((item or {}).get("account_id") or "").strip().lower()
    return accounts.PRIMARY_ACCOUNT_ID


def pending_count(*, account_id: str = "") -> int:
    q = read_queue()
    if not account_id:
        return len(q)
    matched = accounts.find_account(account_id)
    target_aid = matched.id if matched is not None else account_id.strip().lower()
    return sum(1 for entry in q.values() if isinstance(entry, dict) and item_account_id(entry) == target_aid)


def read_failed() -> dict[str, dict]:
    data = config.read_json(config.DELETE_FAILED_FILE, {})
    return {str(k): v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def write_failed(data: dict[str, dict]) -> None:
    if not data:
        config.DELETE_FAILED_FILE.unlink(missing_ok=True)
        return
    config.write_json(config.DELETE_FAILED_FILE, data, fsync=False)


def failed_count() -> int:
    return len(read_failed())


def requeue_failed(*, account_id: str = "") -> int:
    """Move dead-lettered chats back into the delete queue with reset attempt counts."""
    raw_filter = (account_id or "").strip()
    matched_filter = accounts.find_account(raw_filter) if raw_filter else None
    filter_aid = matched_filter.id if matched_filter is not None else raw_filter.lower()
    with config.file_lock(config.DELETE_QUEUE_FILE.with_suffix(".lock")):
        failed = read_failed()
        if not failed:
            return 0
        q = read_queue()
        remaining_failed: dict = {}
        now = round(time.time(), 1)
        moved = 0
        for cid, entry in failed.items():
            url = str(entry.get("url") or "")
            if not url or not chrome.conversation_id(url):
                continue
            if filter_aid and item_account_id(entry) != filter_aid:
                remaining_failed[cid] = entry
                continue
            if cid not in q:
                item: dict = {
                    "url": chrome.normalize_url(url),
                    "account": str(entry.get("account") or "").strip(),
                    "reason": str(entry.get("reason") or "retry").strip(),
                    "queued_at": now,
                    "attempts": 0,
                }
                if (aid := str(entry.get("account_id") or "").strip()):
                    item["account_id"] = aid
                q[cid] = item
                moved += 1
        write_queue(q)
        write_failed(remaining_failed)
    return moved


def enqueue_chat(url: str | None, *, account: str = "", account_id: str = "", reason: str = "") -> bool:
    if not url or not (cid := chrome.conversation_id(url)):
        return False
    with config.file_lock(config.DELETE_QUEUE_FILE.with_suffix(".lock")):
        q = read_queue()
        if cid in q:
            return False
        item: dict = {
            "url": chrome.normalize_url(url),
            "account": (account or "").strip(),
            "reason": (reason or "").strip(),
            "queued_at": round(time.time(), 1),
            "attempts": 0,
        }
        if (aid := (account_id or "").strip()):
            item["account_id"] = aid
        q[cid] = item
        write_queue(q)
    return True


def enqueue_session_chats(data: dict | None, *, reason: str = "") -> int:
    if not isinstance(data, dict):
        return 0
    account = str(data.get("chat_account") or "").strip()
    account_id = str(data.get("chat_account_id") or "").strip()
    urls = [*([] if not (isinstance(data.get("chat"), str) and data["chat"]) else [data["chat"]]),
            *(u for u in (data.get("prior_chats") or ()) if isinstance(u, str) and u)]
    return sum(1 for u in urls if enqueue_chat(u, account=account, account_id=account_id, reason=reason))


def _iter_session_files() -> list[Path]:
    try:
        return sorted(config.SESS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return []


def tracked_session_chats() -> list[dict]:
    items, seen = [], set()
    for fp in _iter_session_files():
        try:
            st, data = fp.stat(), json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        account = str(data.get("chat_account") or "").strip()
        account_id = str(data.get("chat_account_id") or "").strip()
        for field, is_prior in (("chat", False), ("prior_chats", True)):
            raw = data.get(field)
            urls = raw if isinstance(raw, list) else ([raw] if isinstance(raw, str) else [])
            for u in urls:
                cid = chrome.conversation_id(str(u or ""))
                if cid and cid not in seen:
                    seen.add(cid)
                    items.append({"cid": cid, "url": chrome.normalize_url(str(u)), "account": account,
                                  "account_id": account_id, "session_id": fp.stem, "mtime": st.st_mtime, "is_prior": is_prior})
    return items


def enqueue_stale_sessions(
    ttl_hours: float | None = None, *, include_all: bool = False,
    exclude_cids: set[str] | None = None, dry_run: bool = False, reason: str = "ttl",
) -> dict[str, int]:
    if ttl_hours is None:
        ttl_hours = config.chat_ttl_hours()
    if not include_all and ttl_hours <= 0:
        return {"sessions_scanned": 0, "queued": 0, "skipped_active": 0}
    cutoff, active_sids, excluded = time.time() - float(ttl_hours) * 3600.0, config.active_session_ids(), set(exclude_cids or ())
    scanned = queued = skipped_active = 0
    for fp in _iter_session_files():
        sid = fp.stem
        scanned += 1
        if sid in active_sids:
            skipped_active += 1
            continue
        try:
            with config.file_lock(config.SESS_DIR / f"{sid}.meta.lock", blocking=False):
                if sid in config.active_session_ids():
                    skipped_active += 1
                    continue
                with config.file_lock(config.SESS_DIR / f"{sid}.turn.lock", blocking=False):
                    pass
                st, data = fp.stat(), json.loads(fp.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                is_expired = include_all or (st.st_mtime <= cutoff)
                account = str(data.get("chat_account") or "").strip()
                account_id = str(data.get("chat_account_id") or "").strip()
                prior = [str(u) for u in (data.get("prior_chats") or ()) if isinstance(u, str) and u]
                to_queue, kept_prior = [], []
                for u in prior:
                    cid = chrome.conversation_id(u)
                    (to_queue if (cid and cid not in excluded) else kept_prior).append(u)
                chat_url = data.get("chat") if isinstance(data.get("chat"), str) else None
                clear_chat = bool(is_expired and chat_url and (cid := chrome.conversation_id(chat_url)) and cid not in excluded)
                if clear_chat and chat_url:
                    to_queue.append(chat_url)
                if not to_queue:
                    continue
                if dry_run:
                    queued += len({chrome.conversation_id(u) for u in to_queue if chrome.conversation_id(u)})
                    continue
                queued += sum(1 for u in to_queue if enqueue_chat(u, account=account, account_id=account_id, reason=reason))
                changed = False
                if clear_chat:
                    data["chat"] = None
                    data["chat_mode"] = ""
                    if not kept_prior:
                        data["chat_account_id"] = ""
                    data["chat_turns"] = 0
                    data["chat_est_tokens"] = 0
                    data["chat_tool_calls"] = 0
                    data["chat_dom_chars"] = 0
                    changed = True
                if len(kept_prior) != len(prior):
                    data["prior_chats"], changed = kept_prior, True
                if changed:
                    orig_atime, orig_mtime = st.st_atime, st.st_mtime
                    config.write_private(fp, json.dumps(data))
                    try:
                        os.utime(fp, (orig_atime, orig_mtime))
                    except OSError:
                        pass
        except (BlockingIOError, OSError, ValueError, TimeoutError):
            skipped_active += 1
    return {"sessions_scanned": scanned, "queued": queued, "skipped_active": skipped_active}


def _url_with_account(url: str, account: str) -> str:
    clean = chrome.normalize_url(url)
    if not account or "/u/" in urllib.parse.urlsplit(clean).path:
        return clean
    return f"{clean}?authuser={urllib.parse.quote(account)}"


def _retry_click(br: chrome.Browser, js: str, tries: int, delay: float, *, sleep_first: bool = False) -> bool:
    for _ in range(tries):
        if sleep_first:
            time.sleep(delay)
        if br.eval(js) is True:
            return True
        if not sleep_first:
            time.sleep(delay)
    return False


def _resolve_item_account(item: dict) -> tuple[accounts.AccountContext | None, bool]:
    """Resolve the target AccountContext for a queued delete item.

    Returns ``(ctx, missing_explicit)``. In single-account mode with no explicit
    ``account_id``, returns ``(None, False)`` so legacy callers/tests run untouched.
    """
    aid = str(item.get("account_id") or "").strip()
    email = str(item.get("account") or "").strip()
    if aid:
        ctx = accounts.find_account(aid)
        if ctx is None:
            return None, True
        return ctx, False
    if accounts.is_multi_account():
        if email:
            ctx = accounts.find_account(email)
            if ctx is not None:
                return ctx, False
        return accounts.resolve_account(None), False
    return None, False


def can_auto_drain(*, acct: accounts.AccountContext | str | None = None) -> bool:
    """Return True when the target browser is quiet enough for background chat deletion."""
    ctx = accounts.resolve_account(acct) if acct is not None else None
    if ctx is None:
        if config.active_session_ids():
            return False
        if chrome.verification_active():
            return False
        if chrome.cdp_up() and chrome.open_gemini_tab_count(exclude_warm=True) > config.auto_delete_max_tabs():
            return False
        return True
    if not ctx.enabled:
        return False
    if not accounts.is_multi_account() and config.active_session_ids():
        return False
    if config.active_tab_targets(account_id=ctx.id):
        return False
    from agy_gemini.runtime import activity

    if any(aid == ctx.id for aid in activity.active_run_accounts().values()):
        return False
    if chrome.verification_active(acct=ctx):
        return False
    if chrome.cdp_up(acct=ctx) and chrome.open_gemini_tab_count(exclude_warm=True, acct=ctx) > config.auto_delete_max_tabs():
        return False
    return True


def _sleep_interruptible(seconds: float, *, abort_fn: Callable[[], bool] | None = None) -> bool:
    """Sleep for ``seconds`` in short slices; return False if aborted early."""
    if seconds <= 0:
        return not (abort_fn and abort_fn())
    deadline = time.monotonic() + seconds
    while True:
        if abort_fn and abort_fn():
            return False
        left = deadline - time.monotonic()
        if left <= 0:
            return True
        time.sleep(min(0.5, left))


def delete_chat_in_browser(
    url: str,
    *,
    account: str = "",
    acct: accounts.AccountContext | str | None = None,
) -> tuple[bool, str]:
    target_cid = chrome.conversation_id(url or "")
    if not target_cid:
        return True, "invalid_url"
    ctx = accounts.resolve_account(acct) if acct is not None else None
    is_verifying = (lambda: chrome.verification_active(acct=ctx)) if ctx is not None else chrome.verification_active
    if is_verifying():
        return False, "verification_required"
    if ctx is not None:
        chrome.ensure_browser(acct=ctx)
        if not chrome.pace_new_tab(abort_fn=is_verifying, acct=ctx):
            return False, "verification_required"
    else:
        chrome.ensure_browser()
        if not chrome.pace_new_tab(abort_fn=is_verifying):
            return False, "verification_required"
    if is_verifying():
        return False, "verification_required"
    eff_account = (account or (ctx.email if ctx is not None else "")).strip()
    br = chrome.Browser(session=_DELETE_SESSION, acct=ctx) if ctx is not None else chrome.Browser(session=_DELETE_SESSION)
    try:
        br.run("tab", "new", _url_with_account(url, eff_account), timeout=30)
        try:
            br.wait_fn(chrome.EDITOR_READY_JS, 20000)
        except Exception:
            pass
        time.sleep(0.8)
        landed = br.run("get", "url", check=False) or ""
        if chrome.is_verification_url(landed):
            return False, "verification_required"
        if br.eval(chrome.SIGNED_OUT_JS):
            return False, "signed_out"
        if chrome.conversation_id(landed) != target_cid:
            time.sleep(1.0)
            landed = br.run("get", "url", check=False) or ""
            if chrome.is_verification_url(landed):
                return False, "verification_required"
        if chrome.conversation_id(landed) != target_cid:
            return True, "already_gone"
        if not _retry_click(br, _CLICK_ACTIONS_MENU_JS, 8, 0.6):
            return False, "menu_not_found"
        if not _retry_click(br, _CLICK_DELETE_MENUITEM_JS, 6, 0.5, sleep_first=True):
            br.run("press", "Escape", check=False)
            return False, "delete_item_not_found"
        if not _retry_click(br, _CLICK_CONFIRM_DELETE_JS, 8, 0.5, sleep_first=True):
            br.run("press", "Escape", check=False)
            return False, "confirm_not_found"
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            time.sleep(0.4)
            cur = br.run("get", "url", check=False) or ""
            if chrome.is_verification_url(cur):
                return False, "verification_required"
            if chrome.conversation_id(cur) != target_cid or br.eval(_CHAT_DELETED_JS) is True:
                return True, "deleted"
        return False, "not_deleted"
    except Exception as exc:
        return False, f"error:{exc}"
    finally:
        close_tabs = (lambda: chrome.close_chat_tabs(url, acct=ctx)) if ctx is not None else (lambda: chrome.close_chat_tabs(url))
        for fn in (lambda: br.close(close_target=True), close_tabs):
            try:
                fn()
            except Exception:
                pass


def drain_delete_queue(
    *,
    max_items: int | None = None,
    force: bool = False,
    delay: float | None = None,
    on_item: Callable[[str, bool, str], None] | None = None,
    account_id: str = "",
) -> dict[str, int]:
    summary = {"deleted": 0, "already_gone": 0, "failed": 0, "dropped": 0, "remaining": 0, "yielded": 0}
    if not read_queue():
        return summary
    limit = max(1, int(config.auto_delete_max_items() if max_items is None else max_items))
    item_delay = max(0.0, float(config.auto_delete_delay() if delay is None else delay))
    raw_filter = (account_id or "").strip()
    if raw_filter:
        matched_filter = accounts.find_account(raw_filter)
        filter_aid = matched_filter.id if matched_filter is not None else raw_filter.lower()
    else:
        filter_aid = ""
    try:
        lock_ctx = config.file_lock(config.CACHE_DIR / "delete-drain.lock", blocking=False)
        lock_ctx.__enter__()
    except (BlockingIOError, TimeoutError, OSError):
        summary["remaining"] = pending_count()
        return summary
    try:
        processed, attempted = 0, set()
        blocked_accounts: set[str] = set()
        while processed < limit:
            with config.file_lock(config.DELETE_QUEUE_FILE.with_suffix(".lock")):
                raw_q = read_queue()
            candidates: list[tuple[str, dict, accounts.AccountContext | None, bool, str]] = []
            for k, v in raw_q.items():
                if k in attempted:
                    continue
                ctx, missing_explicit = _resolve_item_account(v)
                acct_key = ctx.id if ctx is not None else (str(v.get("account_id") or "").strip().lower() or "__default__")
                if filter_aid:
                    effective_key = accounts.PRIMARY_ACCOUNT_ID if acct_key == "__default__" else acct_key
                    if effective_key != filter_aid:
                        continue
                if acct_key in blocked_accounts:
                    continue
                candidates.append((k, v, ctx, missing_explicit, acct_key))
            if not candidates:
                break
            cid, item, ctx, missing_explicit, acct_key = min(
                candidates, key=lambda tup: float((tup[1] or {}).get("queued_at") or 0)
            )
            if missing_explicit:
                attempted.add(cid)
                ok, status = False, "account_not_found"
                if on_item:
                    on_item(cid, ok, status)
            else:
                can_drain_fn = (lambda c=ctx: can_auto_drain(acct=c)) if ctx is not None else can_auto_drain
                if not force and not can_drain_fn():
                    summary["yielded"] = 1
                    blocked_accounts.add(acct_key)
                    continue
                if processed > 0 and item_delay > 0:
                    abort = None if force else (lambda fn=can_drain_fn: not fn())
                    if not _sleep_interruptible(item_delay, abort_fn=abort):
                        summary["yielded"] = 1
                        blocked_accounts.add(acct_key)
                        continue
                attempted.add(cid)
                probe_lock = ctx.lock_path("browser-probe.lock") if ctx is not None else (config.CACHE_DIR / "browser-probe.lock")
                if ctx is not None:
                    ctx.cache_dir.mkdir(parents=True, exist_ok=True)
                try:
                    with config.file_lock(probe_lock, timeout=15):
                        if not force and not can_drain_fn():
                            summary["yielded"] = 1
                            blocked_accounts.add(acct_key)
                            continue
                        if ctx is not None:
                            ok, status = delete_chat_in_browser(
                                str(item.get("url") or ""),
                                account=str(item.get("account") or ""),
                                acct=ctx,
                            )
                        else:
                            ok, status = delete_chat_in_browser(
                                str(item.get("url") or ""),
                                account=str(item.get("account") or ""),
                            )
                except TimeoutError:
                    summary["yielded"] = 1
                    blocked_accounts.add(acct_key)
                    continue
                processed += 1
                if on_item:
                    on_item(cid, ok, status)
                if status == "verification_required":
                    summary["yielded"] = 1
                    blocked_accounts.add(acct_key)
                    continue
            with config.file_lock(config.DELETE_QUEUE_FILE.with_suffix(".lock")):
                q = read_queue()
                if ok:
                    q.pop(cid, None)
                    summary["already_gone" if status == "already_gone" else "deleted"] += 1
                else:
                    entry = q.get(cid)
                    if isinstance(entry, dict):
                        attempts = int(entry.get("attempts") or 0) + 1
                        if attempts >= _MAX_ATTEMPTS:
                            failed_map = read_failed()
                            dead = dict(entry)
                            dead.update({"attempts": attempts, "last_error": status, "failed_at": round(time.time(), 1)})
                            failed_map[cid] = dead
                            write_failed(failed_map)
                            q.pop(cid, None)
                            summary["dropped"] += 1
                        else:
                            entry.update({"attempts": attempts, "last_error": status, "queued_at": round(time.time(), 1)})
                            summary["failed"] += 1
                    else:
                        summary["failed"] += 1
                write_queue(q)
                if status == "signed_out":
                    blocked_accounts.add(acct_key)
        summary["remaining"] = pending_count()
        return summary
    finally:
        try:
            lock_ctx.__exit__(None, None, None)
        except Exception:
            pass


def spawn_drain_background(*, max_items: int | None = None, account_id: str = "") -> bool:
    if not (pending_count(account_id=account_id) if account_id else pending_count()):
        return False
    limit = max(1, int(config.auto_delete_max_items() if max_items is None else max_items))
    try:
        with config.file_lock(config.CACHE_DIR / "delete-drain.lock", blocking=False):
            pass
    except (BlockingIOError, TimeoutError, OSError):
        return False
    log_fd = None
    try:
        try:
            log_fd = config.open_log_file(config.HOUSEKEEPING_LOG, 1 * 1024 * 1024)
        except OSError:
            log_fd = None
        argv = [winplat.pythonw_executable(config.BRIDGE_CMD[0]), *config.BRIDGE_CMD[1:],
                "--drain-delete-queue", "--max-items", str(limit)]
        if (aid := (account_id or "").strip()):
            argv.extend(["--account-id", aid])
        winplat.popen_detached(
            argv,
            stdout=log_fd if log_fd is not None else subprocess.DEVNULL,
            stderr=log_fd if log_fd is not None else subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            env=chrome.browser_env(),
        )
        return True
    except OSError:
        return False
    finally:
        if log_fd is not None:
            try:
                os.close(log_fd)
            except OSError:
                pass


def prune_empty_sessions(*, max_age_days: float = 7.0) -> int:
    """Remove stale session files that have no chat history and are not active."""
    cutoff = time.time() - max(0.0, float(max_age_days)) * 86400.0
    active = config.active_session_ids()
    removed = 0
    for fp in _iter_session_files():
        sid = fp.stem
        if sid in active:
            continue
        try:
            st = fp.stat()
            if st.st_mtime > cutoff:
                continue
            data = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("chat") or data.get("prior_chats"):
            continue
        for suffix in (".json", ".lock", ".turn.lock", ".meta.lock"):
            (config.SESS_DIR / f"{sid}{suffix}").unlink(missing_ok=True)
        removed += 1
    return removed
