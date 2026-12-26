"""Shared argparse helpers for ``agy-gemini`` CLI subcommands."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence


def parse_parser(parser: argparse.ArgumentParser, argv: Sequence[str] | None) -> argparse.Namespace | int:
    """Parse ``argv`` with ``parser``, converting ``SystemExit`` into an integer exit code."""
    try:
        return parser.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2


def parse_args(
    prog: str,
    argv: Sequence[str] | None,
    configure: Callable[[argparse.ArgumentParser], object],
    *,
    description: str | None = None,
    add_help: bool = False,
) -> argparse.Namespace | int:
    """Build an ``ArgumentParser``, configure it, and parse ``argv`` without raising ``SystemExit``."""
    parser = argparse.ArgumentParser(prog=prog, description=description, add_help=add_help)
    configure(parser)
    return parse_parser(parser, argv)
