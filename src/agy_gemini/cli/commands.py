"""Everyday CLI commands for ``agy-gemini``: status, browser, account, model, connector, tunnel, config, server, logs, chats, version."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from agy_gemini import VERSION, clients
from agy_gemini.browser import chrome
from agy_gemini.core import config, winplat
from agy_gemini.runtime import chats, runner

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
AUTOLOAD_TASK_NAME = "AGY-Gemini MCP Server"


def _parse_args(prog: str, argv: list[str], configure) -> argparse.Namespace | int:
    p = argparse.ArgumentParser(prog=prog, add_help=False)
    configure(p)
    try:
        return p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2


# ---------------------------------------------------------------- helpers
def self_command() -> str:
    """Absolute command an ACP client should run (installed agy-gemini.exe when available)."""
    py = Path(sys.executable)
    for exe in (py.with_name("agy-gemini.exe"), py.parent / "Scripts" / "agy-gemini.exe"):
        if exe.is_file():
            return str(exe.resolve())
    which = shutil.which("agy-gemini")
    if which:
        return str(Path(which).resolve())
    try:
        argv0 = Path(sys.argv[0])
        if argv0.is_file():
            return str(argv0.resolve())
    except OSError:
        pass
    return str(py.resolve())


def _follow_file(path: Path) -> int:
    try:
        seek_end = True
        while True:
            with open(path, "rb") as f:
                if seek_end:
                    f.seek(0, os.SEEK_END)
                    seek_end = False
                pos = f.tell()
                while True:
                    chunk = f.read()
                    if chunk:
                        pos += len(chunk)
                        sys.stdout.write(chunk.decode("utf-8", errors="replace"))
                        sys.stdout.flush()
                    else:
                        try:
                            if os.stat(path).st_size < pos:
                                break
                        except OSError:
                            pass
                    time.sleep(0.3)
    except KeyboardInterrupt:
        print()
        return 130
    except OSError as e:
        print(f"agy-gemini logs: {e}", file=sys.stderr)
        return 1


# ---------------------------------------------------------------- server process control
def passphrase_file() -> Path:
    return Path(config.server_settings()["STATE_DIR"]).expanduser() / "passphrase"


def server_health(port: int | None = None, timeout: float = 2.0) -> dict | None:
    """Running AGY-Gemini server's /health payload, or None if absent or another app owns the port."""
    p = int(port or config.server_settings()["PORT"])
    code, body = config.http_get(f"http://127.0.0.1:{p}/health", timeout=timeout)
    if code != 200:
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    return data if isinstance(data, dict) and data.get("ok") and data.get("app") == "agy-gemini" else None


def server_env_for_child() -> dict[str, str]:
    settings = config.server_settings()
    env = {**os.environ, **{k: str(v) for k, v in settings["env"].items()}}
    env.update({
        "PORT": str(settings["PORT"]),
        "PUBLIC_URL": settings["PUBLIC_URL"],
        "ACCESS": settings["ACCESS"],
        "WORKSPACE": settings["WORKSPACE"],
        "ALLOW_NETWORK": settings["ALLOW_NETWORK"],
        "STATE_DIR": settings["STATE_DIR"],
        "PYTHONUTF8": "1",
        "PYTHONUNBUFFERED": "1",
    })
    return env


def server_info() -> dict[str, Any]:
    settings = config.server_settings()
    pid = config.read_pid(config.SERVER_PID)
    alive = winplat.pid_alive(pid)
    return {
        "pid": pid if alive else None,
        "pid_alive": alive,
        "health": server_health(settings["PORT"]),
        "port": settings["PORT"],
        "public_url": settings["PUBLIC_URL"],
        "access": settings["ACCESS"],
        "workspace": settings["WORKSPACE"],
        "allow_network": settings["ALLOW_NETWORK"] == "1",
        "state_dir": settings["STATE_DIR"],
        "log": str(config.SERVER_LOG),
    }


def ensure_server_running(wait: float = 15.0) -> bool:
    if server_health(timeout=1.5):
        return True
    if winplat.IS_WINDOWS:
        try:
            if winplat.run_hidden(["schtasks", "/run", "/tn", AUTOLOAD_TASK_NAME], timeout=10).returncode == 0:
                deadline = time.monotonic() + wait
                while time.monotonic() < deadline:
                    if server_health(timeout=1.0):
                        return True
                    time.sleep(0.25)
                return False
        except (OSError, subprocess.SubprocessError):
            pass
    return start_server(wait=wait, quiet=True) == 0


def start_server(wait: float = 45.0, *, quiet: bool = False) -> int:
    info = server_info()
    if info["health"]:
        if not quiet:
            print(f"Server already running (pid {info['pid']}, http://127.0.0.1:{info['port']}).")
        return 0
    if info["pid_alive"]:
        print(f"Server process {info['pid']} is running but not answering on 127.0.0.1:{info['port']} yet. "
              f"Try `agy-gemini server restart`, or check the log: {config.SERVER_LOG}", file=sys.stderr)
        return 1

    log_fd = config.open_log_file(config.SERVER_LOG, 5 * 1024 * 1024)
    try:
        proc = winplat.popen_detached(
            [winplat.pythonw_executable(sys.executable), "-m", "agy_gemini.mcp.server"],
            stdout=log_fd, stderr=log_fd, stdin=subprocess.DEVNULL,
            cwd=str(config.HOME), env=server_env_for_child(),
        )
    finally:
        os.close(log_fd)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        health = server_health(timeout=1.0)
        if health:
            if not quiet:
                print(f"AGY-Gemini server started (pid {proc.pid}, http://127.0.0.1:{info['port']}, "
                      f"mode={health.get('mode')}, workspace={health.get('workspace')}).")
            return 0
        time.sleep(0.25)

    print(f"agy-gemini server: failed to start (see {config.SERVER_LOG})", file=sys.stderr)
    for line in config.tail_lines(config.SERVER_LOG, 25):
        print(f"  {line}", file=sys.stderr)
    return 1


def stop_server(*, quiet: bool = False) -> int:
    info = server_info()
    pid = config.read_pid(config.SERVER_PID)
    if not pid or not winplat.pid_alive(pid):
        config.SERVER_PID.unlink(missing_ok=True)
        if not quiet:
            print("AGY-Gemini server is not running.")
        return 0
    winplat.kill_tree(pid)
    winplat.wait_pid_gone(pid, 8)
    config.SERVER_PID.unlink(missing_ok=True)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and server_health(info["port"], timeout=0.5):
        time.sleep(0.2)
    if not quiet:
        print(f"Stopped AGY-Gemini server (pid {pid}).")
    return 0


def run_server_foreground() -> int:
    os.environ.update(server_env_for_child())
    from agy_gemini.mcp import server

    try:
        server.main()
        return 0
    except KeyboardInterrupt:
        return 130


# ---------------------------------------------------------------- status
def collect_status() -> dict[str, Any]:
    from agy_gemini.runtime import bridge

    info = server_info()
    cdp_run, cdp_label = chrome.cdp_version()
    model, model_src = config.effective_setting("AGY_GEMINI_MODEL", config.current_default_model())
    connector, _ = config.effective_setting("AGY_GEMINI_CONNECTOR", config.DEFAULT_CONNECTOR)
    account, account_src = config.effective_setting("AGY_GEMINI_ACCOUNT", "")
    detected = None
    if cdp_run:
        try:
            detected = bridge.detect_signed_in_account()
        except Exception:
            pass
    return {
        "version": VERSION,
        "home": str(config.HOME),
        "server": {
            "running": bool(info["health"]), "healthy": bool(info["health"]),
            "pid": info["pid"], "port": info["port"], "public_url": info["public_url"],
            "access": info["access"], "workspace": info["workspace"],
            "allow_network": info["allow_network"], "log": info["log"], "health": info["health"],
        },
        "browser": {
            "running": cdp_run, "cdp_label": cdp_label or None, "cdp_port": config.cdp_port(),
            "binary": chrome.browser_binary(),
            "configured": config.effective_setting("AGY_GEMINI_BROWSER", "")[0] or None,
            "profile": str(chrome.profile_dir()),
        },
        "account": account or None,
        "account_source": account_src if account else "default",
        "signed_in": detected,
        "model": model,
        "model_source": model_src,
        "connector": connector,
    }


def cmd_status(argv: list[str]) -> int:
    args = _parse_args("agy-gemini status", argv, lambda p: p.add_argument("--json", dest="as_json", action="store_true"))
    if isinstance(args, int):
        return args
    data = collect_status()
    if args.as_json:
        print(json.dumps(data, indent=2))
        return 0
    srv, br = data["server"], data["browser"]
    if srv["healthy"]:
        h = srv["health"]
        srv_str = (f"running (pid {srv['pid']}) on 127.0.0.1:{srv['port']}, mode {h.get('mode', srv['access'])}, "
                   f"workspace {h.get('workspace', srv['workspace'])}" + (", network on" if h.get("network") else ""))
    elif srv["pid"]:
        srv_str = f"process {srv['pid']} running but /health is not answering on 127.0.0.1:{srv['port']}"
    else:
        srv_str = f"not running (would listen on 127.0.0.1:{srv['port']}, {srv['access']} mode)"
    br_str = (
        f"{br['cdp_label'] or 'Chromium'} on CDP port {br['cdp_port']} - running" if br["running"]
        else f"{br['binary']} - not running (port {br['cdp_port']})" if br["binary"]
        else f"{br['configured']} (configured, NOT FOUND)" if br["configured"]
        else "not found (install Chrome/Edge or run: agy-gemini browser use PATH)"
    )
    acct_str = (data["account"] or "(browser default)") + (f"; browser shows {data['signed_in']}" if data["signed_in"] else "")
    print(f"AGY-Gemini {data['version']}\n"
          f"  Home:       {data['home']}\n  Server:     {srv_str}\n  Public URL: {srv['public_url']}\n"
          f"  Browser:    {br_str}\n  Profile:    {br['profile']}\n  Account:    {acct_str}\n"
          f"  Model:      {data['model']} ({data['model_source']})\n  Connector:  {data['connector']}")
    return 0


# ---------------------------------------------------------------- browser
def _stop_bridge_browser() -> int:
    pid = config.read_pid(config.BROWSER_PID)
    if pid and winplat.pid_alive(pid):
        print(chrome.stop_browser())
        return 0
    if chrome.cdp_up():
        print(f"Refusing to stop the browser on CDP port {config.cdp_port()}: AGY-Gemini did not start it "
              f"(no live pid record in {config.BROWSER_PID}). Close it yourself.", file=sys.stderr)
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
                print("The bridge browser is in use. Wait for active turns before opening the sign-in window "
                      "(or pass --force to reopen visibly now).", file=sys.stderr)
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


# ---------------------------------------------------------------- account / model / connector
def cmd_account(argv: list[str]) -> int:
    from agy_gemini.runtime import bridge

    sub = argv[0] if argv else "show"
    rest = argv[1:] if argv else []
    if sub == "show":
        if rest:
            print("usage: agy-gemini account show", file=sys.stderr)
            return 2
        configured, src = config.effective_setting("AGY_GEMINI_ACCOUNT", "")
        print(f"Configured: {configured} ({src})" if configured else "Configured: (browser default)")
        if chrome.cdp_up():
            try:
                detected = bridge.detect_signed_in_account()
            except Exception:
                detected = None
            print(f"Signed in:  {detected or '(not detected: the active tab is not a signed-in Gemini page)'}")
        else:
            print("Signed in:  (browser not running)")
        return 0
    if sub == "use":
        if len(rest) != 1:
            print("usage: agy-gemini account use EMAIL", file=sys.stderr)
            return 2
        email = rest[0].strip()
        if not _EMAIL_RE.fullmatch(email):
            print(f"agy-gemini account use: invalid email {email!r}", file=sys.stderr)
            return 2
        verified, shown = False, email
        if chrome.cdp_up():
            try:
                shown = bridge.probe_account(account=email).get("account") or email
                verified = True
            except Exception as e:
                print(f"agy-gemini account use: verification failed: {e}", file=sys.stderr)
                return 1
        config.set_config_value("AGY_GEMINI_ACCOUNT", email)
        suffix = f"verified in the browser as {shown}" if verified else "browser not running; not verified live"
        print(f"Set AGY_GEMINI_ACCOUNT={email} ({suffix}).")
        return 0
    if sub == "reset":
        if rest:
            print("usage: agy-gemini account reset", file=sys.stderr)
            return 2
        config.unset_config_value("AGY_GEMINI_ACCOUNT")
        print("Cleared AGY_GEMINI_ACCOUNT (using the browser default account).")
        return 0
    print(f"unknown account command {sub!r}; choose show, use or reset", file=sys.stderr)
    return 2


def cmd_model(argv: list[str]) -> int:
    from agy_gemini.runtime import bridge

    if argv == ["refresh"]:
        try:
            res = bridge.probe_account()
        except Exception as e:
            print(f"agy-gemini model refresh: {e}", file=sys.stderr)
            return 1
        acct = str(res.get("account") or "")
        if acct:
            modes_map = res.get("modes") or {}
            bridge.remember_plan(acct, bool(modes_map.get("neon") or modes_map.get("deep")))
        models = config.available_models_for_account(acct or None)
        print(f"Refreshed Gemini models for {acct or 'default account'}:")
        for m in models:
            entry = config.cached_mode_entry(m["modelId"], acct or None) or {}
            quota = config.mode_quota_message(entry)
            print(f"  - {m['modelId']:<10} {m['name']}" + (f"  [{quota}]" if quota else ""))
        locked = res.get("locked_models") or []
        if locked:
            print("Locked (hidden in ACP clients): " + ", ".join(str(m["display_name"]) for m in locked))
        return 0

    models = config.available_models_for_account()
    allowed = tuple(dict.fromkeys([m["modelId"] for m in models] + list(config.VALID_MODELS)))
    if not argv:
        current, src = config.effective_setting("AGY_GEMINI_MODEL", config.current_default_model())
        print(f"Current model: {current} ({src})\nAvailable models:")
        for m in models:
            mid = m["modelId"]
            entry = config.cached_mode_entry(mid) or {}
            quota = config.mode_quota_message(entry)
            print(f"  {'*' if mid == current else ' '} {mid:<10} {m['name']}" + (f"  [{quota}]" if quota else ""))
        locked = [m for m in config.cached_modes_catalog() if m.get("locked") and not config.mode_quota_message(m)]
        if locked:
            print("Locked (hidden): " + ", ".join(str(m["display_name"]) for m in locked))
        return 0
    if len(argv) != 1:
        print(f"usage: agy-gemini model [refresh | {'|'.join(allowed)}]", file=sys.stderr)
        return 2
    choice = config.normalize_model_id(argv[0])
    if choice not in allowed:
        print(f"agy-gemini model: unknown model {argv[0]!r}; choose one of: {', '.join(allowed)}", file=sys.stderr)
        return 2
    config.set_config_value("AGY_GEMINI_MODEL", choice)
    cached = config.cached_mode_entry(choice)
    label = str(cached.get("display_name") or choice) if cached else config.MODEL_DESCRIPTIONS.get(choice, "")
    print(f"Set AGY_GEMINI_MODEL={choice}" + (f" ({label})" if label else ""))
    return 0


def cmd_connector(argv: list[str]) -> int:
    sub = argv[0] if argv else "show"
    rest = argv[1:] if argv else []
    if sub == "show":
        if rest:
            print("usage: agy-gemini connector [show | name NEW]", file=sys.stderr)
            return 2
        name, _ = config.effective_setting("AGY_GEMINI_CONNECTOR", config.DEFAULT_CONNECTOR)
        mcp_url = f"{config.server_settings()['PUBLIC_URL']}/mcp"
        acct, _ = config.effective_setting("AGY_GEMINI_ACCOUNT", "")
        print(f"Connector name: {name}\nMCP Server URL: {mcp_url}\n"
              f"Passphrase:     (run `agy-gemini server passphrase` to view; stored in {passphrase_file()})\n\n"
              f"Create the connector in Gemini:\n"
              f"  1. Open https://gemini.google.com signed in as {acct or '(your Google account)'}.\n"
              f"  2. Settings / Customize -> Connectors -> Custom apps -> Add a custom app.\n"
              f"  3. Name it: {name}\n     MCP server URL: {mcp_url}\n"
              f"  4. When Gemini first calls it, approve the OAuth login with the passphrase above.\n"
              f"  5. Make sure the app's URL is reachable from Google (PUBLIC_URL in {config.SERVER_ENV}).")
        return 0
    if sub == "name":
        if not rest:
            print("usage: agy-gemini connector name NEW", file=sys.stderr)
            return 2
        new_name = " ".join(rest).strip()
        if not new_name or "\n" in new_name or "\r" in new_name:
            print("agy-gemini connector name: invalid connector name", file=sys.stderr)
            return 2
        config.set_config_value("AGY_GEMINI_CONNECTOR", new_name)
        print(f"Set AGY_GEMINI_CONNECTOR={new_name}\n"
              "Rename the custom app to the same name in Gemini so the @ menu matches.")
        return 0
    print(f"unknown connector command {sub!r}; choose show or name", file=sys.stderr)
    return 2


# ---------------------------------------------------------------- tunnel
def tailscale_exe() -> str | None:
    if found := shutil.which("tailscale"):
        return found
    for p in (r"C:\Program Files\Tailscale\tailscale.exe", r"C:\Program Files (x86)\Tailscale\tailscale.exe"):
        if os.path.isfile(p):
            return p
    return None


def tailscale_status() -> dict[str, Any]:
    out: dict[str, Any] = {"exe": tailscale_exe(), "backend": "not installed", "dns_name": "",
                           "funnel_on": False, "funnel_ports": [], "funnel_rules": [], "serve_error": None}
    ts = out["exe"]
    if not ts:
        return out
    try:
        r = winplat.run_hidden([ts, "status", "--json"], timeout=10)
        if r.returncode == 0:
            data = json.loads(r.stdout or "{}")
            out["backend"] = str(data.get("BackendState") or "unknown")
            out["dns_name"] = str((data.get("Self") or {}).get("DNSName") or "").rstrip(".")
        else:
            out["backend"] = f"error: {(r.stderr or r.stdout or '').strip()[:160]}"
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        out["backend"] = f"error: {e}"
    try:
        r = winplat.run_hidden([ts, "serve", "status"], timeout=10)
        text = (r.stdout or "") + (r.stderr or "")
        if r.returncode == 0:
            out["funnel_ports"] = sorted({int(m.group(1)) for m in re.finditer(r"proxy\s+https?://(?:127\.0\.0\.1|localhost):(\d+)", text)})
            out["funnel_on"] = "Funnel on" in text
            out["funnel_rules"] = [s for line in text.splitlines() if (s := line.strip())]
        else:
            out["serve_error"] = text.strip()[:200] or f"exit {r.returncode}"
    except (OSError, subprocess.SubprocessError) as e:
        out["serve_error"] = str(e)
    return out


def funnel_targets_port(ts: dict[str, Any], port: int) -> bool:
    return bool(ts.get("funnel_on")) and int(port) in (ts.get("funnel_ports") or [])


def cmd_tunnel(argv: list[str]) -> int:
    sub = argv[0] if argv else "status"
    rest = argv[1:] if argv else []
    settings = config.server_settings()
    port = settings["PORT"]

    if sub == "status":
        if rest:
            print("usage: agy-gemini tunnel status", file=sys.stderr)
            return 2
        ts = tailscale_status()
        print(f"Tunnel type:  {'tailscale' if ts['exe'] else 'none detected'}\n"
              f"Public URL:   {settings['PUBLIC_URL']}\nLocal server: http://127.0.0.1:{port}")
        if not ts["exe"]:
            print("Tailscale:    not installed (install Tailscale or expose PUBLIC_URL another way)")
            return 0
        print(f"Tailscale:    {ts['backend']}" + (f" ({ts['dns_name']})" if ts["dns_name"] else ""))
        if ts.get("serve_error"):
            print(f"Funnel check: unavailable ({ts['serve_error']})")
        elif funnel_targets_port(ts, port):
            print(f"Funnel:       present (a Funnel mapping proxies to 127.0.0.1:{port})")
        else:
            extra = f" (serve targets: {', '.join(str(p) for p in ts['funnel_ports'])})" if ts["funnel_ports"] else ""
            print(f"Funnel:       no mapping to 127.0.0.1:{port}{extra}")
        return 0
    if sub == "url":
        if rest:
            print("usage: agy-gemini tunnel url", file=sys.stderr)
            return 2
        print(settings["PUBLIC_URL"])
        return 0
    if sub == "up":
        if rest:
            print("usage: agy-gemini tunnel up", file=sys.stderr)
            return 2
        ts = tailscale_status()
        if not ts["exe"]:
            print("agy-gemini tunnel up: tailscale is not installed", file=sys.stderr)
            return 1
        if ts["backend"] == "Running":
            print(f"Tailscale is Running ({ts['dns_name'] or 'connected'}).")
            return 0
        try:
            r = subprocess.run([ts["exe"], "up", "--timeout=30s"], capture_output=True, encoding="utf-8",
                               errors="replace", stdin=subprocess.DEVNULL, timeout=45,
                               creationflags=winplat.no_window_flags())
        except (OSError, subprocess.SubprocessError) as e:
            print(f"agy-gemini tunnel up: tailscale up failed: {e}", file=sys.stderr)
            return 1
        if r.returncode != 0:
            print("agy-gemini tunnel up: tailscale up did not connect. Run `tailscale up` in your own terminal"
                  " and sign in if it asks.", file=sys.stderr)
            for line in ((r.stdout or "") + "\n" + (r.stderr or "")).strip().splitlines()[-5:]:
                print(f"  {line}", file=sys.stderr)
            return 1
        ts = tailscale_status()
        if ts["backend"] == "Running":
            print(f"Tailscale is Running ({ts['dns_name'] or 'connected'}).")
            return 0
        print(f"Tailscale state: {ts['backend']}", file=sys.stderr)
        return 1
    if sub == "funnel":
        a = _parse_args("agy-gemini tunnel funnel", rest, lambda p: (
            p.add_argument("--port", type=int, default=port),
            p.add_argument("--https-port", type=int, default=8443),
            p.add_argument("--yes", action="store_true"),
        ))
        if isinstance(a, int):
            return a
        ts = tailscale_status()
        if not ts["exe"]:
            print("agy-gemini tunnel funnel: tailscale is not installed", file=sys.stderr)
            return 1
        cmd = [ts["exe"], "funnel", "--bg", f"--https={a.https_port}", str(a.port)]
        print(f"This will run: {' '.join(cmd)}\nIt changes Tailscale's Funnel mapping for this machine. "
              "Stop any old server using the same public port first.")
        if not a.yes:
            print("Re-run with --yes to apply.")
            return 0
        try:
            r = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=60,
                               creationflags=winplat.no_window_flags())
        except (OSError, subprocess.SubprocessError) as e:
            print(f"agy-gemini tunnel funnel: {e}", file=sys.stderr)
            return 1
        if r.returncode != 0:
            print(f"agy-gemini tunnel funnel: {(r.stderr or r.stdout or '').strip()[:400]}", file=sys.stderr)
            return 1
        print((r.stdout or "").strip() or "Funnel mapping applied.")
        return 0
    print(f"unknown tunnel command {sub!r}; choose status, up, url or funnel", file=sys.stderr)
    return 2


# ---------------------------------------------------------------- config
def print_config(client: str) -> int:
    try:
        print(clients.render_snippet(self_command(), client))
        return 0
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2


def cmd_config(argv: list[str]) -> int:
    subcommands = ("set", "get", "unset", "list", "path", "edit")
    if not argv or argv[0] not in subcommands:
        return print_config(argv[0] if argv else "all")
    sub, rest = argv[0], argv[1:]
    if sub == "set":
        if len(rest) != 2:
            print("usage: agy-gemini config set KEY VALUE", file=sys.stderr)
            return 2
        key, value = rest
        if not config.valid_config_key(key):
            print(f"agy-gemini config: invalid key {key!r} (must match AGY_GEMINI_*)", file=sys.stderr)
            return 2
        if "\n" in value or "\r" in value:
            print("agy-gemini config: value cannot contain newlines", file=sys.stderr)
            return 2
        config.set_config_value(key, value)
        print(f"{key}={value}")
        return 0
    if sub in ("get", "unset"):
        if len(rest) != 1:
            print(f"usage: agy-gemini config {sub} KEY", file=sys.stderr)
            return 2
        key = rest[0]
        if not config.valid_config_key(key):
            print(f"agy-gemini config: invalid key {key!r} (must match AGY_GEMINI_*)", file=sys.stderr)
            return 2
        if sub == "get":
            entries = config.read_env_file(config.CONFIG)
            if key not in entries:
                return 1
            print(entries[key])
            return 0
        removed = config.unset_config_value(key)
        print(f"Unset {key}" if removed else f"{key} was not set in {config.CONFIG}")
        return 0
    if sub == "path":
        if rest:
            print("usage: agy-gemini config path", file=sys.stderr)
            return 2
        print(str(config.CONFIG))
        return 0
    if sub == "edit":
        if rest:
            print("usage: agy-gemini config edit", file=sys.stderr)
            return 2
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or shutil.which("notepad.exe") or "notepad.exe"
        config.private_dir(config.CONFIG.parent)
        if not config.CONFIG.exists():
            config.write_private(config.CONFIG, "")
        try:
            return subprocess.run([*winplat.split_args(editor), str(config.CONFIG)]).returncode
        except KeyboardInterrupt:
            return 130
        except OSError as e:
            print(f"agy-gemini config edit: could not run {editor}: {e}", file=sys.stderr)
            return 1
    if rest:
        print("usage: agy-gemini config list", file=sys.stderr)
        return 2
    entries = config.read_env_file(config.CONFIG)
    seen: set[str] = set()
    for key, default in config.documented_keys():
        seen.add(key)
        val, src = config.effective_setting(key, default)
        print(f"{key}={val}  ({'config.env' if src == 'config' else src})")
    for key in sorted(k for k in entries if config.valid_config_key(k) and k not in seen):
        val, src = config.effective_setting(key, "")
        print(f"{key}={val}  ({'config.env' if src == 'config' else src})")
    return 0


# ---------------------------------------------------------------- server / logs / chats / version
def cmd_server(argv: list[str]) -> int:
    if not argv:
        print("usage: agy-gemini server status|start|stop|restart|run|logs|tools|passphrase [NEW]", file=sys.stderr)
        return 2
    sub, rest = argv[0], argv[1:]
    if sub == "status":
        info = server_info()
        if h := info["health"]:
            print(f"AGY-Gemini server: running (pid {info['pid']})\n"
                  f"  URL:       http://127.0.0.1:{info['port']} (public: {info['public_url']})\n"
                  f"  Mode:      {h.get('mode', info['access'])}  network={'on' if h.get('network') else 'off'}\n"
                  f"  Workspace: {h.get('workspace', info['workspace'])}\n"
                  f"  State:     {info['state_dir']}\n  Log:       {info['log']}")
            return 0
        msg = (f"process {info['pid']} is running but /health is not answering on port {info['port']}"
               if info["pid_alive"] else f"not running (port {info['port']})")
        print(f"AGY-Gemini server: {msg} (log: {info['log']})")
        return 1
    if sub in ("start", "stop", "restart", "run"):
        if rest:
            print(f"usage: agy-gemini server {sub}", file=sys.stderr)
            return 2
        if sub == "start":
            return start_server()
        if sub == "stop":
            return stop_server()
        if sub == "restart":
            stop_server(quiet=True)
            return start_server()
        return run_server_foreground()
    if sub == "logs":
        return cmd_logs(["server", *rest])
    if sub == "tools":
        as_json = "--json" in rest
        if [a for a in rest if a != "--json"]:
            print("usage: agy-gemini server tools [--json]", file=sys.stderr)
            return 2
        from agy_gemini.mcp import client_proxy, server

        native_tools = [t.name for t in server.mcp._tool_manager.list_tools()]
        proxied_objs = server.mcp._build_proxied_tools(set(native_tools))
        proxied_tools = [{"name": t.name, "server": server.mcp._proxied_routes.get(t.name, ("", ""))[0]} for t in proxied_objs]
        direct_servers = {item["server"] for item in proxied_tools if item["server"]}
        servers_info, all_client_tools = client_proxy.discover_client_inventory()
        deferred_servers = [s for s in servers_info if s.get("name") not in direct_servers]
        deferred_count = sum(int(s.get("tool_count") or 0) for s in deferred_servers)
        live_br = client_proxy.resolve_bridge("")
        source = "live" if (live_br and live_br.get("mcp_servers")) else ("cache" if (proxied_tools or all_client_tools) else "none")
        if as_json:
            print(json.dumps({
                "native": native_tools,
                "client_proxied": proxied_tools,
                "deferred_servers": deferred_servers,
                "deferred_tool_count": deferred_count,
                "client_source": source,
                "total": len(native_tools) + len(proxied_tools),
            }, indent=2))
            return 0
        print(f"Native MCP tools ({len(native_tools)}):\n  {', '.join(native_tools)}\n\n"
              f"Flattened native-client tools ({len(proxied_tools)}, source: {source}):")
        for item in proxied_tools:
            print(f"  - [{item['server']}] {item['name']}")
        if not proxied_tools:
            print("  (none — connect an ACP client with a native MCP server, or set PROXY_DIRECT_SERVERS)")
        print(f"\nDeferred client MCP servers via mcp_search/mcp_call ({len(deferred_servers)} servers, {deferred_count} tools):")
        for srv in deferred_servers:
            err = f" — error: {srv['error']}" if srv.get("error") else ""
            print(f"  - {srv['name']} ({srv.get('transport', '?')}): {srv.get('tool_count', 0)} tools [{srv.get('status', 'ok')}]{err}")
        if not deferred_servers:
            print("  (none)")
        return 0
    if sub == "passphrase":
        pfile = passphrase_file()
        if rest:
            if len(rest) != 1:
                print("usage: agy-gemini server passphrase [NEW]", file=sys.stderr)
                return 2
            new_pass = rest[0].strip()
            if not new_pass:
                print("agy-gemini server passphrase: the new passphrase cannot be empty", file=sys.stderr)
                return 2
            config.write_private(pfile, new_pass + "\n")
            print(f"Passphrase updated in {pfile}.")
            if server_info()["health"]:
                print("Restarting the running server so the new passphrase takes effect...")
                stop_server(quiet=True)
                return start_server()
            return 0
        try:
            print(pfile.read_text(encoding="utf-8").strip())
            return 0
        except OSError as e:
            print(f"agy-gemini server: can't read {pfile}: {e}", file=sys.stderr)
            return 1
    print(f"unknown server command {sub!r}; choose status, start, stop, restart, run, logs, tools or passphrase",
          file=sys.stderr)
    return 2


def cmd_logs(argv: list[str]) -> int:
    args = _parse_args("agy-gemini logs", argv, lambda p: (
        p.add_argument("target", nargs="?", default="server", choices=("server", "browser", "agent", "activity")),
        p.add_argument("-n", "--lines", type=int, default=60),
        p.add_argument("-f", "--follow", action="store_true"),
    ))
    if isinstance(args, int):
        return args
    if args.lines < 0:
        print("agy-gemini logs: -n must be non-negative", file=sys.stderr)
        return 2
    path = {"server": config.SERVER_LOG, "browser": config.BROWSER_LOG,
            "agent": config.AGENT_LOG, "activity": config.activity_path()}[args.target]
    if not path.exists():
        print(f"No {args.target} log found at {path}", file=sys.stderr)
        return 1
    for line in config.tail_lines(path, args.lines):
        print(line)
    if args.follow:
        sys.stdout.flush()
        return _follow_file(path)
    return 0


def _drain_chats_foreground(*, max_items: int = 100, force: bool = False) -> int:
    summary = chats.drain_delete_queue(
        max_items=max_items, force=force,
        on_item=lambda cid, ok, status: print(f"  {cid}: {'ok' if ok else 'failed'} ({status})", flush=True),
    )
    print(f"Deleted {summary['deleted']}, already gone {summary['already_gone']}, "
          f"failed {summary['failed']}, dropped {summary['dropped']}, remaining {summary['remaining']}.")
    if summary.get("yielded"):
        print("Paused (active turn, open-tab limit, or Google verification active); remaining items stay queued.")
    return 0


def cmd_chats(argv: list[str]) -> int:
    sub = argv[0] if argv and not argv[0].startswith("-") else "status"
    rest = argv[1:] if argv and not argv[0].startswith("-") else argv
    if sub in ("status", "list"):
        q = chats.read_queue()
        failed = chats.read_failed()
        ttl = config.chat_ttl_hours()
        print(f"Auto-delete:   {'on' if config.auto_delete_chats_enabled() else 'off'} (AGY_GEMINI_AUTO_DELETE_CHATS)\n"
              f"Idle chat TTL: {f'{ttl:g}h' if ttl > 0 else 'disabled'} (AGY_GEMINI_CHAT_TTL_HOURS)\n"
              f"Tracked chats: {len(chats.tracked_session_chats())} across local sessions\n"
              f"Delete queue:  {len(q)} pending ({config.DELETE_QUEUE_FILE})\n"
              f"Failed chats:  {len(failed)} dead-lettered ({config.DELETE_FAILED_FILE})")
        if q:
            print()
            for cid, item in sorted(q.items(), key=lambda kv: float((kv[1] or {}).get("queued_at") or 0))[:20]:
                attempts = int(item.get("attempts") or 0)
                print(f"  {cid}  [{item.get('reason') or '-'}]"
                      f"{f' (retries={attempts})' if attempts else ''}  {item.get('url', '')}")
            if len(q) > 20:
                print(f"  ... and {len(q) - 20} more")
        if failed:
            print("\nDead-lettered (run 'agy-gemini chats retry' to re-queue):")
            for cid, item in sorted(failed.items(), key=lambda kv: float((kv[1] or {}).get("failed_at") or 0))[:10]:
                err = item.get("last_error") or "-"
                print(f"  {cid}  [{err}]  {item.get('url', '')}")
            if len(failed) > 10:
                print(f"  ... and {len(failed) - 10} more")
        return 0
    if sub == "clean":
        args = _parse_args("agy-gemini chats clean", rest, lambda p: (
            p.add_argument("--all", dest="include_all", action="store_true"),
            p.add_argument("--older-than", type=float, default=None),
            p.add_argument("--dry-run", action="store_true"),
            p.add_argument("--no-drain", action="store_true"),
            p.add_argument("--background", action="store_true"),
            p.add_argument("--max-items", type=int, default=100),
        ))
        if isinstance(args, int):
            return args
        res = chats.enqueue_stale_sessions(ttl_hours=args.older_than, include_all=args.include_all,
                                           dry_run=args.dry_run, reason="manual")
        if args.dry_run:
            print(f"Would enqueue {res['queued']} chat(s) from {res['sessions_scanned']} session(s) "
                  f"(skipped active: {res['skipped_active']}).")
            return 0
        pending = chats.pending_count()
        print(f"Enqueued {res['queued']} chat(s) from {res['sessions_scanned']} session(s) "
              f"(skipped active: {res['skipped_active']}; queue total: {pending}).")
        if args.no_drain or pending == 0:
            return 0
        if args.background:
            started = chats.spawn_drain_background(max_items=args.max_items)
            print("Started background cleanup worker." if started else "Could not start background cleanup worker.")
            return 0 if started else 1
        return _drain_chats_foreground(max_items=args.max_items)
    if sub == "drain":
        args = _parse_args("agy-gemini chats drain", rest, lambda p: (
            p.add_argument("--max-items", type=int, default=100),
            p.add_argument("--background", action="store_true"),
            p.add_argument("--force", action="store_true"),
        ))
        if isinstance(args, int):
            return args
        if args.background:
            started = chats.spawn_drain_background(max_items=args.max_items)
            print("Started background cleanup worker." if started else "Queue is empty or worker could not start.")
            return 0
        return _drain_chats_foreground(max_items=args.max_items, force=args.force)
    if sub == "retry":
        args = _parse_args("agy-gemini chats retry", rest, lambda p: (
            p.add_argument("--no-drain", action="store_true"),
            p.add_argument("--background", action="store_true"),
            p.add_argument("--force", action="store_true"),
            p.add_argument("--max-items", type=int, default=100),
        ))
        if isinstance(args, int):
            return args
        moved = chats.requeue_failed()
        pending = chats.pending_count()
        print(f"Re-queued {moved} failed chat(s) (queue total: {pending}).")
        if args.no_drain or pending == 0:
            return 0
        if args.background:
            started = chats.spawn_drain_background(max_items=args.max_items)
            print("Started background cleanup worker." if started else "Could not start background cleanup worker.")
            return 0 if started else 1
        return _drain_chats_foreground(max_items=args.max_items, force=args.force)
    print("usage: agy-gemini chats [status|clean|drain|retry] [options]", file=sys.stderr)
    return 2


def cmd_usage(argv: list[str]) -> int:
    from agy_gemini.browser import usage

    p = argparse.ArgumentParser(prog="agy-gemini usage", description="Read Gemini session and weekly usage limits.")
    p.add_argument("-r", "--refresh", action="store_true", help="bypass cache and fetch live from Gemini")
    p.add_argument("--json", action="store_true", help="print normalized usage JSON")
    p.add_argument("--t3", action="store_true", help="print T3 Code HTTP quota source JSON (version 1)")
    p.add_argument("--provider-id", default=None, help="override providerInstanceId in --t3 / --url output")
    p.add_argument("--url", action="store_true", help="print the localhost HTTP quota source URL for T3 Code")
    p.add_argument("--no-launch", action="store_true", help="do not auto-launch the bridge browser if stopped")
    try:
        args = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2

    if args.url:
        port = config.server_settings()["PORT"]
        pid = (args.provider_id if args.provider_id is not None else usage.usage_provider_id()).strip()
        url = f"http://127.0.0.1:{port}/usage"
        if pid:
            import urllib.parse
            url += "?" + urllib.parse.urlencode({"providerInstanceId": pid})
        print(url)
        return 0

    try:
        snap = usage.fetch_usage(force_refresh=args.refresh, ensure_running=not args.no_launch)
    except usage.UsageError as exc:
        print(f"agy-gemini usage: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"agy-gemini usage: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if args.t3:
        print(json.dumps(usage.to_t3_quota_payload(snap, provider_instance_id=args.provider_id), indent=2))
    elif args.json:
        print(json.dumps(snap.to_dict(), indent=2))
    else:
        print(usage.format_text(snap))
    return 0


def cmd_skills(argv: list[str]) -> int:
    from agy_gemini.runtime import skills

    sub = "list"
    rest = list(argv)
    if rest and not rest[0].startswith("-"):
        sub, rest = rest[0], rest[1:]
    if sub != "list":
        print(f"unknown skills command {sub!r}; choose list", file=sys.stderr)
        return 2

    p = argparse.ArgumentParser(prog="agy-gemini skills list", description="List discovered Agent Skills (SKILL.md).")
    p.add_argument("-C", dest="cwd", default=".", help="project folder (default: current directory)")
    p.add_argument("--json", action="store_true", help="print discovered skills as JSON")
    p.add_argument("-v", "--verbose", action="store_true", help="also show scanned search roots")
    try:
        args = p.parse_args(rest)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2

    cwd = os.path.abspath(args.cwd) if args.cwd else os.getcwd()
    if not os.path.isdir(cwd):
        print(f"warning: project directory does not exist: {cwd}", file=sys.stderr)
    discovered = skills.discover_skills(cwd)
    is_sandbox = config.server_settings().get("ACCESS") != "full"

    if args.json:
        payload = [
            {
                "name": sk.name,
                "description": sk.description,
                "scope": sk.scope,
                "path": skills.display_path(sk, sandbox=is_sandbox),
                "host_path": str(sk.skill_file),
                "user_invocable": sk.user_invocable,
                "disable_model_invocation": sk.disable_model_invocation,
                **({"argument_hint": sk.argument_hint} if sk.argument_hint else {}),
            }
            for sk in discovered
        ]
        print(json.dumps(payload, indent=2))
        return 0

    if not discovered:
        print("No skills discovered.")
    else:
        width = max(len(sk.name) for sk in discovered) + 2
        for sk in discovered:
            flags = []
            if not sk.user_invocable:
                flags.append("model-only")
            if sk.disable_model_invocation:
                flags.append("manual-only")
            tag = f"[{sk.scope}{', ' + ', '.join(flags) if flags else ''}]"
            print(f"  {sk.name:<{width}}{tag}  {sk.description}")
            print(f"  {'':<{width}}{skills.display_path(sk, sandbox=is_sandbox)}")

    if args.verbose or not discovered:
        print("\nSearch roots (highest precedence first):")
        for scope, root in skills.skill_search_roots(cwd):
            exists = "exists" if root.is_dir() else "missing"
            print(f"  [{scope}] {root} ({exists})")
    return 0


def cmd_version(argv: list[str]) -> int:
    if not argv:
        print(f"AGY-Gemini {VERSION}")
        return 0
    if argv == ["--check"]:
        print(f"AGY-Gemini {VERSION} (this is a local build; no update source is configured)")
        return 0
    print("usage: agy-gemini version [--check]", file=sys.stderr)
    return 2
