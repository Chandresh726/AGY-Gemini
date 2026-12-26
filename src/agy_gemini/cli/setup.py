"""`agy-gemini setup`: guided, resumable Windows setup from a fresh checkout to a working Gemini connector.

Steps: requirements -> settings -> server -> sign_in -> connector -> client.
Exit codes: 0 complete (or --status), 2 usage/TTY error, 11 needs human browser action, 12 setup error, 130 cancel.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from agy_gemini import VERSION
from agy_gemini.browser import chrome
from agy_gemini.cli import commands
from agy_gemini.cli._args import parse_args
from agy_gemini.core import config

STEPS: tuple[tuple[str, str], ...] = (
    ("requirements", "Python and a Chromium browser"),
    ("settings", "port, access mode, workspace and public URL in server.env"),
    ("server", "start the local MCP server and check /health"),
    ("sign_in", "sign in to Google in the dedicated browser and verify Gemini access"),
    ("connector", "create the Gemini custom connector and verify it appears"),
    ("client", "register the ACP agent in your editor or ACP client"),
)
_CANCEL = 130


class _Cancel(Exception):
    pass


def setup_state_path() -> Path:
    return config.STATE_DIR / "setup.json"


def load_state() -> dict[str, Any]:
    data = config.read_json(setup_state_path(), {})
    return data if isinstance(data, dict) else {}


def save_state(state: dict[str, Any]) -> None:
    config.write_private(setup_state_path(), json.dumps(state, indent=1))


def _step_names() -> list[str]:
    return [name for name, _ in STEPS]


def _ask(prompt: str, default: str, interactive: bool) -> str:
    if not interactive:
        return default
    try:
        return input(f"{prompt} [{default}]: ").strip() or default
    except (EOFError, KeyboardInterrupt):
        raise _Cancel() from None


def _wait_enter(text: str, interactive: bool) -> None:
    if not interactive:
        raise _Cancel()
    try:
        input(f"{text} Press Enter when done...")
    except (EOFError, KeyboardInterrupt):
        raise _Cancel() from None


def _step_requirements(state: dict[str, Any], args: argparse.Namespace, interactive: bool) -> int:
    binary = chrome.browser_binary()
    if not binary:
        print("  - No Chromium-based browser found. Install Chrome or Edge, or run: agy-gemini browser use PATH")
        return 12
    print(f"  browser: {binary}")
    state.setdefault("done", []).append("requirements")
    return 0


def _step_settings(state: dict[str, Any], args: argparse.Namespace, interactive: bool) -> int:
    existing = config.read_env_file(config.SERVER_ENV)
    try:
        port_default = int(existing.get("PORT") or config.DEFAULT_PORT)
    except ValueError:
        port_default = config.DEFAULT_PORT
    access_default = (existing.get("ACCESS") or "sandbox").strip().lower()
    if access_default not in ("sandbox", "full"):
        access_default = "sandbox"
    ws_default = existing.get("WORKSPACE") or config.default_workspace()
    old_public = (existing.get("PUBLIC_URL") or "").strip().rstrip("/")
    public_default = args.public_url or old_public
    acct_default = args.account or config.read_env_file(config.CONFIG).get("AGY_GEMINI_ACCOUNT") or ""

    port_raw = str(args.port) if args.port is not None else _ask("MCP server port", str(port_default), interactive)
    try:
        port = int(port_raw)
        if not (1 <= port <= 65535):
            raise ValueError
    except ValueError:
        print(f"agy-gemini setup: invalid port {port_raw!r}", file=sys.stderr)
        return 2

    access = (
        args.access.strip().lower() if args.access is not None
        else _ask("Access mode (sandbox = one workspace folder / AppContainer shell; full = whole machine)",
                  access_default, interactive).strip().lower()
    )
    if access not in ("sandbox", "full"):
        print(f"agy-gemini setup: invalid access mode {access!r} (choose sandbox or full)", file=sys.stderr)
        return 2

    workspace = os.path.realpath(os.path.expanduser(
        args.workspace if args.workspace else _ask("Workspace folder", ws_default, interactive)
    ))
    try:
        os.makedirs(workspace, exist_ok=True)
    except OSError as e:
        print(f"agy-gemini setup: cannot create workspace {workspace}: {e}", file=sys.stderr)
        return 12

    if args.public_url is not None:
        public = args.public_url.strip().rstrip("/")
    elif interactive:
        public = _ask("Public base URL for the MCP server (blank = local only)", public_default, True).strip().rstrip("/")
    else:
        local_ports = {str(existing.get("PORT") or port_default), str(port)}
        local_urls = {"", *(f"http://{h}:{q}" for h in ("127.0.0.1", "localhost") for q in local_ports)}
        public = "" if public_default in local_urls else public_default
    if public and not public.startswith(("http://", "https://")):
        print(f"agy-gemini setup: PUBLIC_URL must start with http:// or https://: {public!r}", file=sys.stderr)
        return 2

    account = (
        args.account if args.account is not None
        else _ask("Google account email to pin (blank = browser default)", acct_default, interactive).strip()
    )

    config.update_env_file(config.SERVER_ENV, {
        "PORT": str(port), "ACCESS": access, "WORKSPACE": workspace, "PUBLIC_URL": public,
    })
    if account:
        config.set_config_value("AGY_GEMINI_ACCOUNT", account)
    print(f"  PORT={port}  ACCESS={access}  WORKSPACE={workspace}")
    print(f"  PUBLIC_URL={public or f'(local) http://127.0.0.1:{port}'}")
    if account:
        print(f"  AGY_GEMINI_ACCOUNT={account}")
    print(f"  saved in {config.SERVER_ENV}")
    state.setdefault("done", []).append("settings")
    return 0


def _step_server(state: dict[str, Any], args: argparse.Namespace, interactive: bool) -> int:
    settings = config.server_settings()
    print(f"  starting the MCP server on 127.0.0.1:{settings['PORT']} ({settings['ACCESS']} mode)...")
    if commands.start_server(quiet=True) != 0:
        print(f"  The server did not become healthy. Log: {config.SERVER_LOG}", file=sys.stderr)
        print(f"  If another server already uses port {settings['PORT']}, "
              "stop it first or re-run: agy-gemini setup --port <other>", file=sys.stderr)
        return 12
    health = commands.server_health(settings["PORT"]) or {}
    print(f"  server healthy: mode={health.get('mode')}, workspace={health.get('workspace')}")
    print(f"  MCP URL: {settings['PUBLIC_URL']}/mcp")
    state.setdefault("done", []).append("server")
    return 0


def _probe(state: dict[str, Any]) -> dict[str, Any]:
    from agy_gemini.runtime import bridge

    res = bridge.probe_account(account=None)
    state["probe"] = res
    acct = str(res.get("account") or "")
    if acct:
        modes = res.get("modes") or {}
        bridge.remember_plan(acct, bool(modes.get("neon") or modes.get("deep")))
    return res


def _step_sign_in(state: dict[str, Any], args: argparse.Namespace, interactive: bool) -> int:
    from agy_gemini.runtime import bridge

    if commands.cmd_browser(["open"]):
        return 12
    tries = 3 if interactive else 1
    for attempt in range(tries):
        try:
            res = _probe(state)
            print(f"  signed in as {res.get('account')}; modes={json.dumps(res.get('modes') or {})}; "
                  f"task_mode={res.get('task_mode')}; connector={res.get('connector')}")
            state.setdefault("done", []).append("sign_in")
            return 0
        except bridge.SignedOutError:
            print("  Gemini is not signed in yet in the dedicated browser window.")
            if not interactive:
                print("  Sign in at https://gemini.google.com in that window, then run:\n    agy-gemini setup --from sign_in")
                return 11
            _wait_enter("Sign in to Google in the browser window (the one AGY-Gemini opened).", True)
        except Exception as e:
            print(f"  Gemini probe failed: {e}")
            if not interactive or attempt + 1 >= tries:
                print("  Fix the issue above, then run: agy-gemini setup --from sign_in")
                return 11 if not interactive else 12
            _wait_enter("Fix the issue in the browser, then", True)
    print("  Still could not verify Gemini sign-in; run `agy-gemini setup --from sign_in` to retry.", file=sys.stderr)
    return 12


def _step_connector(state: dict[str, Any], args: argparse.Namespace, interactive: bool) -> int:
    settings = config.server_settings()
    name = config.effective_setting("AGY_GEMINI_CONNECTOR", config.DEFAULT_CONNECTOR)[0]
    if (state.get("probe") or {}).get("connector"):
        print(f"  connector {name!r} is available in the @ menu.")
        state.setdefault("done", []).append("connector")
        return 0
    acct = config.read_env_file(config.CONFIG).get("AGY_GEMINI_ACCOUNT", "")
    print(f"\nCreate the Gemini custom connector:\n"
          f"  1. In the signed-in browser, open https://gemini.google.com as {acct or 'your Google account'}.\n"
          f"  2. Open Settings / Customize -> Connectors -> Custom apps -> Add a custom app.\n"
          f"  3. Name: {name}\n"
          f"     MCP server URL: {settings['PUBLIC_URL']}/mcp\n"
          f"     Passphrase (OAuth consent page): run `agy-gemini server passphrase` to view\n"
          f"     (Gemini must be able to reach that URL; for a public HTTPS URL see `agy-gemini tunnel status`.)\n")
    for _ in range(3 if interactive else 1):
        if interactive:
            _wait_enter("Add the connector in Gemini, then", True)
        try:
            res = _probe(state)
        except Exception as e:
            print(f"  Gemini probe failed: {e}")
            res = {}
        if res.get("connector"):
            print(f"  connector {name!r} found in the @ menu.")
            state.setdefault("done", []).append("connector")
            return 0
        print(f"  Gemini did not show the connector {name!r} in its @ menu yet.")
        if not interactive:
            print("  After creating it, run: agy-gemini setup --from connector")
            return 11
    print("  Connector still missing; check the MCP URL/passphrase and run: agy-gemini setup --from connector",
          file=sys.stderr)
    return 12


def _step_client(state: dict[str, Any], args: argparse.Namespace, interactive: bool) -> int:
    print("\nRegister AGY-Gemini as an ACP agent in your editor (AGY-Gemini never edits client settings):\n")
    commands.print_config("acp")
    print("Restart your ACP client and pick AGY-Gemini as the agent. "
          "(For client-specific snippets, run `agy-gemini config t3` or `agy-gemini config zed`.)")
    state.setdefault("done", []).append("client")
    return 0


_HANDLERS = {
    "requirements": _step_requirements,
    "settings": _step_settings,
    "server": _step_server,
    "sign_in": _step_sign_in,
    "connector": _step_connector,
    "client": _step_client,
}


def _status(as_json: bool) -> int:
    state = load_state()
    done = set(state.get("done") or [])
    names = _step_names()
    completed = bool(state.get("completed")) or all(n in done for n in names)
    next_step = next((n for n in names if n not in done), None)
    if as_json:
        print(json.dumps({
            "completed": completed,
            "done": [n for n in names if n in done],
            "pending": [n for n in names if n not in done],
            "next_step": next_step,
            "steps": [{"name": n, "description": d} for n, d in STEPS],
        }, indent=2))
        return 0
    print(f"AGY-Gemini setup progress ({setup_state_path()})")
    for name, desc in STEPS:
        print(f"  {'[x]' if name in done else '[ ]'} {name:<13} {desc}")
    if completed:
        print("Setup complete.")
    elif next_step:
        print(f"Next step: {next_step}. Run `agy-gemini setup` (or `agy-gemini setup --from {next_step}`).")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(
        "agy-gemini setup",
        argv,
        lambda p: (
            p.add_argument("--agent", action="store_true"),
            p.add_argument("--yes", "-y", action="store_true"),
            p.add_argument("--status", action="store_true"),
            p.add_argument("--json", action="store_true"),
            p.add_argument("--from", dest="from_step", default=None, choices=_step_names()),
            p.add_argument("--restart", action="store_true"),
            p.add_argument("--access", default=None, choices=("sandbox", "full")),
            p.add_argument("--workspace", default=None),
            p.add_argument("--public-url", default=None),
            p.add_argument("--account", default=None),
            p.add_argument("--port", type=int, default=None),
        ),
    )
    if isinstance(args, int):
        return args

    if args.status:
        return _status(args.json)
    if args.json:
        print("agy-gemini setup: --json is only valid with --status", file=sys.stderr)
        return 2
    if args.restart:
        try:
            setup_state_path().unlink()
        except OSError:
            pass

    state = load_state()
    done: list[str] = list(dict.fromkeys(state.get("done") or []))
    state["done"] = done
    names = _step_names()
    start_idx = names.index(args.from_step) if args.from_step else 0
    if args.from_step:
        keep = set(names[:start_idx])
        state["done"] = done = [n for n in done if n in keep]
        state["completed"] = False

    non_interactive = args.yes or args.agent or bool(os.environ.get("AGY_GEMINI_AGENT"))
    interactive = sys.stdin.isatty() and not non_interactive
    if not interactive and not non_interactive:
        print("agy-gemini setup needs an interactive terminal. Run with --yes for defaults or --status to inspect.",
              file=sys.stderr)
        return 2

    print(f"AGY-Gemini {VERSION} setup")
    pending = [n for n in names[start_idx:] if n not in done]
    if not pending:
        print("Setup is already complete. Use --restart or --from STEP to run a step again.")
        return 0

    for name in pending:
        print(f"\n== {name}: {dict(STEPS)[name]}")
        try:
            rc = _HANDLERS[name](state, args, interactive)
        except _Cancel:
            save_state(state)
            print(f"\nStopped before finishing {name}. Run `agy-gemini setup` again to resume.", file=sys.stderr)
            return _CANCEL
        state["done"] = list(dict.fromkeys(state.get("done") or []))
        save_state(state)
        if rc != 0:
            if rc == 11:
                print("\nWaiting on you: finish the step above, then run `agy-gemini setup` again to resume.")
            return rc

    state["completed"] = all(n in state["done"] for n in names)
    save_state(state)
    print("\nSetup complete. Run `agy-gemini doctor --live` to verify the whole chain."
          if state["completed"] else "\nPartially done. Run `agy-gemini setup --status` to see what is left.")
    return 0
