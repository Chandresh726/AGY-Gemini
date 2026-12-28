"""Settings, account, model, connector, and ACP client snippet commands."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from agy_gemini.browser import chrome
from agy_gemini.cli._args import parse_args
from agy_gemini.core import accounts, config, winplat
from agy_gemini.mcp.lifecycle import passphrase_file, server_info

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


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


def render_snippet(exe: str, client: str = "acp") -> str:
    """Return a formatted config snippet for ``client`` ('acp', 't3', 'zed', or 'all')."""
    kind = (client or "acp").strip().lower()
    if kind in ("t3", "t3code", "t3-code"):
        kind = "t3"
    blocks = {
        "acp": (
            "Generic ACP client (stdio): configure your client to launch this command",
            {"command": exe, "args": ["acp"]},
        ),
        "t3": (
            'T3 Code: add under "providerInstances" in %USERPROFILE%\\.t3\\userdata\\settings.json, '
            "then restart T3 Code (AGY-Gemini never edits that file for you)\n"
            "Optional: set CLIENT_PROFILE=t3 in server.env for T3 worktrees/attachments",
            {
                config.DEFAULT_CONNECTOR: {
                    "driver": "acpRegistry",
                    "displayName": config.DEFAULT_CONNECTOR,
                    "enabled": True,
                    "config": {"source": "local", "commandPath": exe, "commandArgs": ["acp"]},
                }
            },
        ),
        "zed": (
            'Zed: add under "agent_servers" in %USERPROFILE%\\.config\\zed\\settings.json',
            {
                config.DEFAULT_CONNECTOR: {
                    "type": "custom",
                    "command": exe,
                    "args": ["acp"],
                    "env": {},
                }
            },
        ),
    }
    if kind not in (*blocks, "all"):
        raise ValueError(f"unknown client {client!r}; choose acp, t3, zed or all")
    parts: list[str] = []
    for name, (title, obj) in blocks.items():
        if kind in (name, "all"):
            body = json.dumps(obj, indent=2)
            shown = body if name == "acp" else body[2:-2]
            parts.append(f"{title}:\n\n{shown}\n")
    return "\n".join(parts)


def print_config(client: str) -> int:
    try:
        print(render_snippet(self_command(), client))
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


def _cmd_account_list(rest: list[str]) -> int:
    from agy_gemini.runtime import pool

    args = parse_args(
        "agy-gemini account list",
        rest,
        lambda p: p.add_argument("--json", dest="as_json", action="store_true", help="print account pool as JSON"),
    )
    if isinstance(args, int):
        return args
    accts = accounts.list_accounts()
    strat = pool.effective_strategy()
    rows: list[dict] = []
    for ctx in accts:
        running = bool(chrome.cdp_up(acct=ctx))
        cd = pool.get_account_cooldown(ctx.id)
        s_pct, w_pct = pool.snapshot_usage_pcts(ctx)
        rows.append({
            "id": ctx.id,
            "email": ctx.email or None,
            "enabled": ctx.enabled,
            "priority": ctx.priority,
            "cdp_port": ctx.cdp_port,
            "profile_dir": str(ctx.profile_dir),
            "running": running,
            "cooldown": cd,
            "session_pct": s_pct,
            "weekly_pct": w_pct,
            "is_primary": ctx.is_primary,
        })
    if args.as_json:
        print(json.dumps({"strategy": strat, "accounts": rows}, indent=2))
        return 0
    print(f"Strategy: {strat} ({len([r for r in rows if r['enabled']])}/{len(rows)} enabled)")
    for r in rows:
        state = "enabled" if r["enabled"] else "disabled"
        browser = "running" if r["running"] else "stopped"
        email_str = r["email"] or "(unprobed)"
        usage_parts: list[str] = []
        if r["session_pct"] is not None:
            usage_parts.append(f"sess {r['session_pct']:.0f}%")
        if r["weekly_pct"] is not None:
            usage_parts.append(f"wk {r['weekly_pct']:.0f}%")
        usage_str = f"  [{', '.join(usage_parts)}]" if usage_parts else ""
        cd_str = f"  (cooldown: {r['cooldown'].get('reason', 'active')})" if r["cooldown"] else ""
        print(
            f"  {'*' if r['enabled'] else '-'} {r['id']:<14} {email_str:<28} "
            f"p={r['priority']}  port={r['cdp_port']}  {state:<8}  {browser}{usage_str}{cd_str}"
        )
    return 0


def _cmd_account_add(rest: list[str]) -> int:
    args = parse_args(
        "agy-gemini account add",
        rest,
        lambda p: (
            p.add_argument("name", help="short account ID (e.g. work, personal2)"),
            p.add_argument("--email", default="", help="Google account email (optional; auto-detected on probe)"),
            p.add_argument("--priority", type=int, default=None, help="priority rank (1 = highest)"),
            p.add_argument("--no-browser", action="store_true", help="register account without launching Chrome"),
        ),
    )
    if isinstance(args, int):
        return args
    email = (args.email or "").strip()
    if email and not _EMAIL_RE.fullmatch(email):
        print(f"agy-gemini account add: invalid email {email!r}", file=sys.stderr)
        return 2
    try:
        ctx = accounts.add_account(args.name, email=email, priority=args.priority)
    except ValueError as e:
        print(f"agy-gemini account add: {e}", file=sys.stderr)
        return 2
    print(f"Added account '{ctx.id}' (port {ctx.cdp_port}, priority {ctx.priority}, profile {ctx.profile_dir}).")
    if args.no_browser:
        print(f"Next: run `agy-gemini browser open --account {ctx.id}` to sign in, then `agy-gemini account probe {ctx.id}`.")
        return 0
    try:
        chrome.ensure_browser(visible=True, acct=ctx)
        r = chrome.open_tab("https://gemini.google.com", session=f"agyg-onboard-{ctx.id}", acct=ctx)
        if r.returncode != 0:
            detail = (r.stderr or r.stdout or "").strip()
            print(f"Warning: could not open Gemini tab ({detail or f'exit {r.returncode}'}).", file=sys.stderr)
            print(f"Run `agy-gemini browser open --account {ctx.id}` when ready.")
            return 0
    except Exception as e:
        print(f"Warning: could not launch browser for '{ctx.id}': {e}", file=sys.stderr)
        print(f"Run `agy-gemini browser open --account {ctx.id}` when ready.")
        return 0
    conn = config.effective_setting("AGY_GEMINI_CONNECTOR", config.DEFAULT_CONNECTOR)[0]
    pub_url = server_info().get("public_url") or ""
    print(
        f"Opened https://gemini.google.com in Chrome for '{ctx.id}' (port {ctx.cdp_port}).\n"
        f"  1. Sign in to the Google account in that window.\n"
        f"  2. Add the MCP connector '{conn}'" + (f" ({pub_url})" if pub_url else "") + " in Gemini Settings -> Apps/Connectors.\n"
        f"  3. Run `agy-gemini account probe {ctx.id}` to verify sign-in and discover available models."
    )
    return 0


def _cmd_account_probe(rest: list[str]) -> int:
    from agy_gemini.runtime import bridge

    args = parse_args(
        "agy-gemini account probe",
        rest,
        lambda p: p.add_argument("account_id", nargs="?", default=None, help="account ID or email (default: all enabled)"),
    )
    if isinstance(args, int):
        return args
    if args.account_id:
        ctx = accounts.find_account(args.account_id)
        if ctx is None:
            print(f"agy-gemini account probe: unknown account {args.account_id!r}", file=sys.stderr)
            return 2
        targets = [ctx]
    elif accounts.is_multi_account():
        targets = accounts.enabled_accounts()
        if not targets:
            print("agy-gemini account probe: no enabled accounts to probe", file=sys.stderr)
            return 1
    else:
        targets = [accounts.resolve_account(None)]
    rc = 0
    for ctx in targets:
        try:
            acct_arg = ctx.email or None
            res = bridge.probe_account(account=acct_arg, acct=ctx)
            shown = res.get("account") or ctx.email or "(unknown)"
            modes = [k for k, ok in (res.get("modes") or {}).items() if ok]
            task_str = "yes" if res.get("task_mode") else "no"
            conn_str = "ok" if res.get("connector") else "missing"
            print(f"  {ctx.id}: {shown} | models: {', '.join(modes) or '-'} | task: {task_str} | connector: {conn_str}")
        except Exception as e:
            print(f"  {ctx.id}: probe failed ({e})", file=sys.stderr)
            rc = 1
    return rc


def _cmd_account_remove(rest: list[str]) -> int:
    args = parse_args(
        "agy-gemini account remove",
        rest,
        lambda p: (
            p.add_argument("account_id", help="account ID or email to remove"),
            p.add_argument("--delete-profile", action="store_true", help="also delete the account's Chrome profile directory"),
        ),
    )
    if isinstance(args, int):
        return args
    ctx = accounts.find_account(args.account_id)
    if ctx is None:
        print(f"agy-gemini account remove: unknown account {args.account_id!r}", file=sys.stderr)
        return 2
    if ctx.is_primary:
        print("agy-gemini account remove: cannot remove the primary account", file=sys.stderr)
        return 2
    if config.active_tab_targets(account_id=ctx.id):
        print(f"agy-gemini account remove: account '{ctx.id}' has active turn(s); wait until they finish", file=sys.stderr)
        return 1
    pid = config.read_pid(ctx.browser_pid)
    if pid and winplat.pid_alive(pid):
        try:
            chrome.stop_browser(acct=ctx)
        except Exception as e:
            print(f"Warning: could not stop browser for '{ctx.id}': {e}", file=sys.stderr)
    profile_existed = ctx.profile_dir.exists()
    try:
        removed = accounts.remove_account(ctx.id, delete_profile=args.delete_profile)
    except (KeyError, ValueError) as e:
        print(f"agy-gemini account remove: {e}", file=sys.stderr)
        return 1
    if not args.delete_profile:
        suffix = " (profile directory kept on disk)"
    elif not profile_existed:
        suffix = " (no profile directory existed)"
    elif not removed.profile_dir.exists():
        suffix = " (deleted profile directory)"
    else:
        suffix = f" (profile directory could not be removed; delete manually at {removed.profile_dir})"
    print(f"Removed account '{removed.id}'{suffix}.")
    return 0


def cmd_account(argv: list[str]) -> int:
    from agy_gemini.runtime import bridge, pool

    sub = argv[0] if argv else "show"
    rest = argv[1:] if argv else []
    if sub == "list":
        return _cmd_account_list(rest)
    if sub == "add":
        return _cmd_account_add(rest)
    if sub == "probe":
        return _cmd_account_probe(rest)
    if sub in ("enable", "disable"):
        if len(rest) != 1:
            print(f"usage: agy-gemini account {sub} ID", file=sys.stderr)
            return 2
        want = sub == "enable"
        try:
            ctx = accounts.update_account(rest[0], enabled=want)
        except KeyError as e:
            print(f"agy-gemini account {sub}: {e}", file=sys.stderr)
            return 2
        except ValueError as e:
            print(f"agy-gemini account {sub}: {e}", file=sys.stderr)
            return 1
        if want:
            pool.clear_account_cooldown(ctx.id)
            print(f"Enabled account '{ctx.id}'.")
        else:
            print(f"Disabled account '{ctx.id}'.")
            if not accounts.enabled_accounts():
                print("Warning: no enabled accounts remain in the pool.", file=sys.stderr)
        return 0
    if sub == "remove":
        return _cmd_account_remove(rest)
    if sub == "strategy":
        env_val, env_src = config.effective_setting("AGY_GEMINI_LB_STRATEGY", "")
        env_norm = env_val.strip().lower()
        env_overrides = env_src != "default" and env_norm in accounts.VALID_LB_STRATEGIES
        if not rest:
            cur = pool.effective_strategy()
            note = f" (overridden by AGY_GEMINI_LB_STRATEGY={env_norm} from {env_src})" if env_overrides else ""
            print(f"Strategy: {cur}{note}")
            print(f"Available: {', '.join(accounts.VALID_LB_STRATEGIES)}")
            return 0
        if len(rest) != 1:
            print(f"usage: agy-gemini account strategy [{'|'.join(accounts.VALID_LB_STRATEGIES)}]", file=sys.stderr)
            return 2
        try:
            chosen = accounts.set_registry_strategy(rest[0])
        except ValueError as e:
            print(f"agy-gemini account strategy: {e}", file=sys.stderr)
            return 2
        print(f"Set account pool strategy to '{chosen}'.")
        if env_overrides and env_norm != chosen:
            print(
                f"Note: AGY_GEMINI_LB_STRATEGY={env_norm} ({env_src}) currently overrides accounts.json.",
                file=sys.stderr,
            )
        return 0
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
        if accounts.is_multi_account():
            all_accts = accounts.list_accounts()
            en = len([a for a in all_accts if a.enabled])
            print(f"Pool:       {en}/{len(all_accts)} enabled, strategy {pool.effective_strategy()} (run: agy-gemini account list)")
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
    print(
        f"unknown account command {sub!r}; choose show, list, add, probe, enable, disable, remove, strategy, use or reset",
        file=sys.stderr,
    )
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
        print(
            f"Connector name: {name}\nMCP Server URL: {mcp_url}\n"
            f"Passphrase:     (run `agy-gemini server passphrase` to view; stored in {passphrase_file()})\n\n"
            f"Create the connector in Gemini:\n"
            f"  1. Open https://gemini.google.com signed in as {acct or '(your Google account)'}.\n"
            f"  2. Settings / Customize -> Connectors -> Custom apps -> Add a custom app.\n"
            f"  3. Name it: {name}\n     MCP server URL: {mcp_url}\n"
            f"  4. When Gemini first calls it, approve the OAuth login with the passphrase above.\n"
            f"  5. Make sure the app's URL is reachable from Google (PUBLIC_URL in {config.SERVER_ENV})."
        )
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
        print(
            f"Set AGY_GEMINI_CONNECTOR={new_name}\n"
            "Rename the custom app to the same name in Gemini so the @ menu matches."
        )
        return 0
    print(f"unknown connector command {sub!r}; choose show or name", file=sys.stderr)
    return 2
