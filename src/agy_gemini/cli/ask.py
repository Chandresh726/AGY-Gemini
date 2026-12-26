"""Interactive terminal sink and ``agy-gemini ask`` command."""

from __future__ import annotations

import argparse
import os
import sys

from agy_gemini.cli._args import parse_parser
from agy_gemini.core import config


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


def cmd_ask(argv: list[str]) -> int:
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
    args = parse_parser(p, argv)
    if isinstance(args, int):
        return args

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
            id="agyg-" + uuid.uuid4().hex[:12],
            cwd=cwd,
            mode=req_mode,
            model=args.model or config.current_default_model(mode=req_mode, account=args.account),
            started=False,
            account=args.account,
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
