"""`agy-gemini doctor [--live]`: check every part of the Windows setup."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from agy_gemini import VERSION
from agy_gemini.browser import chrome
from agy_gemini.cli import commands
from agy_gemini.cli._args import parse_args
from agy_gemini.core import accounts, config


class Result:
    __slots__ = ("name", "ok", "detail")

    def __init__(self, name: str, ok: bool | None, detail: str) -> None:
        self.name, self.ok, self.detail = name, ok, detail

    def line(self) -> str:
        tag = "[ok]  " if self.ok is True else ("[warn]" if self.ok is None else "[FAIL]")
        return f"{tag} {self.name}: {self.detail}"

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


def run_checks(*, live: bool = False) -> list[Result]:
    from agy_gemini.runtime import bridge

    results: list[Result] = []
    add = lambda name, ok, detail: results.append(Result(name, ok, detail))  # noqa: E731

    add("Python", True, f"{sys.version.split()[0]} at {sys.executable}")

    settings = config.server_settings()
    port = int(settings["PORT"])
    public_url = settings["PUBLIC_URL"]
    full = settings["ACCESS"] == "full"
    workspace = settings["WORKSPACE"]
    ws_ok = full or os.path.isdir(workspace)
    detail = (
        f"mode=full (whole machine), port={port}, public-url={public_url}"
        if full
        else f"mode=sandbox, workspace={workspace}{'' if ws_ok else ' (MISSING)'}, port={port}, public-url={public_url}"
    )
    add("Settings", ws_ok, detail)
    add("Home", True, f"{config.HOME} (config: {config.CONFIG}; server: {config.SERVER_ENV})")

    info = commands.server_info()
    health = info["health"]
    if health:
        add("MCP server", True,
            f"running (pid {info['pid']}) on 127.0.0.1:{port}, mode={health.get('mode')}, "
            f"workspace={health.get('workspace')}, network={'on' if health.get('network') else 'off'}")
    elif info["pid_alive"]:
        add("MCP server", False,
            f"process {info['pid']} is running but /health does not answer on 127.0.0.1:{port}; "
            f"try `agy-gemini server restart` (log: {info['log']})")
    else:
        add("MCP server", False,
            f"not running on 127.0.0.1:{port}; start it with `agy-gemini server start` (log: {info['log']})")

    is_local = public_url.rstrip("/") in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")
    if is_local:
        add("Public URL", bool(health), f"{public_url} (local only; no tunnel in use)")
    else:
        code, body = config.http_get(f"{public_url}/health", timeout=6)
        ok_app = False
        if code == 200:
            try:
                data = json.loads(body)
                ok_app = isinstance(data, dict) and bool(data.get("ok")) and data.get("app") == "agy-gemini"
            except ValueError:
                pass
        if ok_app:
            add("Public URL", True, f"{public_url}/health answered 200 (agy-gemini)")
        elif code == 200:
            add("Public URL", False,
                f"{public_url}/health answered 200, but not from AGY-Gemini (another service may be on the same port)")
        else:
            add("Public URL", False,
                f"{public_url}/health did not answer 200 ({code or 'no response'}: {body[:120]}); "
                "the tunnel may be down or PUBLIC_URL wrong")

    public_ok = any(r.name == "Public URL" and r.ok is True for r in results)
    ts = commands.tailscale_status()
    if not ts["exe"]:
        add("Tailscale", None if (is_local or public_ok) else False,
            "not installed" + ("" if (is_local or public_ok) else "; needed unless using another HTTPS tunnel"))
    else:
        if ts["backend"] == "Running":
            add("Tailscale", True, f"connected ({ts['dns_name'] or 'no DNS name'})")
        else:
            add("Tailscale", None if (is_local or public_ok) else False, f"backend state: {ts['backend']}")
        if ts.get("serve_error"):
            add("Funnel", None, f"could not read tunnel mapping ({ts['serve_error']}); check with `tailscale serve status`")
        elif commands.funnel_targets_port(ts, port):
            add("Funnel", True, f"a Funnel mapping proxies to 127.0.0.1:{port}")
        else:
            targets = ", ".join(str(p) for p in ts["funnel_ports"]) or "none"
            add("Funnel", None,
                f"no Funnel mapping to 127.0.0.1:{port} (current serve targets: {targets}); see `agy-gemini tunnel status`")

    configured = config.setting("AGY_GEMINI_BROWSER").strip()
    binary = chrome.browser_binary()
    multi = accounts.is_multi_account()
    all_accts = accounts.list_accounts() if multi else []
    enabled_accts = [a for a in all_accts if a.enabled] if multi else []
    if multi:
        names = ", ".join(a.id for a in enabled_accts) or "none"
        add(
            "Accounts",
            bool(enabled_accts),
            f"{len(enabled_accts)}/{len(all_accts)} enabled (strategy={accounts.registry_strategy()}): {names}",
        )

    cdp_states: dict[str, bool] = {}
    if not binary:
        if configured:
            add("Browser", False, f"configured browser {configured!r} not found; run `agy-gemini browser list`")
        else:
            add("Browser", False, "no Chrome/Edge/Brave/Vivaldi found; install one or run `agy-gemini browser use PATH`")
    elif multi:
        for ctx in enabled_accts:
            cdp_run_a, cdp_label_a = chrome.cdp_version(acct=ctx)
            cdp_states[ctx.id] = cdp_run_a
            state = (
                f"running ({cdp_label_a or 'Chromium'}) on CDP port {ctx.cdp_port}"
                if cdp_run_a
                else f"not running (CDP port {ctx.cdp_port})"
            )
            add(
                f"Browser ({ctx.id})",
                True,
                f"{binary} ({'configured' if configured else 'auto-detected'}); {state}; profile {ctx.profile_dir}",
            )
    else:
        cdp_run, cdp_label = chrome.cdp_version()
        cdp_states["primary"] = cdp_run
        profile = chrome.profile_dir()
        state = (
            f"running ({cdp_label or 'Chromium'}) on CDP port {config.cdp_port()}"
            if cdp_run
            else f"not running (CDP port {config.cdp_port()})"
        )
        add("Browser", True, f"{binary} ({'configured' if configured else 'auto-detected'}); {state}; profile {profile}")

    pfile = Path(settings["STATE_DIR"]).expanduser() / "passphrase"
    try:
        has_pass = bool(pfile.read_text(encoding="utf-8").strip())
    except OSError:
        has_pass = False
    add("Passphrase", has_pass,
        f"present in {pfile} (view with `agy-gemini server passphrase`)" if has_pass
        else f"missing at {pfile}; it is created when the server first starts")

    if multi:
        for ctx in enabled_accts:
            if cdp_states.get(ctx.id):
                try:
                    who = bridge.detect_signed_in_account(acct=ctx)
                except Exception:
                    who = None
                add(
                    f"Google sign-in ({ctx.id})",
                    True if who else None,
                    f"browser shows {who}" if who
                    else f"could not see a signed-in Gemini tab; run `agy-gemini browser open --account {ctx.id}` and sign in",
                )
            else:
                add(
                    f"Google sign-in ({ctx.id})",
                    None,
                    f"browser not running; run `agy-gemini browser open --account {ctx.id}` and sign in",
                )
    elif cdp_states.get("primary"):
        try:
            who = bridge.detect_signed_in_account()
        except Exception:
            who = None
        add("Google sign-in", True if who else None,
            f"browser shows {who}" if who else "could not see a signed-in Gemini tab; run `agy-gemini browser open` and sign in")
    else:
        add("Google sign-in", None, "browser not running; run `agy-gemini browser open` and sign in")

    add("ACP command", True, f"`{commands.self_command()} acp` (run `agy-gemini config acp` for setup snippet)")

    if live:
        if multi:
            for ctx in enabled_accts:
                try:
                    res = bridge.probe_account(connector=ctx.effective_connector(), acct=ctx)
                    modes = res.get("modes") or {}
                    add(
                        f"Live Gemini probe ({ctx.id})",
                        True,
                        f"account={res.get('account')}, modes={json.dumps(modes)}, "
                        f"task_mode={res.get('task_mode')}, connector={res.get('connector')}",
                    )
                    if res.get("account"):
                        bridge.remember_plan(str(res["account"]), bool(modes.get("neon") or modes.get("deep")))
                except Exception as e:
                    add(f"Live Gemini probe ({ctx.id})", False, f"{type(e).__name__}: {e}")
        else:
            try:
                res = bridge.probe_account(connector=config.effective_setting(
                    "AGY_GEMINI_CONNECTOR", config.DEFAULT_CONNECTOR)[0])
                modes = res.get("modes") or {}
                add("Live Gemini probe", True,
                    f"account={res.get('account')}, modes={json.dumps(modes)}, "
                    f"task_mode={res.get('task_mode')}, connector={res.get('connector')}")
                if res.get("account"):
                    bridge.remember_plan(str(res["account"]), bool(modes.get("neon") or modes.get("deep")))
            except Exception as e:
                add("Live Gemini probe", False, f"{type(e).__name__}: {e}")

    return results


def doctor(live: bool = False, as_json: bool = False) -> int:
    results = run_checks(live=live)
    failed = sum(1 for r in results if r.ok is False)
    warned = sum(1 for r in results if r.ok is None)
    passed = sum(1 for r in results if r.ok is True)
    if as_json:
        print(json.dumps({"version": VERSION, "results": [r.as_dict() for r in results],
                          "passed": passed, "failed": failed, "warnings": warned}, indent=2))
    else:
        print(f"AGY-Gemini doctor {VERSION}")
        for r in results:
            print(r.line())
        print(f"\n{passed} passed, {failed} failed, {warned} warnings"
              + ("" if not failed else "; fix the [FAIL] items above"))
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(
        "agy-gemini doctor",
        argv,
        lambda p: (
            p.add_argument("--live", action="store_true", help="probe the Gemini web app end to end (no message sent)"),
            p.add_argument("--json", dest="as_json", action="store_true", help="machine-readable output"),
        ),
    )
    if isinstance(args, int):
        return args
    return doctor(live=args.live, as_json=args.as_json)
