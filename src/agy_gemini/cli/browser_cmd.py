"""Bridge browser control commands (``agy-gemini browser``)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

from agy_gemini.browser import chrome
from agy_gemini.core import accounts, config, winplat
from agy_gemini.runtime import runner


def _extract_account_flag(argv: list[str]) -> tuple[str | None, list[str], str | None]:
    """Extract optional ``--account VALUE`` or ``--account=VALUE`` from ``argv``."""
    acct_ref: str | None = None
    out: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--account":
            if i + 1 >= len(argv) or not argv[i + 1].strip() or argv[i + 1].startswith("-"):
                return None, out, "--account requires an account ID or email"
            acct_ref = argv[i + 1].strip()
            i += 2
            continue
        if tok.startswith("--account="):
            val = tok.split("=", 1)[1].strip()
            if not val:
                return None, out, "--account requires an account ID or email"
            acct_ref = val
            i += 1
            continue
        out.append(tok)
        i += 1
    return acct_ref, out, None


def _account_busy(acct: accounts.AccountContext | None) -> int:
    if acct is not None and not acct.is_primary:
        return len(config.active_tab_targets(account_id=acct.id))
    return len(runner.active_runs())


def _stop_bridge_browser(*, acct: accounts.AccountContext | None = None) -> int:
    pid_file = acct.browser_pid if acct is not None else config.BROWSER_PID
    port = acct.cdp_port if acct is not None else config.cdp_port()
    pid = config.read_pid(pid_file)
    if pid and winplat.pid_alive(pid):
        print(chrome.stop_browser(acct=acct) if acct is not None else chrome.stop_browser())
        return 0
    if chrome.cdp_up(acct=acct) if acct is not None else chrome.cdp_up():
        print(
            f"Refusing to stop the browser on CDP port {port}: AGY-Gemini did not start it "
            f"(no live pid record in {pid_file}). Close it yourself.",
            file=sys.stderr,
        )
        return 1
    pid_file.unlink(missing_ok=True)
    label = f"Bridge browser ({acct.id})" if acct is not None else "Bridge browser"
    print(f"{label} is not running.")
    return 0


def _start_bridge_browser(*, visible: bool | None = None, acct: accounts.AccountContext | None = None) -> int:
    try:
        if acct is not None:
            chrome.ensure_browser(visible=visible, acct=acct)
        else:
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
    acct_ref, clean_argv, err = _extract_account_flag(argv)
    if err:
        print(f"agy-gemini browser: {err}", file=sys.stderr)
        return 2
    acct_ctx: accounts.AccountContext | None = None
    if acct_ref is not None:
        acct_ctx = accounts.find_account(acct_ref)
        if acct_ctx is None:
            print(f"agy-gemini browser: unknown account {acct_ref!r}", file=sys.stderr)
            return 2

    sub = clean_argv[0] if clean_argv else "show"
    rest = clean_argv[1:] if clean_argv else []
    if acct_ctx is not None and sub in ("list", "use", "reset"):
        print(f"agy-gemini browser {sub}: --account is not supported for global browser settings", file=sys.stderr)
        return 2
    no_restart = sub in ("use", "reset") and "--no-restart" in rest
    if no_restart:
        rest = [a for a in rest if a != "--no-restart"]
    if sub == "status":
        sub = "show"

    if sub == "show":
        if rest:
            print("usage: agy-gemini browser show [--account ID]", file=sys.stderr)
            return 2
        running, label = chrome.cdp_version(acct=acct_ctx) if acct_ctx is not None else chrome.cdp_version()
        binary = chrome.browser_binary()
        configured = config.effective_setting("AGY_GEMINI_BROWSER", "")[0]
        pid_file = acct_ctx.browser_pid if acct_ctx is not None else config.BROWSER_PID
        pid = config.read_pid(pid_file)
        ours = bool(pid and winplat.pid_alive(pid))
        if acct_ctx is not None:
            acct_label = f"{acct_ctx.id} ({acct_ctx.email})" if acct_ctx.email else acct_ctx.id
            print(f"Account:  {acct_label}")
        if configured and not binary:
            print(f"Browser:  {configured} (configured via AGY_GEMINI_BROWSER - NOT FOUND)")
        elif binary:
            print(f"Browser:  {binary}" + (" (configured)" if configured else " (auto-detected)"))
        else:
            print("Browser:  none found (install Chrome/Edge or run: agy-gemini browser use <name|path>)")
        prof = chrome.profile_dir(acct=acct_ctx) if acct_ctx is not None else chrome.profile_dir()
        port = acct_ctx.cdp_port if acct_ctx is not None else config.cdp_port()
        print(f"Profile:  {prof}\nCDP port: {port}")
        if running:
            who = f"started by AGY-Gemini, pid {pid}" if ours else "not started by AGY-Gemini (attached)"
            is_hl = chrome.running_headless(acct=acct_ctx) if acct_ctx is not None else chrome.running_headless()
            mode = "headless" if is_hl else "visible"
            pages = chrome.cdp_pages(acct=acct_ctx) if acct_ctx is not None else chrome.cdp_pages()
            print(f"Status:   running - {label or 'Chromium'} ({mode}, {who})\nTabs:     {len(pages)}")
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
            print("usage: agy-gemini browser open [--account ID] [--force] [URL]", file=sys.stderr)
            return 2
        url = rest[0] if rest else "https://gemini.google.com"
        is_hl = chrome.running_headless(acct=acct_ctx) if acct_ctx is not None else chrome.running_headless()
        if is_hl:
            if not force and _account_busy(acct_ctx):
                print(
                    "The bridge browser is in use. Wait for active turns before opening the sign-in window "
                    "(or pass --force to reopen visibly now).",
                    file=sys.stderr,
                )
                return 1
            if rc := _stop_bridge_browser(acct=acct_ctx):
                return rc
        if rc := _start_bridge_browser(visible=True, acct=acct_ctx):
            return rc
        try:
            sess_name = f"agyg-open-{acct_ctx.id}" if acct_ctx is not None else "agyg-open"
            r = (
                chrome.open_tab(url, session=sess_name, acct=acct_ctx)
                if acct_ctx is not None
                else chrome.open_tab(url, session=sess_name)
            )
        except (OSError, subprocess.SubprocessError) as e:
            print(f"agy-gemini browser open: failed to open tab: {e}", file=sys.stderr)
            return 1
        if r.returncode != 0:
            detail = (r.stderr or r.stdout or "").strip()
            print(f"agy-gemini browser open: failed to open tab ({detail or f'exit {r.returncode}'})", file=sys.stderr)
            return 1
        target_lbl = f"bridge browser ({acct_ctx.id})" if acct_ctx is not None else "bridge browser"
        print(f"Opened {url} in the {target_lbl}.")
        return 0

    if sub == "stop":
        if rest:
            print("usage: agy-gemini browser stop [--account ID]", file=sys.stderr)
            return 2
        return _stop_bridge_browser(acct=acct_ctx)

    if sub == "restart":
        if rest:
            print("usage: agy-gemini browser restart [--account ID]", file=sys.stderr)
            return 2
        if _account_busy(acct_ctx):
            print("The bridge browser is in use. Wait for active turns before restarting it.", file=sys.stderr)
            return 1
        is_up = chrome.cdp_up(acct=acct_ctx) if acct_ctx is not None else chrome.cdp_up()
        if is_up and (rc := _stop_bridge_browser(acct=acct_ctx)):
            return rc
        rc = _start_bridge_browser(acct=acct_ctx)
        if rc == 0:
            port = acct_ctx.cdp_port if acct_ctx is not None else config.cdp_port()
            prof = chrome.profile_dir(acct=acct_ctx) if acct_ctx is not None else chrome.profile_dir()
            lbl = f"Bridge browser ({acct_ctx.id})" if acct_ctx is not None else "Bridge browser"
            print(f"{lbl} restarted (port {port}, profile {prof}).")
        return rc

    print(f"unknown browser command {sub!r}; choose show|status, list, use, reset, open, restart or stop", file=sys.stderr)
    return 2
