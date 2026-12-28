"""Typed Browser CDP wrapper and backwards-compatible facade over browser submodules."""

from __future__ import annotations

import re
import sys
import time
import types
import urllib.error  # noqa: F401
import urllib.parse  # noqa: F401
import urllib.request  # noqa: F401
from pathlib import Path

from agy_gemini.browser import cdp
from agy_gemini.browser import gemini_dom as _gemini_dom
from agy_gemini.browser import launcher as _launcher
from agy_gemini.browser import stop_controller as _stop_controller
from agy_gemini.browser import tab_pool as _tab_pool
from agy_gemini.browser.gemini_dom import (  # noqa: F401
    BANNERS_JS,
    COMPOSER_SELECTOR,
    DOM_CHARS_JS,
    EDITOR_READY_JS,
    FOCUS_COMPOSER_JS,
    SIGNED_OUT_JS,
    VISIBLE_DIALOG_JS,
)
from agy_gemini.browser.launcher import (  # noqa: F401
    _BROWSER_LOCATIONS,
    _DEFAULT_WINDOW_HEIGHT,
    _DEFAULT_WINDOW_WIDTH,
    _EXPLICIT_WINDOW_FLAGS,
    _auto_window_work_area,
    _cdp_json,
    _ensure_browser_via_server,
    _launch_browser,
    _with_target_session,
    browser_args,
    browser_binary,
    browser_env,
    cdp_pages,
    cdp_up,
    cdp_version,
    clear_stale_pid,
    ensure_browser,
    installed_browsers,
    minimize_window,
    position_window_bottom_left,
    profile_dir,
    restore_window,
    running_headless,
    stop_browser,
)
from agy_gemini.browser.stop_controller import (  # noqa: F401
    _CONFIRM_CANCEL_DIALOG_JS,
    _FIND_CONFIRM_CANCEL_BTN_JS,
    _FIND_STOP_BTN_JS,
    _IS_GENERATING_JS,
    _POLL_OR_CONFIRM_STOP_JS,
    _STOP_GENERATION_JS,
    stop_chat_tabs,
    stop_generation_on_target,
)
from agy_gemini.browser.tab_pool import (  # noqa: F401
    _GOOGLE_VERIFICATION_URL_RE,
    _MAX_KEPT_SESSION_TABS,
    _PREWARM_READY_JS,
    _WARM_MAX_AGE,
    WARM_SESSION,
    _is_blank_gemini_url,
    _prewarm_in_progress,
    browser_session,
    claim_warm_tab,
    claimed_warm_target_id,
    close_cdp_target,
    close_chat_tabs,
    conversation_id,
    find_open_chat_target,
    forget_session_tab,
    gemini_chat_url,
    is_verification_url,
    mark_new_tab_opened,
    new_tab_cooldown_remaining,
    normalize_url,
    open_gemini_tab_count,
    open_tab,
    pace_new_tab,
    prewarm_tab,
    prune_idle_tabs,
    read_session_tabs,
    read_warm_state,
    record_session_tab,
    release_warm_tab,
    verification_active,
    with_ui_lang,
    write_session_tabs,
    write_warm_state,
)
from agy_gemini.core import (
    accounts,
    config,
    winplat,  # noqa: F401
)


class Browser:
    """Browser tab automation via direct Python CDP WebSocket."""

    def __init__(
        self,
        project: Path | None = None,
        *,
        session: str | None = None,
        run_key: str | None = None,
        port: int | None = None,
        acct: accounts.AccountContext | str | None = None,
    ):
        self.session = session or _tab_pool.browser_session(project if project is not None else Path.cwd(), run_key=run_key)
        self.acct: accounts.AccountContext | None = accounts.resolve_account(acct) if acct is not None else None
        if port is not None:
            self.port = port
        elif self.acct is not None:
            self.port = self.acct.cdp_port
        else:
            self.port = config.cdp_port()
        self._cdp: cdp.CDPSession | None = None
        self.target_id: str = ""
        self.last_cdp_error: str = ""

    def _require_cdp(self) -> cdp.CDPSession:
        if self._cdp is None:
            raise RuntimeError("CDP tab not attached")
        return self._cdp

    def open_url(self, url: str = "about:blank", *, timeout: float = 20.0) -> str:
        if self._cdp is not None:
            self._cdp.close(close_target=False)
        eff_timeout = min(float(timeout), 20.0)
        tid, ws = cdp.create_tab(self.port, url, timeout=eff_timeout)
        try:
            self._cdp = cdp.CDPSession(self.port, tid, ws, timeout=eff_timeout)
        except Exception:
            if self.acct is not None:
                _tab_pool.close_cdp_target(tid, self.port, acct=self.acct)
            else:
                _tab_pool.close_cdp_target(tid, self.port)
            raise
        self.target_id = tid
        return tid

    def attach_target(self, target_id: str) -> bool:
        ws = cdp.find_target_ws(self.port, target_id) if target_id else None
        if not ws:
            return False
        if self._cdp is not None:
            self._cdp.close(close_target=False)
        self._cdp = cdp.CDPSession(self.port, target_id, ws)
        self.target_id = target_id
        return True

    def close(self, *, close_target: bool = False) -> None:
        tid = self.target_id or (self._cdp.target_id if self._cdp is not None else "")
        if self._cdp is not None:
            self._cdp.close(close_target=False)
            self._cdp = None
        if close_target:
            if tid:
                if self.acct is not None:
                    _tab_pool.close_cdp_target(tid, self.port, acct=self.acct)
                else:
                    _tab_pool.close_cdp_target(tid, self.port)
            self.target_id = ""

    def activate_composer(self) -> None:
        if self._cdp is None:
            return
        self._cdp.set_focus_emulation(True)
        try:
            self._cdp.eval(_gemini_dom.FOCUS_COMPOSER_JS, timeout=5.0, await_promise=False)
        except cdp.CDPError:
            pass

    def get_url(self) -> str:
        return self._require_cdp().get_url()

    def snapshot(self) -> str:
        return self._require_cdp().snapshot()

    def click_ref(self, ref: str) -> None:
        self._require_cdp().click(ref)

    def click_text(self, text: str) -> None:
        self._require_cdp().click_text(text)

    def press_key(self, key_spec: str) -> None:
        self._require_cdp().press(key_spec)

    def insert_text(self, text: str) -> None:
        self._require_cdp().insert_text(text)

    def type_into(self, ref: str, text: str) -> None:
        self._require_cdp().type_into(ref, text)

    def run(self, *args: str, check: bool = True, timeout: int = 60) -> str:
        """Backwards-compatible command shim delegating to typed Browser methods."""
        if not args:
            return ""
        cmd = args[0]
        try:
            if cmd == "tab" and len(args) >= 2:
                if args[1] == "new":
                    self.open_url(args[2] if len(args) >= 3 else "about:blank", timeout=float(timeout))
                    return ""
                if args[1] == "close":
                    self.close(close_target=True)
                    return ""
            if self._cdp is None:
                if check:
                    raise RuntimeError(f"CDP tab not attached or unsupported command: {' '.join(args[:2])}")
                return ""
            if cmd == "get" and len(args) >= 2 and args[1] == "url":
                return self.get_url()
            if cmd == "snapshot":
                return self.snapshot()
            if cmd == "click" and len(args) >= 2:
                self.click_ref(args[1])
                return ""
            if cmd == "find" and len(args) >= 4 and args[1] == "text" and args[3] == "click":
                self.click_text(args[2])
                return ""
            if cmd == "press" and len(args) >= 2:
                self.press_key(args[1])
                return ""
            if cmd == "keyboard" and len(args) >= 3 and args[1] == "inserttext":
                self.insert_text(args[2])
                return ""
            if cmd == "type" and len(args) >= 3:
                self.type_into(args[1], args[2])
                return ""
            if check:
                raise RuntimeError(f"CDP tab not attached or unsupported command: {' '.join(args[:2])}")
            return ""
        except (cdp.CDPError, RuntimeError) as exc:
            if check:
                raise RuntimeError(str(exc)) from exc
            return ""

    def wait_fn(self, js: str, timeout_ms: int, *, label: str = "") -> None:
        self._require_cdp().wait_fn(js, timeout_ms, label=label)

    def eval_js(self, js: str, *, retry: bool = False):
        if self._cdp is None:
            self.last_cdp_error = "CDP tab not attached"
            return None
        try:
            res = self._cdp.eval(js, retry=retry)
            self.last_cdp_error = ""
            return res
        except cdp.CDPError as exc:
            self.last_cdp_error = str(exc)
            return None

    def eval(self, js: str, *, retry: bool = False):
        return self.eval_js(js, retry=retry)

    def try_ref(self, pattern: str, tries: int = 2, delay: float = 0.5) -> str | None:
        for i in range(tries):
            m = re.search(pattern + r'[^\n]*?\bref=(e\d+)', self.snapshot())
            if m:
                return "@" + m.group(1)
            if i + 1 < tries:
                time.sleep(delay)
        return None

    def ref(self, pattern: str, tries: int = 10) -> str:
        found = self.try_ref(pattern, tries=tries, delay=1.0)
        if found:
            return found
        raise RuntimeError(f"couldn't find {pattern!r} on the page")

    @staticmethod
    def _allow_click_js_body(prefer_all: bool) -> str:
        return _gemini_dom.allow_click_js_body(prefer_all)

    def poll_state(self) -> dict:
        res = self.eval(_gemini_dom.poll_state_js(config.auto_allow_all()), retry=True)
        if not isinstance(res, dict):
            return {"url": "", "allowed": "", "generating": False, "thought": "", "reply": "", "status": "",
                    "thoughtCount": 0, "replyCount": 0, "responseCount": 0, "banners": []}
        allowed_val = res.get("allowed")
        allowed_str = ("Allow once" if allowed_val else "") if isinstance(allowed_val, bool) else str(allowed_val or "")
        return {
            "url": str(res.get("url") or ""), "allowed": allowed_str,
            "generating": bool(res.get("generating")), "thought": str(res.get("thought") or ""),
            "reply": str(res.get("reply") or ""), "status": str(res.get("status") or ""),
            "thoughtCount": int(res.get("thoughtCount") or 0),
            "replyCount": int(res.get("replyCount") or 0),
            "responseCount": int(res.get("responseCount") or 0),
            "banners": [str(x) for x in res["banners"]] if isinstance(res.get("banners"), list) else [],
        }

    def dom_chars(self) -> int:
        """Measure total conversation text length once (avoids per-poll string allocations)."""
        res = self.eval(_gemini_dom.DOM_CHARS_JS, retry=False)
        return int(res) if isinstance(res, int) and not isinstance(res, bool) and res > 0 else 0

    def upload_files(self, paths: list[str]) -> bool:
        if not paths or self._cdp is None:
            return False
        try:
            return self._cdp.set_file_input(paths)
        except (cdp.CDPError, OSError):
            return False


_SUBMODULES: tuple[types.ModuleType, ...] = (_gemini_dom, _launcher, _tab_pool, _stop_controller)
_ATTR_OWNER: dict[str, types.ModuleType] = {}
for _mod in _SUBMODULES:
    for _name in dir(_mod):
        if (
            _name in globals()
            and not (_name.startswith("__") and _name.endswith("__"))
            and not isinstance(getattr(_mod, _name, None), types.ModuleType)
        ):
            _ATTR_OWNER[_name] = _mod


class _ChromeFacade(types.ModuleType):
    """Propagate monkeypatches on ``agy_gemini.browser.chrome`` to the owning submodule."""

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        target = _ATTR_OWNER.get(name)
        if target is not None:
            setattr(target, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        target = _ATTR_OWNER.get(name)
        if target is not None and hasattr(target, name):
            delattr(target, name)


sys.modules[__name__].__class__ = _ChromeFacade
