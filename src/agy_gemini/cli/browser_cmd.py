"""Bridge browser control commands (``agy-gemini browser``)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

from agy_gemini.browser import chrome
from agy_gemini.core import config, winplat
from agy_gemini.runtime import runner


def _stop_bridge_browser() -> int:
    pid = config.read_pid(config.BROWSER_PID)
    if pid and winplat.pid_alive(pid):
        print(chrome.stop_browser())
        return 0
    if chrome.cdp_up():
        print(
            f"Refusing to stop the browser on CDP port {config.cdp_port()}: AGY-Gemini did not start it "
            f"(no live pid record in {config.BROWSER_PID}). Close it yourself.",
            file=sys.stderr,
        )
        return 1
    config.BROWSER_PID.unlink(missing_ok=True)
    print("Bridge browser is not running.")
    return 0


def _start_bridge_browser(*, visible: bool | None = None) -> int:
    try:
        chrome.ensure_browser(visible=visible)
        return 0
    except Exception as e:
        print(f"agy-gemini browser: {e}", file=sys.stderr)
        return 1


def _restart_browser_if_running(no_restart: bool) -> int:
    if not chrome.cdp_up() or no_restart:
        return 0
    busy = len(runner.active_runs())
    if busy:
        print(f"{busy} chat(s) are using the bridge browser; run `agy-gemini browser restart` when done.", file=sys.stderr)
        return 0
    rc = _stop_bridge_browser()
    return rc if rc else _start_bridge_browser()


def cmd_browser(argv: list[str]) -> int:
    sub = argv[0] if argv else "show"
    rest = argv[1:] if argv else []
    no_restart = sub in ("use", "reset") and "--no-restart" in rest
    if no_restart:
        rest = [a for a in rest if a != "--no-restart"]
    if sub == "status":
        sub = "show"

    if sub == "show":
        if rest:
            print("usage: agy-gemini browser show", file=sys.stderr)
            return 2
        running, label = chrome.cdp_version()
        binary = chrome.browser_binary()
        configured = config.effective_setting("AGY_GEMINI_BROWSER", "")[0]
        pid = config.read_pid(config.BROWSER_PID)
        ours = bool(pid and winplat.pid_alive(pid))
        if configured and not binary:
            print(f"Browser:  {configured} (configured via AGY_GEMINI_BROWSER - NOT FOUND)")
        elif binary:
            print(f"Browser:  {binary}" + (" (configured)" if configured else " (auto-detected)"))
        else:
            print("Browser:  none found (install Chrome/Edge or run: agy-gemini browser use <name|path>)")
        print(f"Profile:  {chrome.profile_dir()}\nCDP port: {config.cdp_port()}")
        if running:
            who = f"started by AGY-Gemini, pid {pid}" if ours else "not started by AGY-Gemini (attached)"
            mode = "headless" if chrome.running_headless() else "visible"
            print(f"Status:   running - {label or 'Chromium'} ({mode}, {who})\nTabs:     {len(chrome.cdp_pages())}")
        else:
            print("Status:   not running")
        return 0

    if sub == "list":
        if rest:
            print("usage: agy-gemini browser list", file=sys.stderr)
            return 2
        installed = chrome.installed_browsers()
        active = chrome.browser_binary()
        active_real = os.path.normcase(os.path.realpath(active)) if active else ""
        if not installed and not active:
            print("No Chromium-based browsers found in the usual install locations.")
            return 0
        shown: set[str] = set()
        for path in installed:
            real = os.path.normcase(os.path.realpath(path))
            shown.add(real)
            in_use = bool(active_real and real == active_real)
            print(f"  {'*' if in_use else ' '} {path}" + ("  (in use)" if in_use else ""))
        if active and active_real not in shown:
            print(f"  * {active}  (in use, configured)")
        return 0

    if sub == "use":
        if len(rest) != 1:
            print("usage: agy-gemini browser use NAME|PATH [--no-restart]", file=sys.stderr)
            return 2
        target = rest[0].strip()
        if not target or "\n" in target or "\r" in target:
            print("agy-gemini browser use: invalid browser name or path", file=sys.stderr)
            return 2
        expanded = os.path.expanduser(target.strip("'\""))
        resolved = expanded if os.path.isfile(expanded) else shutil.which(expanded)
        if not resolved:
            print(f"agy-gemini browser use: {target!r} not found on PATH or as a file", file=sys.stderr)
            return 1
        resolved = os.path.abspath(resolved)
        config.set_config_value("AGY_GEMINI_BROWSER", resolved)
        print(f"Set AGY_GEMINI_BROWSER={resolved}")
        return _restart_browser_if_running(no_restart)

    if sub == "reset":
        if rest:
            print("usage: agy-gemini browser reset [--no-restart]", file=sys.stderr)
            return 2
        removed = config.unset_config_value("AGY_GEMINI_BROWSER")
        detected = chrome.browser_binary()
        msg = "Cleared AGY_GEMINI_BROWSER" if removed else "AGY_GEMINI_BROWSER was not set"
        print(f"{msg} (auto-detect: {detected or 'none found'}).")
        return _restart_browser_if_running(no_restart) if detected else 0

    if sub == "open":
        force = "--force" in rest
        rest = [a for a in rest if a != "--force"]
        if len(rest) > 1:
            print("usage: agy-gemini browser open [--force] [URL]", file=sys.stderr)
            return 2
        url = rest[0] if rest else "https://gemini.google.com"
        if chrome.running_headless():
            if not force and runner.active_runs():
                print(
                    "The bridge browser is in use. Wait for active turns before opening the sign-in window "
                    "(or pass --force to reopen visibly now).",
                    file=sys.stderr,
                )
                return 1
            if rc := _stop_bridge_browser():
                return rc
        if rc := _start_bridge_browser(visible=True):
            return rc
        try:
            r = chrome.open_tab(url, session="agyg-open")
        except (OSError, subprocess.SubprocessError) as e:
            print(f"agy-gemini browser open: failed to open tab: {e}", file=sys.stderr)
            return 1
        if r.returncode != 0:
            detail = (r.stderr or r.stdout or "").strip()
            print(f"agy-gemini browser open: failed to open tab ({detail or f'exit {r.returncode}'})", file=sys.stderr)
            return 1
        print(f"Opened {url} in the bridge browser.")
        return 0

    if sub == "stop":
        if rest:
            print("usage: agy-gemini browser stop", file=sys.stderr)
            return 2
        return _stop_bridge_browser()

    if sub == "restart":
        if rest:
            print("usage: agy-gemini browser restart", file=sys.stderr)
            return 2
        if runner.active_runs():
            print("The bridge browser is in use. Wait for active turns before restarting it.", file=sys.stderr)
            return 1
        if chrome.cdp_up() and (rc := _stop_bridge_browser()):
            return rc
        rc = _start_bridge_browser()
        if rc == 0:
            print(f"Bridge browser restarted (port {config.cdp_port()}, profile {chrome.profile_dir()}).")
        return rc

    print(f"unknown browser command {sub!r}; choose show|status, list, use, reset, open, restart or stop", file=sys.stderr)
    return 2
