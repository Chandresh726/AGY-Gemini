"""Command-line entry point, help registry, and dispatcher for ``agy-gemini``."""

from __future__ import annotations

import argparse
import dataclasses
import difflib
import importlib
import os
import sys
from typing import Callable

from agy_gemini import VERSION
from agy_gemini.core import config
from agy_gemini.core.winplat import utf8_stdio


def _lazy(module_name: str, attr: str) -> Callable[[list[str]], int]:
    def _handler(argv: list[str]) -> int:
        mod = importlib.import_module(f"agy_gemini.{module_name}")
        return int(getattr(mod, attr)(argv))
    return _handler


GROUPS: tuple[str, ...] = ("Get started", "Use", "Change settings", "Server & tunnel", "Maintenance")


@dataclasses.dataclass(frozen=True)
class CommandSpec:
    group: str
    summary: str
    help_text: str | Callable[[], str]
    handler: Callable[[list[str]], int]


def _format_tool_start(rec: dict) -> str:
    tool, a = rec.get("tool", "?"), rec.get("args") or {}
    if tool == "read_file":
        return f"  read  {a.get('path', '')}"
    if tool == "list_files":
        return f"  list  {a.get('path', '.')}"
    if tool == "search":
        return f"  search  {a.get('pattern', '')!r} in {a.get('path', '.')}"
    if tool == "write_file":
        return f"  write  {a.get('path', '')}"
    if tool == "edit_file":
        return f"  edit  {a.get('path', '')}"
    if tool == "run_command":
        return f"  $ {a.get('command', '')[:120]}"
    return f"  {tool}  {a.get('path') or a.get('cwd') or ''}".rstrip()


class TerminalSink:
    """Writes only the answer to stdout; progress and short tool lines go to stderr."""

    def __init__(self, quiet: bool = False) -> None:
        self.quiet = quiet
        self.exit_code = 0

    async def progress(self, line: str) -> None:
        if not self.quiet:
            from agy_gemini.runtime import runner

            _, body = runner.strip_progress(line)
            print(body, file=sys.stderr, flush=True)

    async def update(self, text: str) -> None:
        if not self.quiet and text.strip():
            print(text.strip(), file=sys.stderr, flush=True)

    async def tool_start(self, rec: dict) -> None:
        if not self.quiet:
            print(_format_tool_start(rec), file=sys.stderr, flush=True)

    async def tool_progress(self, rec: dict) -> None:
        return None

    async def tool_end(self, rec: dict) -> None:
        if not self.quiet:
            print(f" {' ok' if rec.get('ok') else ' failed'}", file=sys.stderr, flush=True)

    async def answer(self, text: str, chat: str | None) -> None:
        del chat
        if text:
            sys.stdout.write(text if text.endswith("\n") else text + "\n")
            sys.stdout.flush()

    async def failed(self, code: int, hint: str, stderr_tail: list[str], partial: str) -> None:
        self.exit_code = code
        print(f"agy-gemini: bridge failed (exit {code}: {hint})", file=sys.stderr, flush=True)

    def supports_compaction_updates(self) -> bool:
        return False

    async def compaction_update(
        self,
        compaction_id: str,
        status: str,
        *,
        summary: str = "",
        error: str = "",
    ) -> None:
        return None

    async def usage_update(self, pressure) -> None:
        return None


def _cmd_ask(argv: list[str]) -> int:
    import asyncio
    import hashlib
    import signal
    import stat
    import uuid
    from agy_gemini.runtime import runner

    p = argparse.ArgumentParser(prog="agy-gemini ask", description="Ask a question about a folder.")
    p.add_argument("-C", dest="cwd", default=".", help="project folder (default: current directory)")
    p.add_argument("-m", "--model", default=None, help=f"model to use (default: {config.current_default_model()})")
    p.add_argument("-c", "--continue", dest="cont", action="store_true", help="continue the last ask session")
    p.add_argument("--chat", action="store_true", help="turn off Task mode")
    p.add_argument("--window", default=None, help="minutes to keep the chat open")
    p.add_argument("--timeout", default=None, help="seconds to wait for an answer")
    p.add_argument("--account", default=None, help="Google account email")
    p.add_argument("-q", "--quiet", action="store_true", help="hide progress and tool lines on stderr")
    p.add_argument("question", nargs="*", help="question text (reads from stdin if omitted)")
    try:
        args = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2

    piped = None
    try:
        is_tty = sys.stdin.isatty()
    except (OSError, ValueError):
        is_tty = True
    if not is_tty:
        try:
            mode = os.fstat(0).st_mode
            if stat.S_ISFIFO(mode) or stat.S_ISREG(mode) or not args.question:
                piped = sys.stdin.read()
        except (OSError, ValueError):
            piped = None
    if args.question:
        text = " ".join(args.question)
        if piped and piped.strip():
            text += "\n\n<stdin>\n" + piped.rstrip("\n") + "\n</stdin>"
    elif piped is not None:
        text = piped
    else:
        p.print_usage(sys.stderr)
        print("agy-gemini ask: provide a question as arguments or on stdin", file=sys.stderr)
        return 2
    if not text.strip():
        print("agy-gemini ask: empty question", file=sys.stderr)
        return 2

    cwd = os.path.realpath(args.cwd)
    if not os.path.isdir(cwd):
        print(f"agy-gemini ask: {cwd} is not a folder", file=sys.stderr)
        return 2
    last_file = config.CLI_LAST_DIR / hashlib.sha1(cwd.encode("utf-8")).hexdigest()[:16]

    req_mode = config.valid_mode("chat" if args.chat else "task", args.account)
    session: runner.Session | None = None
    if args.cont and last_file.exists():
        try:
            prev_sid = last_file.read_text(encoding="utf-8").strip()
        except OSError:
            prev_sid = ""
        if runner.valid_sid(prev_sid) and runner.Session.exists(prev_sid):
            session = runner.Session.load(prev_sid, cwd)
    if session is None:
        session = runner.Session(
            id="agyg-" + uuid.uuid4().hex[:12], cwd=cwd, mode=req_mode,
            model=args.model or config.current_default_model(mode=req_mode, account=args.account),
            started=False, account=args.account,
        )
    else:
        if session.mode != req_mode:
            runner._archive_chat(session, session.chat)
            session.chat = session.chat_account = None
            session.chat_mode = ""
            session.chat_turns = 0
            session.chat_est_tokens = 0
            session.chat_tool_calls = 0
            session.chat_dom_chars = 0
        session.mode = req_mode
        session.task = req_mode == "task"
        if args.model is not None:
            session.model = config.normalize_model_id(args.model, args.account)
        elif session.mode == "task" and config.normalize_model_id(session.model, args.account) == "auto":
            session.model = config.current_default_model(mode="task", account=args.account)

    session.window, session.timeout, session.account = args.window, args.timeout, args.account
    sink = TerminalSink(quiet=args.quiet)

    async def _run_with_sigint() -> str:
        loop = asyncio.get_running_loop()
        interrupted = False

        def _on_sigint() -> None:
            nonlocal interrupted
            interrupted = True
            runner.cancel(session)

        try:
            loop.add_signal_handler(signal.SIGINT, _on_sigint)
        except (NotImplementedError, RuntimeError):
            pass
        try:
            res = await runner.run_turn(session, text, sink)
            return "cancelled" if interrupted else res
        finally:
            try:
                loop.remove_signal_handler(signal.SIGINT)
            except (NotImplementedError, RuntimeError):
                pass

    try:
        stop_reason = asyncio.run(_run_with_sigint())
    except KeyboardInterrupt:
        runner.cancel(session)
        runner.close_tab(session)
        return 130
    if stop_reason == "cancelled":
        return 130
    if sink.exit_code == 0:
        try:
            config.write_private(last_file, session.id)
        except OSError:
            pass
    return sink.exit_code


def _cmd_acp(argv: list[str]) -> int:
    if argv:
        print("usage: agy-gemini acp", file=sys.stderr)
        return 2
    if sys.stdin.isatty():
        print("(agy-gemini acp waits for an ACP client on stdin; press Ctrl-C to quit.)", file=sys.stderr)
    from agy_gemini.runtime import acp
    try:
        acp.serve()
    except KeyboardInterrupt:
        return 130
    return 0


def _cmd_serve(argv: list[str]) -> int:
    if argv:
        print("usage: agy-gemini serve", file=sys.stderr)
        return 2
    from agy_gemini.cli import commands
    return commands.run_server_foreground()


def _cmd_help(argv: list[str]) -> int:
    if not argv:
        print(format_overview())
        return 0
    if len(argv) > 1:
        print("usage: agy-gemini help [COMMAND]", file=sys.stderr)
        return 2
    target = argv[0]
    if target in ("-h", "--help"):
        print(COMMANDS["help"].help_text)
        return 0
    spec = COMMANDS.get(target)
    if spec is None:
        _print_unknown_command(target)
        return 2
    print(_resolve_help(spec).rstrip())
    return 0


COMMANDS: dict[str, CommandSpec] = {
    "setup": CommandSpec(
        "Get started", "guided, resumable setup from fresh checkout to working connector",
        "Usage: agy-gemini setup [--status [--json]] [--from STEP] [--restart] [-y|--yes|--agent]\n"
        "                        [--port N] [--access sandbox|full] [--workspace DIR] [--public-url URL] [--account EMAIL]\n\n"
        "Steps: requirements -> settings -> server -> sign_in -> connector -> client.\n"
        "Exit codes: 0 complete, 2 usage/TTY error, 11 needs browser action, 12 setup error, 130 cancelled.",
        _lazy("cli.setup", "main"),
    ),
    "status": CommandSpec(
        "Get started", "one-screen overview of server, browser, account, and settings",
        "Usage: agy-gemini status [--json]\n\nShow version, MCP server, public URL, browser/CDP, account, model, and connector.",
        _lazy("cli.commands", "cmd_status"),
    ),
    "doctor": CommandSpec(
        "Get started", "check every part of the setup (add --live for a Gemini probe)",
        "Usage: agy-gemini doctor [--live] [--json]\n\n"
        "Verify Python, settings, MCP server, public URL, Tailscale/Funnel, browser/CDP, passphrase, and sign-in.\n"
        "Use --live to probe the Gemini web app end to end (no message sent).",
        _lazy("cli.doctor", "main"),
    ),
    "ask": CommandSpec(
        "Use", "ask a question about a folder (answer on stdout)",
        "Usage: agy-gemini ask [-C DIR] [-m MODEL] [-c|--continue] [--chat] [--window MIN] [--timeout SEC] [--account EMAIL] [-q] [QUESTION...]\n\n"
        "Answer goes to stdout; progress and tool calls go to stderr. Piped stdin is appended.\n"
        "Exit codes: 0 ok, 1 error/timeout, 2 usage, 3 no tools, 5 plan locked, 6 connector missing, 7 rate limit, 8 server down, 130 Ctrl-C.",
        _cmd_ask,
    ),
    "acp": CommandSpec(
        "Use", "speak ACP over stdin/stdout (for any ACP-compatible editor or client)",
        "Usage: agy-gemini acp\n\nRun the Agent Client Protocol (ACP) agent over stdin/stdout.\n"
        "Also starts automatically when `agy-gemini` runs with no arguments and non-tty stdin.",
        _cmd_acp,
    ),
    "skills": CommandSpec(
        "Use", "list discovered Agent Skills (SKILL.md)",
        "Usage: agy-gemini skills [list] [-C DIR] [--json] [-v]\n\n"
        "Discover SKILL.md skills across project-local, AGY_GEMINI_SKILLS_DIRS, and user-global roots.",
        _lazy("cli.commands", "cmd_skills"),
    ),
    "usage": CommandSpec(
        "Use", "show Gemini session & weekly usage limits (or T3 Code HTTP quota URL/JSON)",
        "Usage: agy-gemini usage [-r|--refresh] [--json | --t3] [--provider-id ID] [--url] [--no-launch]\n\n"
        "Reads https://gemini.google.com/usage over CDP without consuming an AI turn.\n"
        "Use --url to get the localhost HTTP quota source endpoint for T3 Code (Settings -> Providers -> Usage providers).",
        _lazy("cli.commands", "cmd_usage"),
    ),
    "bridge": CommandSpec(
        "Use", "run the low-level browser bridge directly",
        "Usage: agy-gemini bridge [-C DIR] [--model MODEL] [--task] [--new] [--window MIN] [--timeout SEC]\n"
        "                         [--account EMAIL] [--probe] [--print-prompt] [--queue-only] [QUESTION]\n\n"
        "Drives gemini.google.com directly over CDP WebSocket.",
        _lazy("runtime.bridge", "main"),
    ),
    "config": CommandSpec(
        "Change settings", "client snippets (acp|t3|zed|all) or read/edit AGY_GEMINI_* settings",
        f"Usage: agy-gemini config [acp|t3|zed|all | list | get KEY | set KEY VALUE | unset KEY | path | edit]\n\n"
        f"Print ACP client setup snippets or manage AGY_GEMINI_* settings in {config.CONFIG}.\n"
        "AGY-Gemini never edits third-party client settings files.",
        _lazy("cli.commands", "cmd_config"),
    ),
    "browser": CommandSpec(
        "Change settings", "inspect, choose, open, restart, or stop the bridge browser",
        "Usage: agy-gemini browser [show|status | list | use NAME|PATH [--no-restart] | reset [--no-restart] | open [--force] [URL] | restart | stop]\n\n"
        "Control the dedicated Chromium browser AGY-Gemini drives over CDP.",
        _lazy("cli.commands", "cmd_browser"),
    ),
    "account": CommandSpec(
        "Change settings", "show, verify/set, or reset the Google account",
        "Usage: agy-gemini account [show | use EMAIL | reset]\n\nInspect or pin AGY_GEMINI_ACCOUNT.",
        _lazy("cli.commands", "cmd_account"),
    ),
    "model": CommandSpec(
        "Change settings", "show, refresh, or set the default Gemini model",
        "Usage: agy-gemini model [refresh | MODEL]\n\n"
        "Show, refresh from the live Gemini UI, or set AGY_GEMINI_MODEL.\n"
        "Unlocked models are discovered dynamically from Gemini (e.g. `<Model> (Deeper analysis)`, `Auto`).",
        _lazy("cli.commands", "cmd_model"),
    ),
    "connector": CommandSpec(
        "Change settings", "show MCP URL and connector steps, or rename the connector",
        f"Usage: agy-gemini connector [show | name NEW]\n\n"
        f"Show setup steps for the Gemini custom connector (default {config.DEFAULT_CONNECTOR!r}) or rename AGY_GEMINI_CONNECTOR.",
        _lazy("cli.commands", "cmd_connector"),
    ),
    "server": CommandSpec(
        "Server & tunnel", "control the local MCP server (status|start|stop|restart|run|logs|tools|passphrase)",
        f"Usage: agy-gemini server status|start|stop|restart|run|logs|tools [--json]|passphrase [NEW]\n\n"
        f"Control the local MCP server (pid: {config.SERVER_PID}, log: {config.SERVER_LOG}, env: {config.SERVER_ENV}).",
        _lazy("cli.commands", "cmd_server"),
    ),
    "serve": CommandSpec(
        "Server & tunnel", "run the MCP server in the foreground",
        "Usage: agy-gemini serve\n\nRun the MCP server attached to this terminal (same as `agy-gemini server run`).",
        _cmd_serve,
    ),
    "tunnel": CommandSpec(
        "Server & tunnel", "inspect Tailscale Funnel, connect Tailscale, or map a Funnel port",
        "Usage: agy-gemini tunnel [status | url | up | funnel [--port N] [--https-port 8443] [--yes]]\n\n"
        "Inspect or explicitly configure a Tailscale Funnel HTTPS mapping for the local MCP server.",
        _lazy("cli.commands", "cmd_tunnel"),
    ),
    "logs": CommandSpec(
        "Server & tunnel", "view server, browser, agent, or activity logs",
        "Usage: agy-gemini logs [server|browser|agent|activity] [-n N] [-f]\n\nShow or follow AGY-Gemini logs.",
        _lazy("cli.commands", "cmd_logs"),
    ),
    "chats": CommandSpec(
        "Maintenance", "inspect or clean up AGY-Gemini threads in the Gemini web UI",
        "Usage: agy-gemini chats [status | clean [--all|--older-than H] [--dry-run] [--no-drain|--background] [--max-items N] | drain [--max-items N] [--background] [--force]]\n\n"
        "Only conversations recorded by AGY-Gemini in its local session cache are ever queued or deleted.",
        _lazy("cli.commands", "cmd_chats"),
    ),
    "version": CommandSpec(
        "Maintenance", "print version",
        "Usage: agy-gemini version [--check] | agy-gemini -V | --version",
        _lazy("cli.commands", "cmd_version"),
    ),
    "help": CommandSpec(
        "Maintenance", "show this overview or help for a command",
        "Usage: agy-gemini help [COMMAND] | agy-gemini <COMMAND> --help",
        _cmd_help,
    ),
}


def _resolve_help(spec: CommandSpec) -> str:
    return spec.help_text() if callable(spec.help_text) else spec.help_text


def format_overview() -> str:
    lines = [
        f"AGY-Gemini {VERSION}: run the Gemini web app as a coding agent on Windows (ACP + CLI).",
        "",
        "Usage:",
        "  agy-gemini <command> [options]",
        "  agy-gemini help <command> | agy-gemini <command> --help",
    ]
    width = max(len(name) for name in COMMANDS) + 2
    for group in GROUPS:
        entries = [(name, spec) for name, spec in COMMANDS.items() if spec.group == group]
        if entries:
            lines.extend(["", f"{group}:"])
            lines.extend(f"  agy-gemini {name:<{width}}{spec.summary}" for name, spec in entries)
    lines.extend([
        "",
        "Examples:",
        "  agy-gemini setup                         # first-time guided setup",
        "  agy-gemini status                        # server, browser, account, settings",
        "  agy-gemini ask \"why does the build fail?\"  # ask Gemini about the current folder",
        "  agy-gemini browser open                  # open Gemini in the dedicated browser to sign in",
        "  agy-gemini config [acp|t3|zed|all]       # ACP client setup snippets",
        "",
        f"Home:     {config.HOME}",
        f"Settings: {config.CONFIG}",
        f"Server:   {config.SERVER_ENV}",
    ])
    return "\n".join(lines)


def _print_unknown_command(cmd: str) -> None:
    print(f"agy-gemini: unknown command {cmd!r}", file=sys.stderr)
    if matches := difflib.get_close_matches(cmd, list(COMMANDS), n=3, cutoff=0.5):
        print(f"Did you mean: {', '.join(matches)}?", file=sys.stderr)
    print("Run 'agy-gemini --help' for a list of commands.", file=sys.stderr)


def _wants_help(cmd: str, rest: list[str]) -> bool:
    if not rest or cmd == "help":
        return False
    if cmd in ("ask", "bridge"):
        for token in rest:
            if token == "--":
                return False
            if token in ("-h", "--help"):
                return True
        return False
    return any(token in ("-h", "--help") for token in rest)


def main(argv: list[str] | None = None) -> int:
    utf8_stdio()
    args = sys.argv[1:] if argv is None else list(argv)
    if not args:
        try:
            tty = sys.stdin.isatty()
        except (OSError, ValueError):
            tty = False
        if tty:
            print(format_overview())
            return 0
        from agy_gemini.runtime import acp
        try:
            acp.serve()
        except KeyboardInterrupt:
            return 130
        return 0

    cmd, rest = args[0], args[1:]
    if cmd in ("-V", "--version"):
        from agy_gemini.cli import commands
        return commands.cmd_version(rest)
    if cmd in ("-h", "--help"):
        print(format_overview())
        return 0
    if cmd == "--acp":
        return _cmd_acp(rest)

    spec = COMMANDS.get(cmd)
    if spec is None:
        _print_unknown_command(cmd)
        return 2
    if _wants_help(cmd, rest):
        print(_resolve_help(spec).rstrip())
        return 0
    try:
        return int(spec.handler(rest))
    except KeyboardInterrupt:
        print()
        return 130


if __name__ == "__main__":
    sys.exit(main())
