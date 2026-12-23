"""Context compaction prompts, summary extraction, and transcript builders.

Follows the proven compaction patterns used by Claude Code, OpenAI Codex CLI,
and OpenCode:
- Notes-to-successor register (concrete repo/task state, not narrative prose).
- `<analysis>` scratchpad block stripped before injection into the next thread.
- Single rolling checkpoint that rewrites prior checkpoints instead of stacking.
- Verbatim user-message preservation in transcript fallback builds.
"""

from __future__ import annotations

import datetime
import re
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agy_gemini.core import config

if TYPE_CHECKING:
    from agy_gemini.runtime.runner import Session, Sink

MAX_CONSECUTIVE_FAILURES = 2
TRANSCRIPT_CHAR_BUDGET = 24_000
MIN_SUMMARY_CHARS = 20
USER_PROMPT_MARKER = "[Current User Request]"
_INJECTED_HISTORY_PREFIXES = (
    "This session is being continued in a fresh Gemini thread.",
    "(Prior turns, oldest first:",
)


def strip_injected_history(text: str) -> str:
    """Remove leading injected rollover context from a saved questions/{qid}.md payload."""
    cleaned = (text or "").strip()
    if not cleaned or not cleaned.startswith(_INJECTED_HISTORY_PREFIXES):
        return cleaned
    sep = f"\n\n{USER_PROMPT_MARKER}\n"
    if sep in cleaned:
        _, tail = cleaned.split(sep, 1)
        return tail.strip()
    if cleaned.endswith(f"\n\n{USER_PROMPT_MARKER}"):
        return ""
    return cleaned


def read_turn_texts(state_dir: Path, qid: str) -> tuple[str, str]:
    """Read saved question/answer files for ``qid``, stripping any injected rollover header."""
    qp, ap = state_dir / "questions" / f"{qid}.md", state_dir / "answers" / f"{qid}.md"
    try:
        q_text = strip_injected_history(qp.read_text(encoding="utf-8", errors="replace")) if qp.is_file() else ""
        a_text = ap.read_text(encoding="utf-8", errors="replace").strip() if ap.is_file() else ""
    except OSError:
        return "", ""
    if q_text and not a_text:
        a_text = "(interrupted before answer)"
    return q_text, a_text


def format_plan_section(plan: list[dict[str, str]]) -> str:
    """Format normalized plan entries into an `[Active Plan]` markdown block."""
    if not plan:
        return ""
    lines = [f"- [{item['status']}] {item['content']}" for item in plan if item.get("content")]
    return ("[Active Plan]\n" + "\n".join(lines)) if lines else ""


class CompactionSink:
    """Quiet sink for internal compaction turns (suppresses noisy tool/answer output)."""

    def supports_compaction_updates(self) -> bool:
        return False

    async def compaction_update(self, compaction_id: str, status: str, *, summary: str = "", error: str = "") -> None:
        return None

    async def progress(self, line: str) -> None:
        return None

    async def update(self, text: str) -> None:
        return None

    async def tool_start(self, rec: dict) -> None:
        return None

    async def tool_progress(self, rec: dict) -> None:
        return None

    async def tool_end(self, rec: dict) -> None:
        return None

    async def answer(self, text: str, chat: str | None) -> None:
        return None

    async def failed(self, code: int, hint: str, stderr_tail: list[str], partial: str) -> None:
        return None

_ANALYSIS_RE = re.compile(r"<analysis\b[^>]*>.*?</analysis>", re.I | re.S)
_SUMMARY_RE = re.compile(r"<summary\b[^>]*>(.*?)</summary>", re.I | re.S)
_SCHEMA_HEADING_RE = re.compile(
    r"(?m)^##\s+(?:Primary Request|Key Technical|Completed Work|Errors|Active Plan|Active Delegates|User Preferences|Immediate Next Action)\b",
    re.I,
)

_SCHEMA_INSTRUCTIONS = """\
Wrap your brief chronological verification scratchpad in <analysis>...</analysis> \
(this will be stripped before injection), then output the final handoff inside \
<summary>...</summary> using ONLY these exact sections:

## Primary Request, User Goals & Stopping Criteria
## Key Technical Concepts & Decisions
## Completed Work, Files & Repo State
## Errors, Fixes & Rejected Approaches
## Active Plan & Remaining Work
## Active Delegates / Thread IDs
## User Preferences, Corrections & Constraints
## Immediate Next Action

Rules:
- Write in terse notes-to-successor format (exact file paths, branch/commit SHAs, command outcomes, concrete constraints).
- If an earlier compaction summary exists in this conversation, REWRITE and merge it into one flat, up-to-date checkpoint (never stack summaries).
- Preserve all user goals, multi-phase instructions, and stopping criteria verbatim or with zero loss of scope.
- Omit any empty section cleanly rather than inventing content.
- Do NOT call file-editing or command-running tools and do NOT continue executing the task.
- Return ONLY the <analysis> and <summary> blocks (via submit_answer if tools are available, or directly in your reply)."""


def build_in_place_prompt(*, focus: str = "") -> str:
    """Build the Tier 1 in-place compaction prompt for a live Gemini conversation."""
    parts = [
        "You are performing a CONTEXT CHECKPOINT COMPACTION for this session so a fresh Gemini thread can resume seamlessly without re-asking questions or redoing completed work.",
        _SCHEMA_INSTRUCTIONS,
    ]
    if (cleaned := (focus or "").strip()):
        parts.append(f"Additional user focus instructions for this compaction:\n{cleaned}")
    return "\n\n".join(parts)


def build_transcript_prompt(
    session: "Session",
    *,
    prior_summary: str,
    plan_block: str,
    qids: list[str],
    focus: str = "",
    budget: int = TRANSCRIPT_CHAR_BUDGET,
) -> str:
    """Build the Tier 2 fresh-thread compaction prompt from persisted disk artifacts."""
    d = Path(session.cwd) / config.STATE_FOLDER
    parts = [
        "You are a context summarization assistant performing a CONTEXT CHECKPOINT COMPACTION from a saved session transcript so a fresh Gemini thread can resume seamlessly.",
        _SCHEMA_INSTRUCTIONS,
    ]
    if (cleaned := (focus or "").strip()):
        parts.append(f"Additional user focus instructions for this compaction:\n{cleaned}")
    if prior_summary:
        parts.append(f"[Previous Compaction Checkpoint — merge and replace]\n{prior_summary}")
    if plan_block:
        parts.append(plan_block)

    # Assemble uncompacted turns newest-first within budget, preserving pinned user prompts generously.
    remaining = max(2000, budget)
    turn_blocks: list[str] = []
    included_qids: set[str] = set()
    uncompacted_set = set(qids)
    pinned_set = set(session.pinned_qids or ())
    omitted_count = 0
    rev_qids = list(reversed(qids))
    for idx, qid in enumerate(rev_qids):
        q_text, a_text = read_turn_texts(d, qid)
        if not q_text and not a_text:
            continue
        q_limit = 6000 if qid in pinned_set else 2000
        if len(q_text) > q_limit:
            q_text = q_text[:q_limit].rstrip() + "... [truncated]"
        if len(a_text) > 2500:
            a_text = a_text[:2500].rstrip() + "... [truncated]"
        block = f"### Turn {qid}\nUser: {q_text}\nAssistant: {a_text}"
        if turn_blocks and len(block) > remaining:
            omitted_count = len(rev_qids) - idx
            break
        if len(block) > remaining:
            block = block[:remaining].rstrip() + "... [truncated]"
        remaining -= len(block) + 2
        turn_blocks.append(block)
        included_qids.add(qid)

    # Preserve pinned human user goals from the uncompacted window if older turns were omitted.
    if omitted_count and session.pinned_qids:
        pin_lines: list[str] = []
        for qid in session.pinned_qids:
            if qid not in uncompacted_set or qid in included_qids:
                continue
            q_text, _ = read_turn_texts(d, qid)
            if not q_text:
                continue
            if len(q_text) > 3000:
                q_text = q_text[:3000].rstrip() + "... [truncated]"
            pin_lines.append(f"- [{qid}] {q_text}")
        if pin_lines:
            parts.append("[Pinned User Goals (from omitted earlier turns)]\n" + "\n".join(pin_lines))

    if turn_blocks:
        header = "[Session Transcript (oldest first)]"
        if omitted_count:
            header += f" ({omitted_count} older turn(s) omitted for length)"
        parts.append(header + "\n\n" + "\n\n".join(reversed(turn_blocks)))

    return "\n\n".join(parts)


def extract_summary(raw_text: str) -> str:
    """Strip <analysis> scratchpad and extract the <summary> body (or schema-verified fallback)."""
    text = (raw_text or "").strip()
    if not text:
        return ""
    stripped = _ANALYSIS_RE.sub("", text).strip()
    m = _SUMMARY_RE.search(stripped)
    if m:
        body = m.group(1).strip()
        return body if len(body) >= MIN_SUMMARY_CHARS else ""
    # Tagless fallback: require at least one expected compaction schema heading so refusals/errors are rejected.
    cleaned = re.sub(r"</?(?:analysis|summary)\b[^>]*>", "", stripped, flags=re.I).strip()
    if len(cleaned) >= MIN_SUMMARY_CHARS and _SCHEMA_HEADING_RE.search(cleaned):
        return cleaned
    return ""


def checkpoint_path(cwd: str, sid: str) -> Path:
    """Return the per-session compaction checkpoint markdown path."""
    return Path(cwd) / config.STATE_FOLDER / "compactions" / f"{sid}.md"


def read_summary(cwd: str, sid: str) -> str:
    """Read the saved compaction checkpoint for ``(cwd, sid)``, or empty string if absent."""
    if not cwd or not sid:
        return ""
    try:
        path = checkpoint_path(cwd, sid)
        return path.read_text(encoding="utf-8", errors="replace").strip() if path.is_file() else ""
    except OSError:
        return ""


def write_summary(session: "Session", summary: str, *, through_qid: str = "") -> Path:
    """Atomically write the compaction checkpoint to disk and update session metadata."""
    path = checkpoint_path(session.cwd, session.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    config.write_private(path, summary.strip() + "\n", fsync=False)
    if through_qid:
        session.compacted_through_qid = through_qid
    session.compacted_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    session.compact_failures = 0
    session.save()
    return path


def record_compact_failure(session: "Session") -> None:
    """Increment ``compact_failures`` and best-effort persist session metadata."""
    session.compact_failures += 1
    try:
        session.save()
    except OSError:
        pass


async def run_compaction(
    session: "Session",
    sink: "Sink",
    *,
    reason: str,
    focus: str = "",
    allow_in_place: bool = True,
    allow_fallback: bool = True,
    force: bool = False,
    window: str = "0",
    timeout: str | None = None,
    defer_housekeeping: bool = False,
    skip_local_health: bool = False,
    recent_keep: int = 3,
    usage_limit_exit: int = 7,
    google_verification_exit: int = 9,
    active_qids_fn: Callable[["Session"], list[str]],
    uncompacted_qids_fn: Callable[..., list[str]],
    activity_offset_fn: Callable[[], int],
    build_argv_fn: Callable[..., list[str]],
    run_turn_fn: Callable[..., Awaitable[tuple[str, int, list[str], str]]],
) -> tuple[str, str]:
    """Orchestrate Tier 1 (in-place) and Tier 2 (fresh auto-chat) compaction.

    Returns ``(outcome, summary)`` where ``outcome`` is one of:
    ``"compacted"``, ``"cancelled"``, ``"skipped"``, or ``"failed"``.
    """
    if not force and not config.auto_compact_enabled():
        return "skipped", ""
    if not force and session.compact_failures >= MAX_CONSECUTIVE_FAILURES:
        return "skipped", ""

    active = active_qids_fn(session)
    through_qid = active[-1] if active else ""
    timeout_s = str(timeout if timeout is not None else (session.timeout if session.timeout is not None else config.TIMEOUT))
    quiet: Any = CompactionSink()
    attempted = False
    compaction_id = ""
    terminal_sent = False

    async def _emit_start() -> None:
        nonlocal compaction_id
        if not compaction_id:
            compaction_id = f"cmp_{uuid.uuid4().hex[:12]}"
            await sink.compaction_update(compaction_id, "in_progress")

    async def _emit_end(status: str, *, summary: str = "", error: str = "") -> None:
        nonlocal terminal_sent
        if compaction_id and not terminal_sent:
            terminal_sent = True
            await sink.compaction_update(compaction_id, status, summary=summary, error=error)

    async def _finalize_attempt(tier: int, status: str, code: int, raw: str) -> tuple[str, str] | None:
        if status == "cancelled":
            await _emit_end("cancelled")
            return "cancelled", ""
        if code in (usage_limit_exit, google_verification_exit):
            err_msg = (
                "Gemini usage limit reached during compaction."
                if code == usage_limit_exit
                else "Google verification required during compaction."
            )
            await _emit_end("failed", error=err_msg)
            return "failed", ""
        if code == 0 and (summary := extract_summary(raw)):
            try:
                write_summary(session, summary, through_qid=through_qid)
            except OSError as exc:
                config.debug(f"compaction write failed sid={session.id} tier={tier} reason={reason}: {exc}")
                record_compact_failure(session)
                await _emit_end("failed", error="Failed to write compaction checkpoint to disk.")
                return "failed", ""
            config.debug(f"compacted sid={session.id} tier={tier} reason={reason} through={through_qid or '-'} chars={len(summary)}")
            await _emit_end("completed", summary=summary)
            return "compacted", summary
        return None

    try:
        # Tier 1: Healthy in-place compaction on the live Gemini conversation.
        if allow_in_place and session.chat and session.chat_account and session.started:
            attempted = True
            await _emit_start()
            in_place_prompt = build_in_place_prompt(focus=focus)
            in_place_argv = build_argv_fn(
                session,
                window,
                timeout_s,
                persistent_chat=True,
                resume=session.chat,
                mode_override=(session.chat_mode or session.mode),
                skip_model=True,
            )
            status, code, _err, raw = await run_turn_fn(
                session,
                in_place_argv,
                activity_offset_fn(),
                in_place_prompt,
                window,
                quiet,
                persistent_chat=True,
                resume=session.chat,
                skip_history=True,
                defer_failure=True,
                defer_housekeeping=defer_housekeeping,
                skip_local_health=skip_local_health,
                internal=True,
            )
            if (result := await _finalize_attempt(1, status, code, raw)) is not None:
                return result
            if not allow_fallback:
                record_compact_failure(session)
                await _emit_end("failed", error="Compaction did not return a valid summary.")
                return "failed", ""

        # Tier 2: Dead-chat / fallback compactor in a fresh auto-chat thread.
        if allow_fallback:
            prior_summary = read_summary(session.cwd, session.id)
            uncomp = uncompacted_qids_fn(session, has_summary=bool(prior_summary))
            min_turns = (
                min(config.compact_min_uncompacted_turns(), recent_keep)
                if prior_summary
                else config.compact_min_uncompacted_turns()
            )
            if (not force and len(uncomp) <= min_turns) or (not uncomp and not prior_summary and not session.plan):
                if attempted:
                    record_compact_failure(session)
                    await _emit_end("failed", error="Compaction did not return a valid summary.")
                    return "failed", ""
                return "skipped", ""
            attempted = True
            await _emit_start()
            c_mode = config.compact_mode()
            c_model = config.compact_model()
            if c_mode == "task" and c_model.lower() == "auto":
                c_model = config.current_default_model(mode="task", account=session.account)
            if not sink.supports_compaction_updates():
                await sink.progress(f"[agy-gemini] compacting prior context in a fresh {c_mode}/{c_model} thread...")
            transcript_prompt = build_transcript_prompt(
                session,
                prior_summary=prior_summary,
                plan_block=format_plan_section(session.plan),
                qids=uncomp,
                focus=focus,
            )
            fallback_argv = build_argv_fn(
                session,
                "0",
                timeout_s,
                persistent_chat=False,
                resume=None,
                mode_override=c_mode,
                model_override=c_model,
            )
            status, code, _err, raw = await run_turn_fn(
                session,
                fallback_argv,
                activity_offset_fn(),
                transcript_prompt,
                "0",
                quiet,
                persistent_chat=False,
                resume=None,
                skip_history=True,
                defer_failure=True,
                defer_housekeeping=defer_housekeeping,
                skip_local_health=skip_local_health,
                internal=True,
            )
            if (result := await _finalize_attempt(2, status, code, raw)) is not None:
                return result

        if attempted:
            record_compact_failure(session)
            await _emit_end("failed", error="Compaction did not return a valid summary.")
            return "failed", ""
        return "skipped", ""
    finally:
        if compaction_id and not terminal_sent:
            terminal_sent = True
            await sink.compaction_update(
                compaction_id,
                "cancelled" if session.cancelled else "failed",
                error="" if session.cancelled else "Compaction interrupted unexpectedly.",
            )
