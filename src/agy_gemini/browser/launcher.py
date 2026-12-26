"""Chromium binary discovery, launch/stop lifecycle, server delegation, and window placement."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from agy_gemini.browser import cdp
from agy_gemini.core import config, winplat

_BROWSER_LOCATIONS = (
    ("Google/Chrome/Application/chrome.exe", ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")),
    ("Microsoft/Edge/Application/msedge.exe", ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")),
    ("BraveSoftware/Brave-Browser/Application/brave.exe", ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")),
    ("Vivaldi/Application/vivaldi.exe", ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)")),
    ("Chromium/Application/chrome.exe", ("LOCALAPPDATA",)),
)

_EXPLICIT_WINDOW_FLAGS = frozenset({"--start-maximized", "--start-fullscreen", "--kiosk"})
_DEFAULT_WINDOW_WIDTH = 800
_DEFAULT_WINDOW_HEIGHT = 600


def profile_dir() -> Path:
    raw = config.setting("AGY_GEMINI_BROWSER_PROFILE").strip()
    return Path(raw).expanduser() if raw else config.BROWSER_PROFILE


def browser_args() -> list[str]:
    return winplat.split_args(config.setting("AGY_GEMINI_BROWSER_ARGS"))


def browser_env() -> dict[str, str]:
    env = dict(os.environ)
    if config.setting("AGY_GEMINI_STRIP_PROXY") == "1":
        env = {k: v for k, v in env.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
    return env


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
    configured = config.setting("AGY_GEMINI_BROWSER").strip()
    if configured:
        expanded = os.path.expandvars(os.path.expanduser(configured.strip("'\"")))
        return os.path.abspath(expanded) if os.path.isfile(expanded) else shutil.which(expanded)
    found = installed_browsers()
    return found[0] if found else None


# ---------------------------------------------------------------- CDP HTTP inspection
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


# ---------------------------------------------------------------- Window placement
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
    if config.setting("AGY_GEMINI_BROWSER_DIRECT").strip().lower() in ("1", "true", "yes"):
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
        configured = config.setting("AGY_GEMINI_BROWSER").strip()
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
        args.extend(
            flag
            for flag in (
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
                "--disable-background-timer-throttling",
            )
            if flag not in arg_flags
        )
    profile_name = (config.setting("AGY_GEMINI_BROWSER_PROFILE_DIR") or "Default").strip() or "Default"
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
