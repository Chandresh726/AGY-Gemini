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
from agy_gemini.core import config, winplat
from agy_gemini.mcp.lifecycle import passphrase_file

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
