"""Status, logs, usage, skills, and version CLI commands."""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

from agy_gemini import VERSION
from agy_gemini.browser import chrome
from agy_gemini.cli._args import parse_args
from agy_gemini.core import config
from agy_gemini.mcp.lifecycle import server_info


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
            "running": bool(info["health"]),
            "healthy": bool(info["health"]),
            "pid": info["pid"],
            "port": info["port"],
            "public_url": info["public_url"],
            "access": info["access"],
            "workspace": info["workspace"],
            "allow_network": info["allow_network"],
            "log": info["log"],
            "health": info["health"],
        },
        "browser": {
            "running": cdp_run,
            "cdp_label": cdp_label or None,
            "cdp_port": config.cdp_port(),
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
    args = parse_args("agy-gemini status", argv, lambda p: p.add_argument("--json", dest="as_json", action="store_true"))
    if isinstance(args, int):
        return args
    data = collect_status()
    if args.as_json:
        print(json.dumps(data, indent=2))
        return 0
    srv, br = data["server"], data["browser"]
    if srv["healthy"]:
        h = srv["health"]
        srv_str = (
            f"running (pid {srv['pid']}) on 127.0.0.1:{srv['port']}, mode {h.get('mode', srv['access'])}, "
            f"workspace {h.get('workspace', srv['workspace'])}" + (", network on" if h.get("network") else "")
        )
    elif srv["pid"]:
        srv_str = f"process {srv['pid']} running but /health is not answering on 127.0.0.1:{srv['port']}"
    else:
        srv_str = f"not running (would listen on 127.0.0.1:{srv['port']}, {srv['access']} mode)"
    br_str = (
        f"{br['cdp_label'] or 'Chromium'} on CDP port {br['cdp_port']} - running"
        if br["running"]
        else f"{br['binary']} - not running (port {br['cdp_port']})"
        if br["binary"]
        else f"{br['configured']} (configured, NOT FOUND)"
        if br["configured"]
        else "not found (install Chrome/Edge or run: agy-gemini browser use PATH)"
    )
    acct_str = (data["account"] or "(browser default)") + (
        f"; browser shows {data['signed_in']}" if data["signed_in"] else ""
    )
    print(
        f"AGY-Gemini {data['version']}\n"
        f"  Home:       {data['home']}\n  Server:     {srv_str}\n  Public URL: {srv['public_url']}\n"
        f"  Browser:    {br_str}\n  Profile:    {br['profile']}\n  Account:    {acct_str}\n"
        f"  Model:      {data['model']} ({data['model_source']})\n  Connector:  {data['connector']}"
    )
    return 0


def cmd_logs(argv: list[str]) -> int:
    args = parse_args(
        "agy-gemini logs",
        argv,
        lambda p: (
            p.add_argument("target", nargs="?", default="server", choices=("server", "browser", "agent", "activity")),
            p.add_argument("-n", "--lines", type=int, default=60),
            p.add_argument("-f", "--follow", action="store_true"),
        ),
    )
    if isinstance(args, int):
        return args
    if args.lines < 0:
        print("agy-gemini logs: -n must be non-negative", file=sys.stderr)
        return 2
    path = {
        "server": config.SERVER_LOG,
        "browser": config.BROWSER_LOG,
        "agent": config.AGENT_LOG,
        "activity": config.activity_path(),
    }[args.target]
    if not path.exists():
        print(f"No {args.target} log found at {path}", file=sys.stderr)
        return 1
    for line in config.tail_lines(path, args.lines):
        print(line)
    if args.follow:
        sys.stdout.flush()
        return _follow_file(path)
    return 0


def cmd_usage(argv: list[str]) -> int:
    from agy_gemini.browser import usage

    args = parse_args(
        "agy-gemini usage",
        argv,
        lambda p: (
            p.add_argument("-r", "--refresh", action="store_true", help="bypass cache and fetch live from Gemini"),
            p.add_argument("--json", action="store_true", help="print normalized usage JSON"),
            p.add_argument("--t3", action="store_true", help="print T3 Code HTTP quota source JSON (version 1)"),
            p.add_argument("--provider-id", default=None, help="override providerInstanceId in --t3 / --url output"),
            p.add_argument("--url", action="store_true", help="print the localhost HTTP quota source URL for T3 Code"),
            p.add_argument("--no-launch", action="store_true", help="do not auto-launch the bridge browser if stopped"),
        ),
        description="Read Gemini session and weekly usage limits.",
        add_help=True,
    )
    if isinstance(args, int):
        return args

    if args.url:
        port = config.server_settings()["PORT"]
        pid = (args.provider_id if args.provider_id is not None else usage.usage_provider_id()).strip()
        url = f"http://127.0.0.1:{port}/usage"
        if pid:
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

    args = parse_args(
        "agy-gemini skills list",
        rest,
        lambda p: (
            p.add_argument("-C", dest="cwd", default=".", help="project folder (default: current directory)"),
            p.add_argument("--json", action="store_true", help="print discovered skills as JSON"),
            p.add_argument("-v", "--verbose", action="store_true", help="also show scanned search roots"),
        ),
        description="List discovered Agent Skills (SKILL.md).",
        add_help=True,
    )
    if isinstance(args, int):
        return args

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
