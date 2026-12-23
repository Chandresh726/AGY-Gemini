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
from pathlib import Path
from typing import TYPE_CHECKING

from agy_gemini.core import config

if TYPE_CHECKING:
    from agy_gemini.runtime.runner import Session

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

    # Assemble uncompacted turns newest-first within budget, preserving user prompts generously.
    remaining = max(2000, budget)
    turn_blocks: list[str] = []
    included_qids: set[str] = set()
    uncompacted_set = set(qids)
    omitted_count = 0
    rev_qids = list(reversed(qids))
    for idx, qid in enumerate(rev_qids):
        qp = d / "questions" / f"{qid}.md"
        ap = d / "answers" / f"{qid}.md"
        try:
            q_text = strip_injected_history(qp.read_text(encoding="utf-8", errors="replace")) if qp.is_file() else ""
            a_text = ap.read_text(encoding="utf-8", errors="replace").strip() if ap.is_file() else ""
        except OSError:
            q_text = a_text = ""
        if not q_text and not a_text:
            continue
        if q_text and not a_text:
            a_text = "(interrupted before answer)"
        if len(q_text) > 2000:
            q_text = q_text[:2000].rstrip() + "... [truncated]"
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
            qp = d / "questions" / f"{qid}.md"
            try:
                q_text = strip_injected_history(qp.read_text(encoding="utf-8", errors="replace")) if qp.is_file() else ""
            except OSError:
                q_text = ""
            if not q_text:
                continue
            if len(q_text) > 1000:
                q_text = q_text[:1000].rstrip() + "... [truncated]"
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


def write_summary(session: "Session", summary: str, *, through_qid: str = "") -> Path:
    """Atomically write the compaction checkpoint to disk and update session metadata."""
    from agy_gemini.runtime import runner

    path = runner.compaction_path(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    config.write_private(path, summary.strip() + "\n", fsync=False)
    if through_qid:
        session.compacted_through_qid = through_qid
    session.compacted_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    session.compact_failures = 0
    session.save()
    return path
