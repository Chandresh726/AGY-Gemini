"""Extensible ACP slash-command registry (prompt-forwarded and zero-AI local commands)."""

from __future__ import annotations

import asyncio
import dataclasses
import re
from collections.abc import Awaitable, Callable
from typing import Any

from agy_gemini.browser import usage

LocalHandler = Callable[[Any, str], Awaitable[str]]

_LEADING_CMD_RE = re.compile(r"^\s*/([a-zA-Z0-9_-]+)(?:\s+(.*))?$", re.S)


@dataclasses.dataclass(frozen=True)
class SlashCommand:
    """An ACP slash command advertised via `available_commands_update`.

    When `handler` is None, the command is forwarded into `runner.run_turn`
    (e.g. `/new`). When `handler` is provided, ACP intercepts the command
    locally without invoking Gemini or consuming an AI turn.
    """

    name: str
    description: str
    handler: LocalHandler | None = None
    input_hint: str | None = None

    def to_acp(self) -> dict[str, Any]:
        entry: dict[str, Any] = {"name": self.name, "description": self.description}
        if self.input_hint:
            entry["input"] = {"hint": self.input_hint}
        return entry


REGISTRY: dict[str, SlashCommand] = {}


def register(cmd: SlashCommand) -> SlashCommand:
    REGISTRY[cmd.name.lower()] = cmd
    return cmd


def available_commands_payload() -> list[dict[str, Any]]:
    return [cmd.to_acp() for cmd in REGISTRY.values()]


def match_local_command(text: str) -> tuple[SlashCommand, str] | None:
    """Return `(command, args)` if `text` invokes a registered local command, else None."""
    m = _LEADING_CMD_RE.match(text or "")
    if not m:
        return None
    name = m.group(1).lower()
    args = (m.group(2) or "").strip()
    cmd = REGISTRY.get(name)
    if cmd is None or cmd.handler is None:
        return None
    return cmd, args


async def _handle_usage(session: Any, args: str) -> str:
    tokens = {tok.lower() for tok in args.split() if tok}
    force_refresh = bool(tokens & {"refresh", "--refresh", "-r", "live", "--live"})
    try:
        snap = await asyncio.to_thread(usage.fetch_usage, force_refresh=force_refresh, ensure_running=True)
    except usage.UsageError as exc:
        return f"**Could not read Gemini usage limits:** {exc}"
    except Exception as exc:
        return f"**Could not read Gemini usage limits:** {type(exc).__name__}: {exc}"
    return usage.format_markdown(snap)


# Built-in slash commands advertised to ACP clients (order preserved in the `/` picker).
register(SlashCommand(
    name="new",
    description="Start a fresh Gemini conversation thread (rolls over context)",
    handler=None,
))
register(SlashCommand(
    name="usage",
    description="Show current Gemini session and weekly usage limits (local, no AI turn)",
    handler=_handle_usage,
    input_hint="[refresh]",
))
