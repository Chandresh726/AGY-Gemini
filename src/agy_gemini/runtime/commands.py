"""Extensible ACP slash-command registry (prompt-forwarded and zero-AI local commands)."""

from __future__ import annotations

import asyncio
import dataclasses
import re
from collections.abc import Awaitable, Callable
from typing import Any

from agy_gemini.browser import usage
from agy_gemini.core import accounts, config
from agy_gemini.runtime import chats, skills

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


def available_commands_payload(
    cwd: str | None = None,
    *,
    native_skills: bool = False,
    sandbox: bool = False,
) -> list[dict[str, Any]]:
    entries = [cmd.to_acp() for cmd in REGISTRY.values()]
    builtin_names = set(REGISTRY.keys())
    for sk in skills.discover_skills(cwd):
        if not sk.user_invocable or sk.name.lower() in builtin_names:
            continue
        if native_skills:
            entry: dict[str, Any] = {
                "type": "skill",
                "name": sk.name,
                "description": sk.description,
                "path": skills.display_path(sk, sandbox=sandbox),
            }
        else:
            entry = {
                "name": sk.name,
                "description": sk.description,
            }
        if sk.argument_hint:
            entry["input"] = {"hint": sk.argument_hint}
        entries.append(entry)
    return entries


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
    raw_tokens = [tok for tok in args.split() if tok]
    refresh_flags = {"refresh", "--refresh", "-r", "live", "--live"}
    force_refresh = any(tok.lower() in refresh_flags for tok in raw_tokens)
    acct_tokens = [tok for tok in raw_tokens if tok.lower() not in refresh_flags]
    if acct_tokens:
        target = acct_tokens[0]
        ctx = accounts.find_account(target)
        if ctx is None:
            return f"**Unknown account:** `{target}`"
        try:
            snap = await asyncio.to_thread(
                usage.fetch_usage,
                force_refresh=force_refresh,
                ensure_running=force_refresh,
                allow_stale=not force_refresh,
                smart_launch=True,
                acct=ctx,
            )
        except usage.UsageError as exc:
            return f"**Could not read Gemini usage limits for `{ctx.id}`:** {exc}"
        except Exception as exc:
            return f"**Could not read Gemini usage limits for `{ctx.id}`:** {type(exc).__name__}: {exc}"
        return usage.format_markdown(snap)

    if accounts.is_multi_account():
        try:
            results = await asyncio.to_thread(
                usage.fetch_all_usage,
                force_refresh=force_refresh,
                ensure_running=force_refresh,
                allow_stale=not force_refresh,
                smart_launch=True,
            )
        except Exception as exc:
            return f"**Could not read Gemini usage limits:** {type(exc).__name__}: {exc}"
        return usage.format_markdown_multi(results)

    try:
        snap = await asyncio.to_thread(usage.fetch_usage, force_refresh=force_refresh, ensure_running=True)
    except usage.UsageError as exc:
        return f"**Could not read Gemini usage limits:** {exc}"
    except Exception as exc:
        return f"**Could not read Gemini usage limits:** {type(exc).__name__}: {exc}"
    return usage.format_markdown(snap)


async def _handle_status(session: Any, _args: str) -> str:
    from agy_gemini.runtime import runner

    if session.id and runner.Session.exists(session.id):
        fresh = runner.Session.load(session.id, session.cwd)
        session.chat = fresh.chat
        session.chat_account = fresh.chat_account
        session.chat_account_id = fresh.chat_account_id
        session.chat_turns = fresh.chat_turns
        session.chat_est_tokens = fresh.chat_est_tokens
        session.chat_tool_calls = fresh.chat_tool_calls
        session.chat_dom_chars = fresh.chat_dom_chars
        session.last_turn_ts = fresh.last_turn_ts
        session.chat_mode = fresh.chat_mode
        session.model = fresh.model
        session.compacted_at = fresh.compacted_at
        session.compacted_through_qid = fresh.compacted_through_qid
    turns_str = str(session.chat_turns)
    ttl = config.chat_ttl_hours()
    ttl_str = f"{ttl:g}h" if ttl > 0 else "disabled"
    pending = chats.pending_count()
    failed = chats.failed_count()
    settings = config.server_settings()
    port = settings["PORT"]
    local_url = f"http://127.0.0.1:{port}/health"
    mcp_ok = await asyncio.to_thread(config.http_health_ok, local_url, 1.5, expect_app="agy-gemini")
    from agy_gemini.runtime import compaction

    pressure = compaction.compute_pressure(session)
    pressure_str = compaction.format_pressure_line(pressure)
    compact_ckpt = (
        f"`{session.compacted_at}` (through `{session.compacted_through_qid or '-'}`)"
        if session.compacted_at and compaction.read_summary(session.cwd, session.id)
        else "`none`"
    )
    lines = [
        "**AGY-Gemini Session Status**",
        f"- **Session:** `{session.id}`",
        f"- **Model:** `{session.model}`",
        f"- **Turns:** {turns_str}",
        f"- **Context pressure:** {pressure_str}",
        f"- **Gemini chat:** {session.chat or '(none — fresh chat on next turn)'}",
    ]
    if accounts.is_multi_account() or getattr(session, "chat_account_id", ""):
        from agy_gemini.runtime import pool

        aid = getattr(session, "chat_account_id", "") or "auto"
        email = getattr(session, "chat_account", "") or ""
        acct_str = f"`{aid}` ({email})" if email else f"`{aid}`"
        enabled_n = len(accounts.enabled_accounts())
        lines.append(f"- **Account:** {acct_str} | pool `{enabled_n}` enabled | strategy `{pool.effective_strategy()}`")
    lines.extend([
        f"- **Compaction:** auto `{'on' if config.auto_compact_enabled() else 'off'}` | fallback `{config.compact_mode()}/{config.compact_model()}` | checkpoint {compact_ckpt}",
        f"- **Chat cleanup:** auto-delete `{'on' if config.auto_delete_chats_enabled() else 'off'}` | TTL `{ttl_str}` | queued `{pending}` | failed `{failed}`",
        f"- **Permissions:** `{'approval-required' if config.require_permission_enabled() else 'auto'}` (`AGY_GEMINI_REQUIRE_PERMISSION`)",
        f"- **MCP server:** `{'healthy' if mcp_ok else 'unreachable'}` (`127.0.0.1:{port}`)",
    ])
    return "\n".join(lines)


# Built-in slash commands advertised to ACP clients (order preserved in the `/` picker).
register(SlashCommand(
    name="new",
    description="Start a fresh Gemini conversation thread with a clean slate (clears context)",
    handler=None,
))
register(SlashCommand(
    name="compact",
    description="Compact conversation context into a checkpoint and roll over to a fresh Gemini thread",
    handler=None,
    input_hint="[optional focus]",
))
register(SlashCommand(
    name="usage",
    description="Show current Gemini session and weekly usage limits (local, no AI turn)",
    handler=_handle_usage,
    input_hint="[account] [refresh]",
))
register(SlashCommand(
    name="status",
    description="Show session model, context pressure, turn count, Gemini chat URL, chat cleanup queue, and MCP server health (local, no AI turn)",
    handler=_handle_status,
))
