"""Chromium discovery, direct CDP helpers, and the 1-tab warm pool."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

from agy_gemini.browser import cdp
from agy_gemini.core import config, winplat

WARM_SESSION = "agyg-warm"
_WARM_MAX_AGE = 30 * 60
_MAX_KEPT_SESSION_TABS = 4
_GOOGLE_VERIFICATION_URL_RE = re.compile(r"^https://(?:www\.)?google\.[^/]+/sorry(?:[/?#]|$)")

SIGNED_OUT_JS = (
    'location.hostname === "accounts.google.com" || '
    '[...document.querySelectorAll("a,button")].some(e => /^sign in$/i.test((e.innerText || "").trim()))'
)
EDITOR_READY_JS = (
    '!!document.querySelector(".ql-editor,'
    '[role=\\"textbox\\"][aria-label=\\"Ask Gemini\\"],'
    '[role=\\"textbox\\"][aria-label=\\"Enter a prompt for Gemini\\"]")'
    ' || location.hostname === "accounts.google.com"'
)
VISIBLE_DIALOG_JS = (
    'const ds=[...document.querySelectorAll(\'[role="dialog"],[aria-modal="true"]\')].filter(el=>{'
    'const r=el.getBoundingClientRect(),s=getComputedStyle(el);'
    'return r.width>0&&r.height>0&&s.visibility!=="hidden"&&s.display!=="none"&&s.opacity!=="0";});'
    'const d=ds.length?ds[ds.length-1]:null;'
    'const h=d?.querySelector(\'h1,h2,h3,[role="heading"]\');'
    'const dialog=d?{heading:(h?.innerText||"").trim(),text:(d.innerText||"").trim().slice(0,240)}:null;'
)
BANNERS_JS = (
    'const banners=(typeof generating!=="undefined"&&generating)?[]:[...document.querySelectorAll(\'[role="alert"],[role="status"],'
    '.mat-mdc-snack-bar-container,.mdc-snackbar,[class*="toast"],[class*="banner"],[class*="limit"]\')]'
    '.filter(el=>{if(el.closest("header,nav"))return false;'
    'const r=el.getBoundingClientRect(),s=getComputedStyle(el);'
    'return r.width>0&&r.height>0&&s.visibility!=="hidden"&&s.display!=="none";})'
    '.map(el=>(el.innerText||"").trim()).filter(Boolean);'
)

_BROWSER_LOCATIONS = (
    ("Google/Chrome/Application/chrome.exe", ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")),
    ("Microsoft/Edge/Application/msedge.exe", ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")),
    ("BraveSoftware/Brave-Browser/Application/brave.exe", ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")),
    ("Vivaldi/Application/vivaldi.exe", ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)")),
    ("Chromium/Application/chrome.exe", ("LOCALAPPDATA",)),
)


def normalize_url(url: str | None) -> str:
    if not url:
        return ""
    p = urllib.parse.urlsplit(str(url).strip())
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path.rstrip("/"), "", ""))


def profile_dir() -> Path:
    raw = (os.environ.get("AGY_GEMINI_BROWSER_PROFILE") or "").strip()
    return Path(raw).expanduser() if raw else config.BROWSER_PROFILE


def browser_args() -> list[str]:
    return winplat.split_args(os.environ.get("AGY_GEMINI_BROWSER_ARGS", ""))


def browser_env() -> dict[str, str]:
    env = dict(os.environ)
    if os.environ.get("AGY_GEMINI_STRIP_PROXY") == "1":
        env = {k: v for k, v in env.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
    return env


def browser_session(project: Path, run_key: str | None = None) -> str:
    base = str(Path(project).resolve())
    if run_key:
        return "agyg-" + hashlib.sha1(f"{base}|{run_key}".encode()).hexdigest()[:10]
    return "agyg-" + hashlib.sha1(base.encode()).hexdigest()[:8]


def installed_browsers() -> list[str]:
    """Distinct installed Chromium-based browsers on Windows in preference order."""
    found: list[str] = []
    for rel, env_names in _BROWSER_LOCATIONS:
        for env_name in env_names:
            base = os.environ.get(env_name) or ""
            if base:
                candidate = os.path.join(base, *rel.split("/"))
                if os.path.isfile(candidate) and candidate not in found:
                    found.append(candidate)
    return found


def browser_binary() -> str | None:
    configured = (os.environ.get("AGY_GEMINI_BROWSER") or "").strip()
    if configured:
        expanded = os.path.expandvars(os.path.expanduser(configured.strip("'\"")))
        return os.path.abspath(expanded) if os.path.isfile(expanded) else shutil.which(expanded)
    found = installed_browsers()
    return found[0] if found else None


# ---------------------------------------------------------------- CDP helpers
def _cdp_json(path: str, port: int | None = None, timeout: float = 2.0):
    p = port if port is not None else config.cdp_port()
    code, body = config.http_get(f"http://127.0.0.1:{p}{path}", timeout=timeout, bypass_proxy=True)
    if code != 200:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def cdp_version(port: int | None = None, timeout: float = 2.0) -> tuple[bool, str]:
    info = _cdp_json("/json/version", port, timeout)
    if not isinstance(info, dict) or not info:
        return False, ""
    return True, str(info.get("Browser") or "Chromium")


def running_headless() -> bool | None:
    info = _cdp_json("/json/version")
    if not isinstance(info, dict) or not info:
        return None
    return "HeadlessChrome" in str(info.get("User-Agent", "")) or "HeadlessChrome" in str(info.get("Browser", ""))


def cdp_up() -> bool:
    return cdp_version()[0]


def cdp_pages(port: int | None = None) -> list[dict]:
    data = _cdp_json("/json/list", port, 2.5)
    return [t for t in data if isinstance(t, dict) and t.get("type") == "page"] if isinstance(data, list) else []


def close_cdp_target(target_id: str, port: int | None = None) -> bool:
    if not target_id:
        return False
    p = port if port is not None else config.cdp_port()
    try:
        with config.file_lock(config.STATE_DIR / "chrome-close.lock", timeout=5.0):
            pages = cdp_pages(p)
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
    all_pages = cdp_pages()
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
    try:
        tid, _ = cdp.create_tab(config.cdp_port(), url, timeout=float(timeout))
        return subprocess.CompletedProcess(["cdp", "tab", "new", url], 0, tid, "")
    except cdp.CDPError as exc:
        return subprocess.CompletedProcess(["cdp", "tab", "new", url], 1, "", str(exc))


_EXPLICIT_WINDOW_FLAGS = frozenset({"--start-maximized", "--start-fullscreen", "--kiosk"})
_DEFAULT_WINDOW_WIDTH = 800
_DEFAULT_WINDOW_HEIGHT = 600


def _window_should_stay_minimized() -> bool:
    if config.headless_browser_enabled():
        return False
    if (config.CACHE_DIR / "verify-visible.flag").exists():
        return False
    arg_flags = {a.split("=", 1)[0] for a in browser_args()}
    return not bool(arg_flags & _EXPLICIT_WINDOW_FLAGS)


def _auto_window_work_area() -> tuple[int, int, int, int] | None:
    arg_flags = {a.split("=", 1)[0] for a in browser_args()}
    if "--window-position" in arg_flags or bool(arg_flags & _EXPLICIT_WINDOW_FLAGS):
        return None
    return winplat.work_area()


def _with_target_session(target_id: str, action) -> bool:
    pages = [p for p in cdp_pages() if p.get("webSocketDebuggerUrl")]
    if not pages:
        return False
    chosen = next((p for p in pages if target_id and str(p.get("id") or "") == target_id), pages[0])
    ws_url = str(chosen.get("webSocketDebuggerUrl") or "")
    tid = str(chosen.get("id") or "")
    if not ws_url:
        return False
    sess: cdp.CDPSession | None = None
    try:
        sess = cdp.CDPSession(config.cdp_port(), tid, ws_url)
        return bool(action(sess))
    except (cdp.CDPError, OSError):
        return False
    finally:
        if sess is not None:
            sess.close(close_target=False)


def restore_window(target_id: str = "") -> bool:
    wa = _auto_window_work_area()
    return _with_target_session(target_id, lambda sess: sess.restore_window(work_area=wa))


def position_window_bottom_left(target_id: str = "") -> bool:
    wa = _auto_window_work_area()
    return _with_target_session(target_id, lambda sess: sess.position_window_bottom_left(work_area=wa))


def minimize_window(target_id: str = "") -> bool:
    wa = _auto_window_work_area()
    ok = _with_target_session(target_id, lambda sess: sess.minimize_window(work_area=wa))
    pid = config.read_pid(config.BROWSER_PID) if config.BROWSER_PID.exists() else None
    if pid and winplat.pid_alive(pid):
        if winplat.minimize_pid_windows(pid) > 0:
            ok = True
    return ok


# ---------------------------------------------------------------- Chromium lifecycle
def _ensure_browser_via_server(*, visible: bool | None) -> bool:
    """Delegate Chrome launch to the long-lived local MCP server so it lives outside ephemeral ACP job objects."""
    if (os.environ.get("AGY_GEMINI_BROWSER_DIRECT") or "").strip().lower() in ("1", "true", "yes"):
        return False
    server_pid = config.read_pid(config.SERVER_PID) if config.SERVER_PID.exists() else None
    if not server_pid or server_pid == os.getpid() or not winplat.pid_alive(server_pid):
        return False
    settings = config.server_settings()
    token_file = Path(settings["STATE_DIR"]).expanduser() / "browser-ensure.token"
    try:
        token = token_file.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if not token:
        return False
    port = settings["PORT"]
    query = "" if visible is None else f"?visible={'1' if visible else '0'}"
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/browser/ensure{query}",
        data=b"",
        method="POST",
        headers={"X-AGY-Browser-Token": token},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=35.0) as resp:
            if resp.status == 200 and cdp_up():
                return True
    except (OSError, urllib.error.URLError, ValueError):
        pass
    return False


def ensure_browser(*, visible: bool | None = None, via_server: bool = True) -> None:
    verifying = (config.CACHE_DIR / "verify-visible.flag").exists()
    if cdp_up():
        if visible is True:
            restore_window()
        elif visible is None and not config.headless_browser_enabled() and not verifying:
            position_window_bottom_left()
        return
    if via_server and _ensure_browser_via_server(visible=visible):
        return
    with config.file_lock(config.CACHE_DIR / "browser-start.lock"):
        if not cdp_up():
            _launch_browser(visible=visible)
        elif visible is True:
            restore_window()
        elif visible is None and not config.headless_browser_enabled() and not (config.CACHE_DIR / "verify-visible.flag").exists():
            position_window_bottom_left()


def _launch_browser(*, visible: bool | None) -> None:
    binary = browser_binary()
    if not binary:
        configured = (os.environ.get("AGY_GEMINI_BROWSER") or "").strip()
        if configured:
            raise RuntimeError(f"configured browser {configured!r} (AGY_GEMINI_BROWSER) was not found")
        raise RuntimeError("no Chrome/Edge/Brave/Vivaldi found (install one or set AGY_GEMINI_BROWSER)")
    prof = profile_dir()
    prof.mkdir(parents=True, exist_ok=True)
    headless = config.headless_browser_enabled() if visible is None else not visible
    args = [a for a in browser_args() if a.split("=", 1)[0] != "--headless"]
    arg_flags = {a.split("=", 1)[0] for a in args}
    no_activate = False
    if headless:
        args.append("--headless")
    else:
        no_activate = visible is None and not bool(arg_flags & _EXPLICIT_WINDOW_FLAGS)
        if "--window-position" not in arg_flags and not bool(arg_flags & _EXPLICIT_WINDOW_FLAGS):
            if (pos := winplat.bottom_left_window_position(_DEFAULT_WINDOW_WIDTH, _DEFAULT_WINDOW_HEIGHT)):
                args.append(f"--window-position={pos[0]},{pos[1]}")
                if "--window-size" not in arg_flags:
                    args.append(f"--window-size={_DEFAULT_WINDOW_WIDTH},{_DEFAULT_WINDOW_HEIGHT}")
        for flag in (
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-background-timer-throttling",
        ):
            if flag not in arg_flags:
                args.append(flag)
    profile_name = (os.environ.get("AGY_GEMINI_BROWSER_PROFILE_DIR") or "Default").strip() or "Default"
    log_fd = config.open_log_file(config.BROWSER_LOG, 2 * 1024 * 1024)
    try:
        proc = winplat.popen_detached(
            [binary, f"--user-data-dir={prof}", f"--profile-directory={profile_name}",
             "--remote-debugging-address=127.0.0.1", f"--remote-debugging-port={config.cdp_port()}",
             "--no-first-run", "--no-default-browser-check", *args, "about:blank"],
            stdout=subprocess.DEVNULL, stderr=log_fd, stdin=subprocess.DEVNULL, env=browser_env(),
            hide_window=headless,
            show_window=winplat.SW_SHOWNOACTIVATE if no_activate else None,
            breakaway=True)
    finally:
        os.close(log_fd)
    try:
        config.write_private(config.BROWSER_PID, str(proc.pid), fsync=False)
    except OSError:
        pass
    for _ in range(60):
        if cdp_up():
            return
        time.sleep(0.5)
    raise RuntimeError(f"Browser didn't come up on debugging port {config.cdp_port()} (log: {config.BROWSER_LOG})")


def clear_stale_pid() -> bool:
    """Delete ``browser.pid`` when it points to a dead or invalid process."""
    if not config.BROWSER_PID.exists():
        return False
    pid = config.read_pid(config.BROWSER_PID)
    if pid and winplat.pid_alive(pid):
        return False
    config.BROWSER_PID.unlink(missing_ok=True)
    return True


def stop_browser() -> str:
    if not config.BROWSER_PID.exists():
        return "No browser pid recorded (it may have been started outside AGY-Gemini)."
    pid = config.read_pid(config.BROWSER_PID)
    if pid and winplat.pid_alive(pid):
        winplat.kill_tree(pid)
        winplat.wait_pid_gone(pid, 5)
        msg = f"Stopped browser process {pid}."
    else:
        msg = "The recorded browser process is no longer running."
    config.BROWSER_PID.unlink(missing_ok=True)
    return msg


# ---------------------------------------------------------------- browser automation wrapper
class Browser:
    """Browser tab automation via direct Python CDP WebSocket."""

    def __init__(self, project: Path | None = None, *, session: str | None = None, run_key: str | None = None):
        self.session = session or browser_session(project if project is not None else Path.cwd(), run_key=run_key)
        self.port = config.cdp_port()
        self._cdp: cdp.CDPSession | None = None
        self.target_id: str = ""
        self.last_cdp_error: str = ""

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
                close_cdp_target(tid, self.port)
            self.target_id = ""

    def activate_composer(self) -> None:
        if self._cdp is None:
            return
        self._cdp.set_focus_emulation(True)
        try:
            self._cdp.eval(
                'document.querySelector(".ql-editor,[role=\\"textbox\\"][aria-label=\\"Ask Gemini\\"],'
                '[role=\\"textbox\\"][aria-label=\\"Enter a prompt for Gemini\\"],'
                '[role=\\"textbox\\"][aria-label*=\\"Describe\\"]")?.focus()',
                timeout=5.0, await_promise=False)
        except cdp.CDPError:
            pass

    def _run_cdp(self, *args: str, timeout: int = 60) -> str | None:
        if not args:
            return ""
        cmd = args[0]
        if cmd == "wait" and len(args) == 2 and args[1].isdigit():
            time.sleep(int(args[1]) / 1000.0)
            return ""
        if cmd == "tab" and len(args) >= 2:
            if args[1] == "new":
                url = args[2] if len(args) >= 3 else "about:blank"
                if self._cdp is not None:
                    self._cdp.close(close_target=False)
                tid, ws = cdp.create_tab(self.port, url, timeout=min(float(timeout), 20.0))
                try:
                    self._cdp = cdp.CDPSession(self.port, tid, ws, timeout=min(float(timeout), 20.0))
                except Exception:
                    close_cdp_target(tid, self.port)
                    raise
                self.target_id = tid
                return ""
            if args[1] == "close":
                self.close(close_target=True)
                return ""
        if self._cdp is None:
            return None
        if cmd == "get" and len(args) >= 2 and args[1] == "url":
            return self._cdp.get_url()
        if cmd == "eval" and len(args) >= 2:
            return json.dumps(self._cdp.eval(args[1], timeout=float(timeout)))
        if cmd == "snapshot":
            return self._cdp.snapshot()
        if cmd == "click" and len(args) >= 2:
            self._cdp.click(args[1])
            return ""
        if cmd == "find" and len(args) >= 4 and args[1] == "text" and args[3] == "click":
            self._cdp.click_text(args[2])
            return ""
        if cmd == "press" and len(args) >= 2:
            self._cdp.press(args[1])
            return ""
        if cmd == "keyboard" and len(args) >= 3 and args[1] == "inserttext":
            self._cdp.insert_text(args[2])
            return ""
        if cmd == "type" and len(args) >= 3:
            self._cdp.type_into(args[1], args[2])
            return ""
        return None

    def run(self, *args: str, check: bool = True, timeout: int = 60) -> str:
        try:
            res = self._run_cdp(*args, timeout=timeout)
            if res is not None:
                return res
            if check:
                raise RuntimeError(f"CDP tab not attached or unsupported command: {' '.join(args[:2])}")
            return ""
        except (cdp.CDPError, RuntimeError) as exc:
            if check:
                raise RuntimeError(str(exc)) from exc
            return ""

    def wait_fn(self, js: str, timeout_ms: int, *, label: str = "") -> None:
        if self._cdp is None:
            raise RuntimeError("CDP tab not attached")
        self._cdp.wait_fn(js, timeout_ms, label=label)

    def eval(self, js: str, *, retry: bool = False):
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

    def try_ref(self, pattern: str, tries: int = 2, delay: float = 0.5) -> str | None:
        for i in range(tries):
            m = re.search(pattern + r'[^\n]*?\bref=(e\d+)', self.run("snapshot", "-i"))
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
        if prefer_all:
            return (
                'const btns=[...document.querySelectorAll("button")]'
                '.filter(b=>!b.disabled&&b.getAttribute("aria-disabled")!=="true");'
                'const txt=b=>(b.innerText||"").replace(/\\s+/g," ").trim();'
                'const allow=btns.filter(b=>/^(always allow|allow all|allow for this chat)$/i.test(txt(b))).pop()||'
                'btns.filter(b=>/^allow once$/i.test(txt(b))).pop()||'
                'btns.filter(b=>{'
                'if(!/^allow$/i.test(txt(b)))return false;'
                'let p=b.parentElement;'
                'for(let i=0;i<5&&p&&p!==document.body&&p!==document.documentElement;i++,p=p.parentElement){'
                'if([...p.querySelectorAll("button")].some(x=>x!==b&&/^don[\x27\u2019]t allow$/i.test(txt(x))))return true;'
                '}return false;}).pop();'
                'let allowed="";if(allow){allowed=txt(allow);allow.click();}'
            )
        return (
            'const allow=[...document.querySelectorAll("button")]'
            '.filter(b=>/^allow once$/i.test((b.innerText||"").trim())&&!b.disabled&&b.getAttribute("aria-disabled")!=="true").pop();'
            'let allowed="";if(allow){allowed=(allow.innerText||"").trim();allow.click();}'
        )

    def poll_state(self) -> dict:
        res = self.eval(
            '(()=>{' + self._allow_click_js_body(config.auto_allow_all()) +
            'const stopBtn=!!document.querySelector("button[aria-label*=\\"Stop\\"]");'
            'const busyEl=[...document.querySelectorAll("[aria-busy=\\"true\\"],mat-progress-bar")].some(el=>{'
            'if(el.closest("header,nav"))return false;'
            'const r=el.getBoundingClientRect(),s=getComputedStyle(el);'
            'return r.width>0&&r.height>0&&s.visibility!=="hidden"&&s.display!=="none";});'
            'const generating=stopBtn||busyEl;'
            'const thoughtEls=[...document.querySelectorAll("model-thoughts,.thought-content,.thinking-content")];'
            'const thought=(thoughtEls[thoughtEls.length-1]?.innerText||"").trim();'
            'const replyEls=[...document.querySelectorAll("message-content")];'
            'const reply=(replyEls[replyEls.length-1]?.innerText||"");'
            'const mrEls=[...document.querySelectorAll("model-response")];'
            'const status=(mrEls[mrEls.length-1]?.innerText||"").trim().split(/\\n+/)[0].slice(0,120);'
            + BANNERS_JS +
            'return {url:location.href,allowed,generating,thought,reply,status,'
            'thoughtCount:thoughtEls.length,replyCount:replyEls.length,responseCount:mrEls.length,banners};})()',
            retry=True,
        )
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
        res = self.eval(
            '(()=>{'
            'let n=0;'
            'for(const e of document.querySelectorAll("user-query,model-response"))n+=(e.textContent||"").length;'
            'return n;})()',
            retry=False,
        )
        return int(res) if isinstance(res, int) and not isinstance(res, bool) and res > 0 else 0

    def upload_files(self, paths: list[str]) -> bool:
        if not paths or self._cdp is None:
            return False
        try:
            return self._cdp.set_file_input(paths)
        except (cdp.CDPError, OSError):
            return False


# ---------------------------------------------------------------- warm tab pool & session tabs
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


def _is_blank_gemini_url(url: str) -> bool:
    p = urllib.parse.urlsplit(url or "")
    return p.netloc.lower() == "gemini.google.com" and bool(re.fullmatch(r"(?:/u/\d+)?/app/?", p.path or ""))


def with_ui_lang(url: str) -> str:
    lang = (os.environ.get("AGY_GEMINI_UI_LANG") or "").strip()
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


def claim_warm_tab(account: str = "", owner: str = "") -> bool:
    if not config.warm_tab_enabled() or not cdp_up():
        return False
    want_acct = (account or (os.environ.get("AGY_GEMINI_ACCOUNT") or "").strip()).strip().lower()
    now = time.time()
    try:
        with config.file_lock(config.WARM_TAB_FILE.with_suffix(".lock")):
            st = read_warm_state()
            if not st or (st.get("busy") and winplat.pid_alive(int(st.get("pid") or 0))):
                return False
            if now - float(st.get("created") or 0) > _WARM_MAX_AGE or (st.get("account") or "").strip().lower() != want_acct:
                return False
            tab = next((p for p in cdp_pages() if p.get("id") == str(st.get("target_id") or "")), None)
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
    if not cid or not cdp_up():
        return None
    return next((str(p.get("id") or "") for p in cdp_pages()
                 if conversation_id(str(p.get("url") or "")) == cid and p.get("id")), None)


_FIND_STOP_BTN_JS = """(() => {
  const sel = 'button[aria-label*="Stop"], button[aria-label*="stop"], button[data-test-id*="stop"], button.stop-button';
  const nonGenLabel = /stop\\s+(listening|speaking|reading|recording|dictation|audio|video)/i;
  const nonGenAnc = 'header, nav, model-response, message-content, audio, video';
  const visible = el => {
    if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
    if (el.closest(nonGenAnc)) return false;
    if (nonGenLabel.test(el.getAttribute('aria-label') || '')) return false;
    const st = getComputedStyle(el);
    if (st.visibility === 'hidden' || st.display === 'none' || parseFloat(st.opacity || '1') <= 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const editor = document.querySelector('.ql-editor,[role="textbox"][aria-label*="Gemini"],[contenteditable="true"],textarea');
  const composer = (editor && editor.closest('input-area-v2, .input-area-container, form, .text-input-field, [class*="input-area"]'))
    || document.querySelector('input-area-v2, .input-area-container, .text-input-field');
  if (composer) {
    const inComposer = [...composer.querySelectorAll(sel)].find(visible);
    if (inComposer) return inComposer;
    const iconNames = new Set(['stop', 'stop_circle', 'stop_circle_outline']);
    for (const btn of composer.querySelectorAll('button')) {
      if (!visible(btn)) continue;
      const icon = btn.querySelector('mat-icon, [fonticon]');
      if (!icon) continue;
      const name = (icon.getAttribute('fonticon') || icon.textContent || '').trim().toLowerCase();
      if (iconNames.has(name)) return btn;
    }
  }
  return [...document.querySelectorAll(sel)].find(visible) || null;
})"""

_IS_GENERATING_JS = f"(() => !!{_FIND_STOP_BTN_JS}())()"

_STOP_GENERATION_JS = f"""(() => {{
  const btn = {_FIND_STOP_BTN_JS}();
  if (!btn) return false;
  btn.click();
  return true;
}})()"""


def stop_generation_on_target(
    target_id: str,
    *,
    timeout: float = 4.0,
    settle_timeout: float = 5.0,
    abort: threading.Event | None = None,
) -> bool:
    """Click Gemini's Stop button on a live tab over CDP and wait for generation to settle."""
    tid = (target_id or "").strip()
    if not tid or (abort is not None and abort.is_set()) or not cdp_up():
        return False
    port = config.cdp_port()
    ws_url = cdp.find_target_ws(port, tid, timeout=min(timeout, 2.0))
    if not ws_url or (abort is not None and abort.is_set()):
        return False
    sess = None
    try:
        sess = cdp.CDPSession(port, tid, ws_url, timeout=timeout)
        if abort is not None and abort.is_set():
            return False
        clicked = bool(sess.eval(_STOP_GENERATION_JS, timeout=timeout))
        if not clicked:
            return False
        deadline = time.monotonic() + max(0.25, float(settle_timeout))
        reclicked = False
        reclick_at = time.monotonic() + max(0.5, float(settle_timeout) / 2.0)
        while time.monotonic() < deadline:
            if abort is not None and abort.is_set():
                return False
            time.sleep(0.25)
            if abort is not None and abort.is_set():
                return False
            if sess.eval(_IS_GENERATING_JS, timeout=min(timeout, 2.0)) is False:
                return True
            if not reclicked and time.monotonic() >= reclick_at:
                reclicked = True
                if abort is not None and abort.is_set():
                    return False
                sess.eval(_STOP_GENERATION_JS, timeout=min(timeout, 2.0))
        if abort is not None and abort.is_set():
            return False
        return sess.eval(_IS_GENERATING_JS, timeout=min(timeout, 2.0)) is False
    except (cdp.CDPError, OSError):
        return False
    finally:
        if sess is not None:
            sess.close(close_target=False)


def stop_chat_tabs(
    chat_url: str | None = None,
    *,
    target_id: str = "",
    abort: threading.Event | None = None,
) -> int:
    """Click Stop on any open Gemini tab matching ``target_id`` or ``chat_url``."""
    if abort is not None and abort.is_set():
        return 0
    tids: list[str] = []
    if (tid := (target_id or "").strip()):
        tids.append(tid)
    cid = conversation_id(chat_url or "")
    if cid and cdp_up():
        for p in cdp_pages():
            ptid = str(p.get("id") or "")
            if ptid and ptid not in tids and conversation_id(str(p.get("url") or "")) == cid:
                tids.append(ptid)
    stopped = 0
    for tid in tids:
        if abort is not None and abort.is_set():
            break
        ok = (
            stop_generation_on_target(tid, abort=abort)
            if abort is not None
            else stop_generation_on_target(tid)
        )
        if ok:
            stopped += 1
    return stopped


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


def prune_idle_tabs() -> None:
    pid = config.read_pid(config.BROWSER_PID)
    if not pid or not winplat.pid_alive(pid):
        return
    if (config.CACHE_DIR / "verify-visible.flag").exists():
        return
    protected = config.active_tab_targets()
    try:
        with config.file_lock(config.SESSION_TABS_FILE.with_suffix(".lock")):
            tabs = read_session_tabs()
            if tabs:
                now, ttl = time.time(), config.session_tab_ttl()
                open_ids = {str(p.get("id") or "") for p in cdp_pages()}
                changed = False
                for cid, info in list(tabs.items()):
                    tid, ts = str((info or {}).get("target_id") or ""), float((info or {}).get("ts") or 0)
                    if not tid or tid not in open_ids:
                        tabs.pop(cid, None)
                        changed = True
                    elif tid not in protected and now - ts > ttl:
                        if close_cdp_target(tid):
                            open_ids.discard(tid)
                            tabs.pop(cid, None)
                            changed = True
                if changed:
                    write_session_tabs(tabs)
    except (OSError, TimeoutError, ValueError):
        pass
    try:
        with config.file_lock(config.WARM_TAB_FILE.with_suffix(".lock")):
            pages, state = cdp_pages(), read_warm_state()
            if state.get("busy") and winplat.pid_alive(int(state.get("pid") or 0)):
                return
            prewarming = _prewarm_in_progress()
            empty = [p for p in pages if p.get("url") == "about:blank" or _is_blank_gemini_url(str(p.get("url") or ""))]
            keep = next((p for p in empty if p.get("id") == state.get("target_id")), None)
            if not keep and len(empty) == len(pages):
                keep = next((p for p in empty if p.get("url") == "about:blank"), None) or next(iter(empty), None)
            for tab in empty:
                tid = str(tab.get("id") or "")
                if prewarming and _is_blank_gemini_url(str(tab.get("url") or "")):
                    continue
                if tab is not keep and tid not in protected:
                    close_cdp_target(tid)
    except (OSError, TimeoutError):
        pass


def _prewarm_in_progress() -> bool:
    try:
        with config.file_lock(config.CACHE_DIR / "warm-prewarm.lock", blocking=False):
            return False
    except (BlockingIOError, TimeoutError):
        return True
    except OSError:
        return False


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
    if cdp_up():
        try:
            for page in cdp_pages():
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
    if not cdp_up():
        return 0
    warm_tid = ""
    if exclude_warm:
        st = read_warm_state()
        if st and not (st.get("busy") and winplat.pid_alive(int(st.get("pid") or 0))):
            warm_tid = str(st.get("target_id") or "")
    count = 0
    for page in cdp_pages():
        url = str(page.get("url") or "")
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        if host != "gemini.google.com":
            continue
        if exclude_warm and warm_tid and str(page.get("id") or "") == warm_tid and _is_blank_gemini_url(url):
            continue
        count += 1
    return count


_PREWARM_READY_JS = f"({EDITOR_READY_JS}) || /^https:\\/\\/(?:www\\.)?google\\.[^/]+\\/sorry(?:[/?#]|$)/.test(location.href)"


def prewarm_tab(account: str | None = None, *, sync: bool = False) -> bool:
    if not config.warm_tab_enabled() or not cdp_up() or verification_active():
        return False
    acct = ((os.environ.get("AGY_GEMINI_ACCOUNT") or "").strip() if account is None else account).strip()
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
                                   stdin=subprocess.DEVNULL, env=browser_env(), breakaway=True)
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
                    tab = next((p for p in cdp_pages() if p.get("id") == st.get("target_id")), None)
                    if tab and _is_blank_gemini_url(str(tab.get("url") or "")):
                        if (st.get("account") or "").strip().lower() == acct.lower():
                            return True
                        close_cdp_target(str(tab["id"]))
                        config.WARM_TAB_FILE.unlink(missing_ok=True)
            if not pace_new_tab(abort_fn=lambda: not config.warm_tab_enabled() or verification_active()):
                return False
            if not config.warm_tab_enabled() or not cdp_up() or verification_active():
                return False
            before = {p.get("id") for p in cdp_pages()}
            br = Browser(session=WARM_SESSION)
            keep_target = False
            try:
                br.run("tab", "new", gemini_chat_url(acct), check=False, timeout=30)
                br.wait_fn(_PREWARM_READY_JS, 25000)
                landed = br.run("get", "url", check=False) or ""
                if is_verification_url(landed):
                    return False
                target_id = br.target_id or ""
                if not target_id:
                    new_tabs = [p for p in cdp_pages() if p.get("id") not in before and _is_blank_gemini_url(str(p.get("url") or ""))]
                    if not new_tabs:
                        return False
                    target_id = str(new_tabs[-1]["id"])
                with config.file_lock(config.WARM_TAB_FILE.with_suffix(".lock")):
                    live_pages = cdp_pages()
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
