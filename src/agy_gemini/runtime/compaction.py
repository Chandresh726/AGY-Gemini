"""Context compaction prompts, summary extraction, and transcript builders.

Follows the proven compaction patterns used by Claude Code, OpenAI Codex CLI,
and OpenCode:
- Notes-to-successor register (concrete repo/task state, not narrative prose).
- `<analysis>` scratchpad block stripped before injection into the next thread.
- Single rolling checkpoint that rewrites prior checkpoints instead of stacking.
- Verbatim user-message preservation in transcript fallback builds.
"""

from __future__ import annotations

import dataclasses
import datetime
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from agy_gemini.core import config
from agy_gemini.runtime import activity
from agy_gemini.runtime import session as session_mod
from agy_gemini.runtime.session import Session, Sink

MAX_CONSECUTIVE_FAILURES = 2
TRANSCRIPT_CHAR_BUDGET = 24_000
MIN_SUMMARY_CHARS = 20
USER_PROMPT_MARKER = "[Current User Request]"
_INJECTED_HISTORY_PREFIXES = (
    "[System Instructions]",
    "[Client Instructions]",
    "[Attached External MCP Servers]",
    "This session is being continued in a fresh Gemini thread.",
    "(Prior turns, oldest first:",
)
_USER_REQUEST_BLOCK_RE = re.compile(r"(?m)^[ \t]*<user_request\b[^>]*>(.*?)</user_request>[ \t]*$", re.I | re.S)
_PAIRED_XML_TAG_RE = re.compile(r"<(?P<tag>[a-z][a-z0-9_-]*)\b[^>]*>.*?</(?P=tag)>", re.I | re.S)
_LEADING_CLIENT_BLOCK_RE = re.compile(
    r"^\s*<(?P<tag>[a-z][a-z0-9_]*_instructions|runtime_info|pull_request_linking)\b[^>]*>.*?</(?P=tag)>\s*",
    re.I | re.S,
)

# Hybrid context-pressure estimation constants (calibrated to approximate actual Gemini context).
TASK_BASELINE_TOKENS = 30_000
CHAT_BASELINE_TOKENS = 10_000
CHARS_PER_TEXT_TOKEN = 4.0
CHARS_PER_TOOL_TOKEN = 3.5
TOKENS_PER_TOOL_CALL = 1_200
TOKENS_PER_ATTACHMENT = 1_500
NON_MCP_ELAPSED_THRESHOLD_S = 45.0
NON_MCP_TOKENS_PER_SEC = 150.0
NON_MCP_MAX_BONUS_TOKENS = 25_000
SOFT_MIN_TURNS = 2


def baseline_tokens(mode: str) -> int:
    """Return estimated fixed baseline tokens for a fresh Gemini chat in ``mode``."""
    return TASK_BASELINE_TOKENS if (mode or "").strip().lower() == "task" else CHAT_BASELINE_TOKENS


def estimate_turn_tokens(
    *,
    prompt_chars: int,
    answer_chars: int,
    tool_calls: int,
    tool_chars: int,
    elapsed_s: float = 0.0,
    attachments: int = 0,
) -> int:
    """Estimate incremental Gemini context tokens added by one completed turn."""
    text_toks = (max(0, prompt_chars) + max(0, answer_chars)) / CHARS_PER_TEXT_TOKEN
    tc = max(0, tool_calls)
    tool_toks = (max(0, tool_chars) / CHARS_PER_TOOL_TOKEN) + (tc * TOKENS_PER_TOOL_CALL)
    attach_toks = max(0, attachments) * TOKENS_PER_ATTACHMENT
    non_mcp_bonus = 0.0
    if elapsed_s > NON_MCP_ELAPSED_THRESHOLD_S and tc <= 2:
        non_mcp_bonus = min(
            NON_MCP_MAX_BONUS_TOKENS,
            (elapsed_s - NON_MCP_ELAPSED_THRESHOLD_S) * NON_MCP_TOKENS_PER_SEC,
        )
    return int(round(text_toks + tool_toks + attach_toks + non_mcp_bonus))


@dataclasses.dataclass(frozen=True)
class ContextPressure:
    """Multi-signal context pressure snapshot for an active Gemini chat."""

    est_tokens: int
    max_tokens: int
    tool_calls: int
    max_tool_calls: int
    dom_chars: int
    max_dom_chars: int
    turns: int
    soft_ratio: float

    @property
    def ratios(self) -> dict[str, float]:
        out: dict[str, float] = {}
        if self.max_tokens > 0:
            out["tokens"] = self.est_tokens / self.max_tokens
        if self.max_tool_calls > 0:
            out["tool_calls"] = self.tool_calls / self.max_tool_calls
        if self.max_dom_chars > 0:
            out["dom"] = self.dom_chars / self.max_dom_chars
        return out

    @property
    def score(self) -> float:
        r = self.ratios
        return max(r.values()) if r else 0.0

    @property
    def percent(self) -> int:
        return int(round(self.score * 100))

    @property
    def dominant(self) -> str:
        r = self.ratios
        if not r:
            return ""
        return max(r.items(), key=lambda kv: kv[1])[0]

    @property
    def zone(self) -> str:
        s = self.score
        if s >= 1.0:
            return "red"
        if self.soft_ratio > 0 and s >= self.soft_ratio:
            return "yellow"
        return "green"


def compute_pressure(session: Session) -> ContextPressure:
    """Compute the current hybrid ContextPressure snapshot for ``session``."""
    return ContextPressure(
        est_tokens=max(0, int(getattr(session, "chat_est_tokens", 0) or 0)),
        max_tokens=config.compact_max_tokens(),
        tool_calls=max(0, int(getattr(session, "chat_tool_calls", 0) or 0)),
        max_tool_calls=config.compact_max_tool_calls(),
        dom_chars=max(0, int(getattr(session, "chat_dom_chars", 0) or 0)),
        max_dom_chars=config.compact_max_dom_chars(),
        turns=max(0, int(getattr(session, "chat_turns", 0) or 0)),
        soft_ratio=config.compact_soft_ratio(),
    )


def should_auto_compact(
    session: Session,
    *,
    incoming_text: str = "",
    now: float | None = None,
    is_delegate_fn: Callable[[str], bool] | None = None,
) -> tuple[bool, str, ContextPressure]:
    """Evaluate pre-turn hybrid compaction triggers (soft breakpoint vs. hard cap).

    Returns ``(should_trigger, reason, pressure)`` where ``reason`` is e.g.
    ``"hard_tokens"``, ``"soft_tool_calls"``, or ``""``.
    """
    pressure = compute_pressure(session)
    if pressure.turns < 1 or not pressure.dominant:
        return False, "", pressure
    if pressure.score >= 1.0:
        return True, f"hard_{pressure.dominant}", pressure
    if pressure.soft_ratio > 0 and pressure.score >= pressure.soft_ratio and pressure.turns >= SOFT_MIN_TURNS:
        delegate_check = is_delegate_fn or session_mod.is_delegate_callback
        if delegate_check(incoming_text):
            return False, "", pressure
        plan = getattr(session, "plan", None) or ()
        plan_idle = not any(isinstance(item, dict) and item.get("status") == "in_progress" for item in plan)
        idle_min = config.compact_idle_minutes()
        last_ts = float(getattr(session, "last_turn_ts", 0.0) or 0.0)
        now_ts = time.time() if now is None else now
        idle_gap = idle_min > 0 and last_ts > 0 and (now_ts - last_ts) >= (idle_min * 60.0)
        if plan_idle or idle_gap:
            return True, f"soft_{pressure.dominant}", pressure
    return False, "", pressure


def _fmt_compact_num(val: int) -> str:
    if val >= 1_000_000:
        return f"{val / 1_000_000:.1f}M"
    if val >= 1_000:
        return f"{round(val / 1_000)}k"
    return str(val)


def format_pressure_log(pressure: ContextPressure) -> str:
    """Format a compact key=value pressure snapshot for debug logs."""
    return (
        f"pressure={pressure.percent}%({pressure.dominant or '-'}) "
        f"tok={pressure.est_tokens}/{pressure.max_tokens} "
        f"tools={pressure.tool_calls}/{pressure.max_tool_calls} "
        f"dom={pressure.dom_chars}/{pressure.max_dom_chars} "
        f"turns={pressure.turns}"
    )


def format_pressure_line(pressure: ContextPressure) -> str:
    """Format a concise human-readable pressure summary for ``/status`` and notices."""
    parts: list[str] = []
    if pressure.max_tokens > 0:
        parts.append(f"`{_fmt_compact_num(pressure.est_tokens)}/{_fmt_compact_num(pressure.max_tokens)}` tok")
    else:
        parts.append(f"`{_fmt_compact_num(pressure.est_tokens)}` tok")
    if pressure.max_tool_calls > 0:
        parts.append(f"`{pressure.tool_calls}/{pressure.max_tool_calls}` tools")
    else:
        parts.append(f"`{pressure.tool_calls}` tools")
    if pressure.max_dom_chars > 0:
        parts.append(f"`{_fmt_compact_num(pressure.dom_chars)}/{_fmt_compact_num(pressure.max_dom_chars)}` DOM")
    elif pressure.dom_chars > 0:
        parts.append(f"`{_fmt_compact_num(pressure.dom_chars)}` DOM")
    parts.append(f"`{pressure.turns}` turns")
    soft_note = f", soft `{int(round(pressure.soft_ratio * 100))}%`" if pressure.soft_ratio > 0 else ""
    return f"`{pressure.percent}%` ({pressure.zone}{soft_note}) — " + " | ".join(parts)


def split_client_instructions(text: str) -> tuple[str, str]:
    """Extract inline ACP client instruction blocks from a user prompt.

    Supports both ``<user_request>...</user_request>`` wrapped prompts (with surrounding
    client instruction blocks) and leading XML instruction blocks (e.g.
    ``<*_instructions>``, ``<runtime_info>``, ``<pull_request_linking>``).
    Returns ``(client_instructions, user_text)``; returns ``("", text)`` when absent.
    """
    raw = (text or "").strip()
    if not raw:
        return "", ""
    m = _USER_REQUEST_BLOCK_RE.search(raw)
    if m:
        before = raw[:m.start()].strip()
        inner = m.group(1).strip()
        after = raw[m.end():].strip()
        wrapper = "\n\n".join(part for part in (before, after) if part)
        if wrapper and _PAIRED_XML_TAG_RE.search(wrapper):
            return wrapper, inner or raw
    blocks: list[str] = []
    rest = raw
    while (lm := _LEADING_CLIENT_BLOCK_RE.match(rest)):
        blocks.append(lm.group(0).strip())
        rest = rest[lm.end():]
    if blocks:
        return "\n\n".join(blocks), rest.strip() or raw
    return "", raw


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
        if q_text:
            _, q_text = split_client_instructions(q_text)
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

    async def usage_update(self, pressure: ContextPressure) -> None:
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
_RENDERED_SCHEMA_HEADING_RE = re.compile(
    r"(?m)^[ \t]*(?:#{1,3}[ \t]+)?(?:\*\*)?(?P<title>"
    r"Primary Request,[ \t]*User Goals[ \t]*(?:&|and)[ \t]*Stopping Criteria"
    r"|Key Technical Concepts[ \t]*(?:&|and)[ \t]*Decisions"
    r"|Completed Work,[ \t]*Files[ \t]*(?:&|and)[ \t]*Repo State"
    r"|Errors,[ \t]*Fixes[ \t]*(?:&|and)[ \t]*Rejected Approaches"
    r"|Active Plan[ \t]*(?:&|and)[ \t]*Remaining Work"
    r"|Active Delegates[ \t]*/[ \t]*Thread IDs"
    r"|User Preferences,[ \t]*Corrections[ \t]*(?:&|and)[ \t]*Constraints"
    r"|Immediate Next Action"
    r")(?:\*\*)?[ \t]*$",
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
    session: Session,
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


def _canonical_heading_key(title: str) -> str:
    return re.sub(r"[ \t]+", " ", title.strip().casefold()).replace(" and ", " & ")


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
    # Tagless fallback: require at least one Markdown `## ` schema heading, or >=2 distinct
    # rendered DOM headings (Gemini Web strips `<summary>` tags and `## ` prefixes in innerText).
    cleaned = re.sub(r"</?(?:analysis|summary)\b[^>]*>", "", stripped, flags=re.I).strip()
    md_match = _SCHEMA_HEADING_RE.search(cleaned)
    rendered = list(_RENDERED_SCHEMA_HEADING_RE.finditer(cleaned))
    distinct = {_canonical_heading_key(match.group("title")) for match in rendered}
    if len(distinct) >= 2 and (md_match is None or rendered[0].start() < md_match.start()):
        sliced = cleaned[rendered[0].start():].strip()
        normalized = _RENDERED_SCHEMA_HEADING_RE.sub(lambda match: f"## {match.group('title')}", sliced)
        body_without_headings = _RENDERED_SCHEMA_HEADING_RE.sub("", normalized).strip()
        if len(body_without_headings) >= MIN_SUMMARY_CHARS:
            return normalized
    if md_match:
        body = cleaned[md_match.start():].strip()
        body_without_headings = re.sub(r"(?m)^##[^\n]*$", "", body).strip()
        if len(body_without_headings) >= MIN_SUMMARY_CHARS:
            return body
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


def write_summary(session: Session, summary: str, *, through_qid: str = "") -> Path:
    """Atomically write the compaction checkpoint to disk and update session metadata."""
    path = checkpoint_path(session.cwd, session.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    config.write_private(path, summary.strip() + "\n", fsync=False)
    if through_qid:
        session.compacted_through_qid = through_qid
    session.compacted_at = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
    session.compact_failures = 0
    session.save()
    return path


def record_compact_failure(session: Session) -> None:
    """Increment ``compact_failures`` and best-effort persist session metadata."""
    session.compact_failures += 1
    try:
        session.save()
    except OSError:
        pass


async def run_compaction(
    session: Session,
    sink: Sink,
    *,
    reason: str,
    focus: str = "",
    allow_in_place: bool = True,
    allow_fallback: bool = True,
    force: bool = False,
    pre_pressure: ContextPressure | None = None,
    window: str = "0",
    timeout: str | None = None,
    defer_housekeeping: bool = False,
    skip_local_health: bool = False,
    recent_keep: int = session_mod.COMPACTED_RECENT_KEEP,
    usage_limit_exit: int = session_mod.USAGE_LIMIT_EXIT,
    google_verification_exit: int = session_mod.GOOGLE_VERIFICATION_EXIT,
    active_qids_fn: Callable[[Session], list[str]] | None = None,
    uncompacted_qids_fn: Callable[..., list[str]] | None = None,
    activity_offset_fn: Callable[[], int] | None = None,
    build_argv_fn: Callable[..., list[str]] | None = None,
    run_turn_fn: Callable[..., Awaitable[tuple[str, int, list[str], str]]] | None = None,
) -> tuple[str, str]:
    """Orchestrate Tier 1 (in-place) and Tier 2 (fresh auto-chat) compaction.

    Returns ``(outcome, summary)`` where ``outcome`` is one of:
    ``"compacted"``, ``"cancelled"``, ``"skipped"``, or ``"failed"``.
    """
    if not force and not config.auto_compact_enabled():
        return "skipped", ""
    if not force and session.compact_failures >= MAX_CONSECUTIVE_FAILURES:
        return "skipped", ""

    get_active_qids = active_qids_fn or session_mod.active_qids
    get_uncompacted_qids = uncompacted_qids_fn or session_mod.uncompacted_qids
    get_activity_offset = activity_offset_fn or activity.activity_offset
    if build_argv_fn is None or run_turn_fn is None:
        from agy_gemini.runtime import runner

        if build_argv_fn is None:
            build_argv_fn = runner._build_bridge_argv
        if run_turn_fn is None:
            run_turn_fn = runner._run

    active = get_active_qids(session)
    through_qid = active[-1] if active else ""
    pre_pressure = pre_pressure if pre_pressure is not None else compute_pressure(session)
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
            config.debug(
                f"compacted sid={session.id} tier={tier} reason={reason} "
                f"through={through_qid or '-'} chars={len(summary)} {format_pressure_log(pre_pressure)}"
            )
            await _emit_end("completed", summary=summary)
            return "compacted", summary
        return None

    try:
        from agy_gemini.core import accounts as _accounts

        t1_failed_acct_id = ""
        # Tier 1: Healthy in-place compaction on the live Gemini conversation.
        if allow_in_place and session.chat and session.chat_account and session.started:
            attempted = True
            await _emit_start()
            t1_acct_id = str(session.chat_account_id or "").strip().lower()
            t1_acct_email = str(session.chat_account or "").strip()
            if _accounts.is_multi_account() and not t1_acct_id and t1_acct_email:
                matched = _accounts.find_account(t1_acct_email)
                if matched is not None:
                    t1_acct_id = matched.id
            in_place_prompt = build_in_place_prompt(focus=focus)
            t1_argv_kw: dict = {
                "persistent_chat": True,
                "resume": session.chat,
                "mode_override": (session.chat_mode or session.mode),
                "skip_model": True,
            }
            if t1_acct_id:
                t1_argv_kw["account_id"] = t1_acct_id
                t1_argv_kw["account_email"] = t1_acct_email
            in_place_argv = build_argv_fn(session, window, timeout_s, **t1_argv_kw)
            t1_run_kw: dict = {
                "persistent_chat": True,
                "resume": session.chat,
                "skip_history": True,
                "defer_failure": True,
                "defer_housekeeping": defer_housekeeping,
                "skip_local_health": skip_local_health,
                "internal": True,
            }
            if t1_acct_id:
                t1_run_kw["account_id"] = t1_acct_id
            status, code, _err, raw = await run_turn_fn(
                session,
                in_place_argv,
                get_activity_offset(),
                in_place_prompt,
                window,
                quiet,
                **t1_run_kw,
            )
            if (
                status != "cancelled"
                and code in (usage_limit_exit, google_verification_exit)
                and allow_fallback
                and _accounts.is_multi_account()
                and t1_acct_id
            ):
                from agy_gemini.runtime import pool as _pool
                from agy_gemini.runtime import runner as _runner

                reset_until = _runner._parse_reset_until(_err) if code == usage_limit_exit else None
                _pool.mark_account_cooldown(
                    t1_acct_id,
                    reason="usage_limit" if code == usage_limit_exit else "verification",
                    until=reset_until,
                    model=session.model if code == usage_limit_exit else "",
                )
                t1_failed_acct_id = t1_acct_id
            else:
                if (result := await _finalize_attempt(1, status, code, raw)) is not None:
                    return result
                if not allow_fallback:
                    record_compact_failure(session)
                    await _emit_end("failed", error="Compaction did not return a valid summary.")
                    return "failed", ""

        # Tier 2: Dead-chat / fallback compactor in a fresh auto-chat thread.
        if allow_fallback:
            prior_summary = read_summary(session.cwd, session.id)
            uncomp = get_uncompacted_qids(session, has_summary=bool(prior_summary))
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
            c_acct_id, c_acct_email = "", ""
            if _accounts.is_multi_account():
                from agy_gemini.runtime import pool as _pool

                chosen = _pool.select_account(
                    mode=c_mode,
                    model=c_model,
                    exclude_ids={t1_failed_acct_id} if t1_failed_acct_id else None,
                    explicit_account=session.account or "",
                    use_account_limits=True,
                    exclude_run_key=session.run_key or "",
                )
                if chosen is not None:
                    c_acct_id, c_acct_email = chosen.id, chosen.email
                else:
                    # Do not fall back to the default/primary account when no enabled account is eligible.
                    await _emit_end("failed", error="No healthy fallback account available for compaction.")
                    return "failed", ""
            argv_kwargs: dict = {
                "persistent_chat": False,
                "resume": None,
                "mode_override": c_mode,
                "model_override": c_model,
            }
            if c_acct_id:
                argv_kwargs["account_id"] = c_acct_id
                argv_kwargs["account_email"] = c_acct_email
            fallback_argv = build_argv_fn(session, "0", timeout_s, **argv_kwargs)
            run_kwargs: dict = {
                "persistent_chat": False,
                "resume": None,
                "skip_history": True,
                "defer_failure": True,
                "defer_housekeeping": defer_housekeeping,
                "skip_local_health": skip_local_health,
                "internal": True,
            }
            if c_acct_id:
                run_kwargs["account_id"] = c_acct_id
            status, code, _err, raw = await run_turn_fn(
                session,
                fallback_argv,
                get_activity_offset(),
                transcript_prompt,
                "0",
                quiet,
                **run_kwargs,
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
