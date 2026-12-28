"""Google `/sorry` verification recovery state machine and headless restore."""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from agy_gemini.browser import chrome
from agy_gemini.browser.chrome import EDITOR_READY_JS as _EDITOR_READY_JS
from agy_gemini.browser.chrome import Browser, gemini_chat_url
from agy_gemini.browser.gemini_ui import (
    _GOOGLE_VERIFICATION_URL,
    _is_google_verification_url,
)
from agy_gemini.core import accounts, config
from agy_gemini.mcp import client_proxy
from agy_gemini.runtime import activity
from agy_gemini.runtime import session as session_mod

_VERIFY_TITLE = "Google verification opened in Chrome — have you completed it?"
_VERIFY_MSG = (
    "Google requires verification in Chrome before continuing. "
    "Complete the check in the Chrome window that opened, then confirm below."
)
_VERIFY_RETRY_MSG = (
    "Chrome is still showing the Google verification check. "
    "Finish it in Chrome, then click Yes to continue, or click No to stop."
)
_VERIFY_CONFIRM = "Yes, verification complete"
_VERIFY_CANCEL = "No, stop"
_VERIFY_CLOSED_MSG = (
    "Chrome was closed or disconnected before Google verification could be confirmed. "
    "Retry to reopen verification in Chrome."
)


def _default_error_cls() -> type[Exception]:
    from agy_gemini.runtime import bridge

    return bridge.GoogleVerificationError


def check_google_verification(url: str, *, error_cls: type[Exception] | None = None) -> None:
    if _is_google_verification_url(url):
        cls = error_cls or _default_error_cls()
        raise cls(session_mod.GOOGLE_VERIFICATION_HINT)


def _br_ctx(br: Browser | None, acct: accounts.AccountContext | str | None = None) -> accounts.AccountContext | None:
    if acct is not None:
        return accounts.resolve_account(acct)
    raw = getattr(br, "acct", None) if br is not None else None
    return raw if isinstance(raw, accounts.AccountContext) else None


def _verify_flag(ctx: accounts.AccountContext | None) -> Path:
    return ctx.verify_flag if ctx is not None else (config.CACHE_DIR / "verify-visible.flag")


def _lock(ctx: accounts.AccountContext | None, name: str) -> Path:
    return ctx.lock_path(name) if ctx is not None else (config.CACHE_DIR / name)


def _register_tab(run_owner: str, target_id: str, ctx: accounts.AccountContext | None) -> None:
    if ctx is not None:
        config.register_active_tab(run_owner, target_id, account_id=ctx.id)
    else:
        config.register_active_tab(run_owner, target_id)


def _active_targets(exclude_run_key: str, ctx: accounts.AccountContext | None) -> set[str]:
    if ctx is not None:
        return config.active_tab_targets(exclude_run_key=exclude_run_key, account_id=ctx.id)
    return config.active_tab_targets(exclude_run_key=exclude_run_key)


def touch_verify_flag(*, acct: accounts.AccountContext | str | None = None) -> None:
    ctx = accounts.resolve_account(acct) if acct is not None else None
    try:
        config.write_private(_verify_flag(ctx), f"{time.time():.3f}\n")
    except OSError:
        pass


def is_gemini_ready(br: Browser) -> bool:
    try:
        cur = br.run("get", "url", check=False)
        return bool(cur and not _is_google_verification_url(cur) and br.eval(_EDITOR_READY_JS) is True)
    except (RuntimeError, subprocess.SubprocessError):
        return False


def settle_visible_tab(br: Browser, *, timeout_ms: int = 15000) -> bool:
    try:
        br.wait_fn(
            f"({_EDITOR_READY_JS}) || new RegExp({json.dumps(_GOOGLE_VERIFICATION_URL)}).test(location.href)",
            timeout_ms,
        )
    except (RuntimeError, subprocess.SubprocessError):
        return False
    return is_gemini_ready(br)


def is_gemini_page_url(url: str) -> bool:
    return bool(
        url
        and not _is_google_verification_url(url)
        and re.match(r"^https://gemini\.google\.com(?:/|$)", url, re.I)
    )


def probe_open_gemini_tab(br: Browser, *, run_owner: str = "") -> bool:
    prev_target = getattr(br, "target_id", "") or ""
    ctx = _br_ctx(br)
    try:
        pages = chrome.cdp_pages(acct=ctx) if ctx is not None else chrome.cdp_pages()
    except (OSError, ValueError, RuntimeError):
        return False
    if not isinstance(pages, list):
        return False
    for page in pages:
        if not isinstance(page, dict):
            continue
        tid = str(page.get("id") or "")
        if not tid or tid == prev_target or not is_gemini_page_url(str(page.get("url") or "")):
            continue
        try:
            if br.attach_target(tid) and is_gemini_ready(br):
                if run_owner:
                    _register_tab(run_owner, tid, ctx)
                return True
        except (RuntimeError, subprocess.SubprocessError):
            continue
    if prev_target and getattr(br, "target_id", "") != prev_target:
        try:
            br.attach_target(prev_target)
        except (RuntimeError, subprocess.SubprocessError):
            pass
    return False


def check_verification_state(
    br: Browser,
    target_url: str,
    *,
    wait_s: float = 8.0,
    allow_new_tab: bool = True,
    run_owner: str = "",
) -> str:
    """Return ``'ready'``, ``'browser_closed'``, or ``'still_verifying'``."""
    ctx = _br_ctx(br)
    is_headless_fn = (lambda: chrome.running_headless(acct=ctx)) if ctx is not None else chrome.running_headless
    deadline = time.monotonic() + max(0.0, wait_s)
    saw_loading = False
    while True:
        try:
            cur = br.run("get", "url", check=False)
        except (RuntimeError, subprocess.SubprocessError):
            cur = ""
        if cur and not _is_google_verification_url(cur):
            if br.eval(_EDITOR_READY_JS) is True:
                return "ready"
            saw_loading = True
            if time.monotonic() >= deadline:
                break
            time.sleep(1.0)
            continue
        break

    if not cur and is_headless_fn() is None:
        return "browser_closed"

    if probe_open_gemini_tab(br, run_owner=run_owner):
        return "ready"

    if allow_new_tab and not saw_loading and (not cur or _is_google_verification_url(cur)):
        prev_target = getattr(br, "target_id", "") or ""
        try:
            br.run("tab", "new", target_url)
            if settle_visible_tab(br, timeout_ms=min(int(max(wait_s, 1.0) * 1000), 8000)):
                new_target = getattr(br, "target_id", "") or ""
                if new_target and run_owner:
                    _register_tab(run_owner, new_target, ctx)
                if prev_target and prev_target != new_target:
                    if ctx is not None:
                        chrome.close_cdp_target(prev_target, acct=ctx)
                    else:
                        chrome.close_cdp_target(prev_target)
                return "ready"
            if prev_target:
                br.run("tab", "close", check=False)
                br.attach_target(prev_target)
        except (RuntimeError, subprocess.SubprocessError):
            if prev_target:
                try:
                    br.attach_target(prev_target)
                except (RuntimeError, subprocess.SubprocessError):
                    pass

    return "browser_closed" if is_headless_fn() is None else "still_verifying"


def restore_headless_if_safe(
    br: Browser,
    target_url: str,
    *,
    run_owner: str = "",
    open_target: bool = True,
    active_runs_fn: Callable[[], dict[str, str]] | None = None,
    wait_for_editor_fn: Callable[..., None] | None = None,
) -> bool:
    ctx = _br_ctx(br)
    runs_getter = active_runs_fn or activity.active_runs
    wait_editor = wait_for_editor_fn or wait_for_gemini_editor
    verify_flag = _verify_flag(ctx)
    if not verify_flag.exists():
        return False
    is_headless = chrome.running_headless(acct=ctx) if ctx is not None else chrome.running_headless()
    if not config.headless_browser_enabled() or is_headless is not False:
        if is_headless is None:
            if ctx is not None:
                chrome.clear_stale_pid(acct=ctx)
            else:
                chrome.clear_stale_pid()
        verify_flag.unlink(missing_ok=True)
        return False
    restarted = False
    stopped = False
    reattach_target = ""
    try:
        with config.file_lock(_lock(ctx, "browser-tabs.lock"), timeout=30):
            others = {k: v for k, v in runs_getter().items() if k != run_owner}
            if ((ctx is None or ctx.is_primary) and others) or _active_targets(run_owner, ctx):
                return False
            with config.file_lock(_lock(ctx, "browser-probe.lock"), blocking=False):
                if _active_targets(run_owner, ctx):
                    return False
                prev_target = br.target_id
                br.close(close_target=False)
                if ctx is not None:
                    chrome.stop_browser(acct=ctx)
                    still_up = chrome.running_headless(acct=ctx) is not None
                else:
                    chrome.stop_browser()
                    still_up = chrome.running_headless() is not None
                if still_up:
                    reattach_target = prev_target
                else:
                    stopped = True
                    verify_flag.unlink(missing_ok=True)
                    if open_target:
                        if ctx is not None:
                            chrome.ensure_browser(acct=ctx)
                        else:
                            chrome.ensure_browser()
                    restarted = True
    except (OSError, TimeoutError, RuntimeError, subprocess.SubprocessError):
        if stopped and open_target:
            raise
        return False
    if reattach_target:
        if open_target:
            br.attach_target(reattach_target)
        return False
    if restarted and open_target:
        br.run("tab", "new", target_url)
        if br.target_id and run_owner:
            _register_tab(run_owner, br.target_id, ctx)
        wait_editor(br, target_url=target_url, allow_recovery=False)
    return restarted


def recover_google_verification(
    br: Browser,
    target_url: str,
    *,
    project: Path | str | None = None,
    session_id: str = "",
    run_owner: str = "",
    active_runs_fn: Callable[[], dict[str, str]] | None = None,
    log_fn: Callable[[str], None] | None = None,
    log_progress_fn: Callable[[str], None] | None = None,
    wait_for_editor_fn: Callable[..., None] | None = None,
    error_cls: type[Exception] | None = None,
) -> bool:
    if not config.auto_open_verify_enabled():
        return False
    runs_getter = active_runs_fn or activity.active_runs
    err_cls = error_cls or _default_error_cls()
    emit_log = log_fn or (lambda _msg: None)
    emit_progress = log_progress_fn or (lambda _msg: None)

    wait_s = config.verify_wait_seconds()
    modal_timeout = max(wait_s, 300)
    lock_timeout = 2 * modal_timeout + wait_s + 60
    project_str = str(project) if project else ""
    clean_sid = (session_id or "").strip()
    active_bridge = (
        client_proxy.resolve_bridge(project_str, sid=clean_sid, allow_ambiguous=False)
        if clean_sid else None
    )
    interactive = bool(active_bridge and active_bridge.get("rpc_url"))

    ctx = _br_ctx(br)
    verify_flag = _verify_flag(ctx)

    def _finish_headed_or_flag(restored_headed_window: bool) -> None:
        if restored_headed_window:
            verify_flag.unlink(missing_ok=True)
            if ctx is not None:
                chrome.position_window_bottom_left(br.target_id, acct=ctx)
            else:
                chrome.position_window_bottom_left(br.target_id)
        elif verify_flag.exists():
            if ctx is not None:
                touch_verify_flag(acct=ctx)
            else:
                touch_verify_flag()

    try:
        with config.file_lock(_lock(ctx, "verification.lock"), timeout=lock_timeout):
            live_url = br.run("get", "url", check=False)
            if live_url and not _is_google_verification_url(live_url) and br.eval(_EDITOR_READY_JS) is True:
                return True
            is_headless = chrome.running_headless(acct=ctx) if ctx is not None else chrome.running_headless()
            restored_headed_window = False
            if is_headless is False and (not live_url or _is_google_verification_url(live_url)):
                try:
                    br.run("tab", "new", target_url)
                    if br.target_id and run_owner:
                        _register_tab(run_owner, br.target_id, ctx)
                    if settle_visible_tab(br, timeout_ms=10000):
                        return True
                except (RuntimeError, subprocess.SubprocessError):
                    pass
                restored_headed_window = True
                if ctx is not None:
                    touch_verify_flag(acct=ctx)
                    chrome.restore_window(br.target_id, acct=ctx)
                else:
                    touch_verify_flag()
                    chrome.restore_window(br.target_id)
                if not interactive:
                    emit_progress("Google verification appeared — opening Chrome on your PC. Complete the check and AGY-Gemini will resume automatically.")
            elif is_headless is True:
                busy_msg = (
                    "Google requires browser verification, but other AGY-Gemini turns are running in headless Chrome. "
                    "Retry once they finish or run with AGY_GEMINI_HEADLESS=0."
                )
                try:
                    with config.file_lock(_lock(ctx, "browser-tabs.lock"), timeout=30):
                        others = {k: v for k, v in runs_getter().items() if k != run_owner}
                        if ((ctx is None or ctx.is_primary) and others) or _active_targets(run_owner, ctx):
                            raise err_cls(busy_msg)
                        with config.file_lock(_lock(ctx, "browser-probe.lock"), blocking=False):
                            if _active_targets(run_owner, ctx):
                                raise err_cls(busy_msg)
                            if not interactive:
                                emit_progress("Google verification appeared — opening Chrome on your PC. Complete the check and AGY-Gemini will resume automatically.")
                            br.close(close_target=False)
                            if ctx is not None:
                                chrome.stop_browser(acct=ctx)
                                chrome.ensure_browser(visible=True, acct=ctx)
                                touch_verify_flag(acct=ctx)
                            else:
                                chrome.stop_browser()
                                chrome.ensure_browser(visible=True)
                                touch_verify_flag()
                except (BlockingIOError, TimeoutError) as exc:
                    raise err_cls(busy_msg) from exc
                br.run("tab", "new", target_url)
                if br.target_id and run_owner:
                    _register_tab(run_owner, br.target_id, ctx)
                if settle_visible_tab(br):
                    return True
            elif not live_url:
                br.run("tab", "new", target_url)
                if br.target_id and run_owner:
                    _register_tab(run_owner, br.target_id, ctx)
            elif not interactive:
                emit_progress("Google verification appeared — opening Chrome on your PC. Complete the check and AGY-Gemini will resume automatically.")

            if interactive:
                verify_status = ""
                try:
                    answer = client_proxy.confirm_with_client(
                        project_str,
                        sid=session_id,
                        title=_VERIFY_TITLE,
                        message=_VERIFY_MSG,
                        confirm_label=_VERIFY_CONFIRM,
                        cancel_label=_VERIFY_CANCEL,
                        timeout=float(modal_timeout),
                    )
                    if answer is True:
                        verify_status = check_verification_state(br, target_url, run_owner=run_owner)
                        if verify_status == "still_verifying":
                            answer = client_proxy.confirm_with_client(
                                project_str,
                                sid=session_id,
                                title=_VERIFY_TITLE,
                                message=_VERIFY_RETRY_MSG,
                                confirm_label=_VERIFY_CONFIRM,
                                cancel_label=_VERIFY_CANCEL,
                                timeout=float(modal_timeout),
                            )
                            if answer is True:
                                verify_status = check_verification_state(br, target_url, run_owner=run_owner)
                except client_proxy.SessionCancelledError as exc:
                    restore_headless_if_safe(
                        br, target_url, run_owner=run_owner, open_target=False,
                        active_runs_fn=runs_getter, wait_for_editor_fn=wait_for_editor_fn,
                    )
                    raise err_cls("Google browser verification was cancelled.") from exc

                if answer is True:
                    if verify_status == "ready":
                        _finish_headed_or_flag(restored_headed_window)
                        return True
                    restore_headless_if_safe(
                        br, target_url, run_owner=run_owner, open_target=False,
                        active_runs_fn=runs_getter, wait_for_editor_fn=wait_for_editor_fn,
                    )
                    if verify_status == "browser_closed":
                        raise err_cls(_VERIFY_CLOSED_MSG)
                    raise err_cls(
                        "Google verification is still active in Chrome. Complete verification in Chrome and retry."
                    )
                if answer is False:
                    restore_headless_if_safe(
                        br, target_url, run_owner=run_owner, open_target=False,
                        active_runs_fn=runs_getter, wait_for_editor_fn=wait_for_editor_fn,
                    )
                    raise err_cls(
                        "Google browser verification was cancelled. Complete verification in Chrome and retry."
                    )
                # Modal timed out with no human response: check Chrome once in case the user solved it directly,
                # rather than stacking another full verify_wait_seconds polling loop on top of modal_timeout.
                if check_verification_state(br, target_url, run_owner=run_owner, allow_new_tab=False) == "ready":
                    _finish_headed_or_flag(restored_headed_window)
                    return True
                restore_headless_if_safe(
                    br, target_url, run_owner=run_owner, open_target=False,
                    active_runs_fn=runs_getter, wait_for_editor_fn=wait_for_editor_fn,
                )
                return False

            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                cur = br.run("get", "url", check=False)
                if cur and not _is_google_verification_url(cur) and br.eval(_EDITOR_READY_JS) is True:
                    _finish_headed_or_flag(restored_headed_window)
                    emit_progress("Google verification completed — resuming automatically.")
                    return True
                time.sleep(1.5)
    except err_cls:
        raise
    except (OSError, TimeoutError, RuntimeError, subprocess.SubprocessError) as exc:
        emit_log(f"verification recovery did not complete: {exc}")
    return False


def wait_for_gemini_editor(
    br: Browser,
    *,
    target_url: str = "",
    allow_recovery: bool = False,
    project: Path | str | None = None,
    session_id: str = "",
    run_owner: str = "",
    recover_fn: Callable[..., bool] | None = None,
    error_cls: type[Exception] | None = None,
) -> None:
    err_cls = error_cls or _default_error_cls()
    recover = recover_fn or recover_google_verification
    br.wait_fn(f"({_EDITOR_READY_JS}) || new RegExp({json.dumps(_GOOGLE_VERIFICATION_URL)}).test(location.href)", 30000)
    if _is_google_verification_url(br.run("get", "url", check=False)):
        if allow_recovery and recover(
            br,
            target_url or gemini_chat_url(""),
            project=project,
            session_id=session_id,
            run_owner=run_owner,
        ):
            return
        raise err_cls(session_mod.GOOGLE_VERIFICATION_HINT)
