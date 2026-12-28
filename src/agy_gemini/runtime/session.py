"""Session state, persistence, exit codes, qid slicing, and rollover history notes."""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from agy_gemini.core import config

if TYPE_CHECKING:
    from agy_gemini.runtime import compaction

USAGE_LIMIT_EXIT = 7
GOOGLE_VERIFICATION_EXIT = 9
CHAT_BUSY_EXIT = 10
GOOGLE_VERIFICATION_HINT = (
    "Google requires browser verification. Run `agy-gemini browser open` on the bridge machine, "
    "complete verification in Chrome, then retry."
)
EXIT_HINTS = {
    1: "timeout, browser or account error",
    3: "Gemini reported no tools in this chat after a retry (connector off, tool-call limit, or server restarted)",
    4: "no live session (--queue-only)",
    5: "plan or mode not available for this account",
    6: "connector missing in this account",
    USAGE_LIMIT_EXIT: "Gemini usage limit reached.",
    8: "MCP server or tunnel is down",
    GOOGLE_VERIFICATION_EXIT: GOOGLE_VERIFICATION_HINT,
    CHAT_BUSY_EXIT: "The saved Gemini conversation is still responding. Try again once it finishes.",
}
SAVED = (
    "cwd", "mode", "model", "thought_level", "started", "chat", "chat_account", "chat_account_id", "chat_mode",
    "qids", "pinned_qids", "plan", "chat_turns", "chat_est_tokens", "chat_tool_calls",
    "chat_dom_chars", "last_turn_ts", "prior_chats", "title",
    "reset_through_qid", "compacted_through_qid", "compacted_at", "compact_failures",
    "last_turn_cancelled",
    "system_prompt", "client_instructions",
)
HISTORY_KEEP = 6
COMPACTED_RECENT_KEEP = 3
MAX_SAVED_QIDS = 200
MAX_PINNED_QIDS = 4
_NEW_CMD_PREFIX_RE = re.compile(r"^(?P<prefix>\s*)/new(?:\s+|$)", re.I)
_COMPACT_CMD_PREFIX_RE = re.compile(r"^\s*/compact(?:\s+(?P<focus>.*))?$", re.I | re.S)
_DELEGATE_CALLBACK_RE = re.compile(
    r"^\s*(?:Delegated task\s+[\"']|Subagent\s+[\"']|<delegate_result>|\[delegate\b)",
    re.I,
)


def valid_sid(sid) -> bool:
    return isinstance(sid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sid) is not None


def normalize_plan_entries(raw: object) -> list[dict[str, str]]:
    """Normalize update_plan entries to {content, status, priority} dicts."""
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict) or not item.get("content"):
            continue
        status = str(item.get("status") or "pending").lower()
        if status not in ("pending", "in_progress", "completed"):
            status = "pending"
        priority = str(item.get("priority") or "medium").lower()
        if priority not in ("high", "medium", "low"):
            priority = "medium"
        out.append({"content": str(item["content"]), "status": status, "priority": priority})
    return out


def is_delegate_callback(text: str) -> bool:
    """Return True when a prompt looks like an automated subagent/delegate completion callback."""
    return bool(_DELEGATE_CALLBACK_RE.match(text or ""))


def compaction_path(session: Session) -> Path:
    """Return the per-session compaction checkpoint markdown path."""
    from agy_gemini.runtime import compaction

    return compaction.checkpoint_path(session.cwd, session.id)


def read_compaction_summary(session: Session) -> str:
    """Read the saved compaction checkpoint for ``session``, or empty string if absent."""
    from agy_gemini.runtime import compaction

    return compaction.read_summary(session.cwd, session.id)


def _slice_after_qid(qids: list[str], marker: str) -> list[str]:
    cleaned = (marker or "").strip()
    if cleaned and cleaned in qids:
        idx = len(qids) - 1 - qids[::-1].index(cleaned)
        return qids[idx + 1:]
    return qids


def active_qids(session: Session) -> list[str]:
    """Return session qids recorded after the latest /new cutoff (if any)."""
    return _slice_after_qid(list(session.qids or []), session.reset_through_qid)


def uncompacted_qids(session: Session, *, has_summary: bool | None = None) -> list[str]:
    """Return active session qids recorded after ``session.compacted_through_qid``."""
    qids = active_qids(session)
    if has_summary is False:
        return qids
    return _slice_after_qid(qids, session.compacted_through_qid)


def record_pinned_qid(session: Session, qid: str, prompt_text: str) -> None:
    """Pin non-delegate human prompts (first goal + most recent human prompts)."""
    if not qid or is_delegate_callback(prompt_text):
        return
    pinned = [q for q in (session.pinned_qids or []) if q]
    if qid in pinned:
        return
    if not pinned:
        session.pinned_qids = [qid]
        return
    # Always preserve the first human prompt plus the most recent (MAX_PINNED_QIDS - 1) human prompts.
    first = pinned[0]
    tail = [q for q in pinned[1:] if q != first] + [qid]
    session.pinned_qids = [first] + tail[-(MAX_PINNED_QIDS - 1):]


def record_turn_qid(session: Session, run_qids: list[str], text: str) -> None:
    if not run_qids:
        return
    last_qid = run_qids[-1]
    if last_qid not in (session.qids or []):
        session.qids = ((session.qids or []) + [last_qid])[-MAX_SAVED_QIDS:]
    record_pinned_qid(session, last_qid, text)


def reset_session_context(session: Session, *, persist: bool = False) -> None:
    """Clear conversation, plan, and compaction state for a clean-slate /new reset."""
    session.chat = session.chat_account = None
    session.chat_account_id = ""
    session.chat_mode = ""
    session.chat_turns = 0
    session.chat_est_tokens = 0
    session.chat_tool_calls = 0
    session.chat_dom_chars = 0
    session.last_turn_ts = 0.0
    session.plan = []
    session.pinned_qids = []
    if session.qids:
        session.reset_through_qid = session.qids[-1]
    session.compacted_through_qid = ""
    session.compacted_at = ""
    session.compact_failures = 0
    session.last_turn_cancelled = False
    try:
        compaction_path(session).unlink(missing_ok=True)
    except OSError:
        pass
    if persist:
        session.save()


def extract_new_chat_command(text: str) -> tuple[bool, str]:
    m = _NEW_CMD_PREFIX_RE.match(text or "")
    return (True, (m.group("prefix") + (text or "")[m.end():]).strip()) if m else (False, text)


def extract_compact_command(text: str) -> tuple[bool, str]:
    m = _COMPACT_CMD_PREFIX_RE.match(text or "")
    return (True, (m.group("focus") or "").strip()) if m else (False, text)


def strip_progress(line: str) -> tuple[bool, str]:
    if line.startswith("[progress] "):
        return True, line[len("[progress] "):].replace("\\n", "\n")
    return False, line


@dataclass
class Session:
    """Persistent conversation state plus runtime handles for an active turn."""

    id: str
    cwd: str
    model: str = ""
    mode: str = ""
    thought_level: str = ""
    started: bool = False
    chat: str | None = None
    qids: list[str] = field(default_factory=list)
    pinned_qids: list[str] = field(default_factory=list)
    plan: list[dict[str, str]] = field(default_factory=list)
    task: bool | None = None
    window: str | None = None
    timeout: str | None = None
    account: str | None = None
    chat_account: str | None = None
    chat_account_id: str = ""
    chat_mode: str = ""
    chat_turns: int = 0
    chat_est_tokens: int = 0
    chat_tool_calls: int = 0
    chat_dom_chars: int = 0
    last_turn_ts: float = 0.0
    prior_chats: list[str] = field(default_factory=list)
    title: str = ""
    reset_through_qid: str = ""
    compacted_through_qid: str = ""
    compacted_at: str = ""
    compact_failures: int = 0
    last_turn_cancelled: bool = False
    system_prompt: str = ""
    client_instructions: str = ""
    client_kind: str = "generic"
    mcp_servers: list[dict] = field(default_factory=list)
    proc: asyncio.subprocess.Process | None = field(default=None, init=False, repr=False)
    cancelled: bool = field(default=False, init=False)
    _stop_sent: bool = field(default=False, init=False, repr=False)
    _active_account_id: str = field(default="", init=False, repr=False)
    _stop_thread: threading.Thread | None = field(default=None, init=False, repr=False)
    _stop_abort: threading.Event | None = field(default=None, init=False, repr=False)
    run_key: str = field(default="", init=False)

    def __post_init__(self) -> None:
        if not valid_sid(self.id):
            raise ValueError(f"invalid session id: {self.id!r}")
        self.cwd = self.cwd or os.getcwd()
        if self.mode:
            self.mode = config.valid_mode(self.mode, self.account)
            self.task = self.mode == "task"
        elif self.task is not None:
            self.task = bool(self.task)
            self.mode = "task" if self.task else "chat"
        else:
            self.mode = config.current_default_mode(self.account)
            self.task = self.mode == "task"
        if self.model:
            self.model = config.normalize_model_id(self.model, self.account)
        else:
            self.model = config.current_default_model(mode=self.mode, account=self.account)
        self.thought_level = (
            config.valid_thought_level(self.thought_level, self.account)
            if self.thought_level
            else config.current_default_thought_level(self.account)
        )
        self.qids = list(self.qids or [])
        self.pinned_qids = [str(q) for q in (self.pinned_qids or []) if q]
        self.plan = normalize_plan_entries(self.plan)
        self.chat_account_id = str(self.chat_account_id or "").strip().lower()
        self.chat_mode = str(self.chat_mode or "").strip().lower()
        if self.chat_mode not in ("chat", "task"):
            self.chat_mode = self.mode if self.chat else ""
        self.chat_turns = max(0, int(self.chat_turns or 0))
        self.chat_est_tokens = max(0, int(self.chat_est_tokens or 0))
        self.chat_tool_calls = max(0, int(self.chat_tool_calls or 0))
        self.chat_dom_chars = max(0, int(self.chat_dom_chars or 0))
        self.last_turn_ts = max(0.0, float(self.last_turn_ts or 0.0))
        self.prior_chats = list(self.prior_chats or [])
        self.title = str(self.title or "")
        self.reset_through_qid = str(self.reset_through_qid or "")
        self.compacted_through_qid = str(self.compacted_through_qid or "")
        self.compacted_at = str(self.compacted_at or "")
        self.compact_failures = max(0, int(self.compact_failures or 0))
        self.system_prompt = str(self.system_prompt or "")
        self.client_instructions = str(self.client_instructions or "")
        self.client_kind = str(self.client_kind or "generic")
        self.mcp_servers = list(self.mcp_servers or [])

    def save(self) -> None:
        config.write_private(
            config.SESS_DIR / f"{self.id}.json",
            json.dumps({k: getattr(self, k) for k in SAVED}),
            fsync=False,
        )

    @classmethod
    def exists(cls, sid: str) -> bool:
        return valid_sid(sid) and (config.SESS_DIR / f"{sid}.json").exists()

    @classmethod
    def load(cls, sid: str, cwd: str | None = None) -> Session:
        if not valid_sid(sid):
            raise ValueError(f"invalid session id: {sid!r}")
        data = config.read_json(config.SESS_DIR / f"{sid}.json", None)
        if not isinstance(data, dict):
            mode = config.current_default_mode()
            data = {"cwd": cwd, "mode": mode, "model": config.current_default_model(mode=mode), "started": True}
        mode = str(data.get("mode") or "").strip().lower() or ("task" if "mode" not in data else "")
        return cls(
            id=sid,
            cwd=cwd or data.get("cwd") or os.getcwd(),
            mode=mode,
            model=data.get("model") or "",
            thought_level=str(data.get("thought_level") or ""),
            started=bool(data.get("started", False)),
            chat=data.get("chat"),
            chat_account=data.get("chat_account"),
            chat_account_id=str(data.get("chat_account_id") or ""),
            chat_mode=str(data.get("chat_mode") or ""),
            qids=data.get("qids") or [],
            pinned_qids=data.get("pinned_qids") or [],
            plan=data.get("plan") or [],
            chat_turns=int(data.get("chat_turns") or 0),
            chat_est_tokens=int(data.get("chat_est_tokens") or 0),
            chat_tool_calls=int(data.get("chat_tool_calls") or 0),
            chat_dom_chars=int(data.get("chat_dom_chars") or 0),
            last_turn_ts=float(data.get("last_turn_ts") or 0.0),
            prior_chats=list(data.get("prior_chats") or []),
            title=str(data.get("title") or ""),
            reset_through_qid=str(data.get("reset_through_qid") or ""),
            compacted_through_qid=str(data.get("compacted_through_qid") or ""),
            compacted_at=str(data.get("compacted_at") or ""),
            compact_failures=int(data.get("compact_failures") or 0),
            last_turn_cancelled=bool(data.get("last_turn_cancelled", False)),
            system_prompt=str(data.get("system_prompt") or ""),
            client_instructions=str(data.get("client_instructions") or ""),
        )


def load_session(sid: str, cwd: str | None = None) -> Session:
    return Session.load(sid, cwd)


def save_session(session: Session) -> None:
    session.save()


class Sink:
    async def progress(self, line: str) -> None: ...
    async def update(self, text: str) -> None: ...
    async def tool_start(self, rec: dict) -> None: ...
    async def tool_progress(self, rec: dict) -> None: ...
    async def tool_end(self, rec: dict) -> None: ...
    async def answer(self, text: str, chat: str | None) -> None: ...
    async def failed(self, code: int, hint: str, stderr_tail: list[str], partial: str) -> None: ...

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

    async def usage_update(self, pressure: compaction.ContextPressure) -> None:
        return None


def history_note(session: Session) -> str:
    from agy_gemini.runtime import compaction

    summary = compaction.read_summary(session.cwd, session.id)
    plan_block = compaction.format_plan_section(session.plan)
    uncompacted = uncompacted_qids(session, has_summary=bool(summary))
    keep_n = COMPACTED_RECENT_KEEP if summary else HISTORY_KEEP
    recent_qids = uncompacted[-keep_n:] if keep_n > 0 else []
    if not summary and not plan_block and not recent_qids and not session.pinned_qids:
        return ""

    d = Path(session.cwd) / config.STATE_FOLDER
    shown = (config.to_model_path(str(d)) or str(d)).replace("\\", "/").rstrip("/")
    budget = config.history_chars()
    fallback_body = lambda qs: f"(Prior turns, oldest first: {', '.join(f'{shown}/questions/{q}.md + {shown}/answers/{q}.md' for q in qs)}. Use read_file if you need context.)"  # noqa: E731
    if budget <= 0 and not summary and not plan_block:
        return f"{fallback_body(recent_qids or active_qids(session)[-HISTORY_KEEP:])}\n\n{compaction.USER_PROMPT_MARKER}\n"

    sections: list[str] = [
        "This session is being continued in a fresh Gemini thread. "
        "Resume seamlessly from the context below without restarting completed work."
    ]
    if summary:
        sections.append(f"[Compacted Session Context]\n{summary}")
    if plan_block:
        sections.append(plan_block)

    # Pin human user goals that are not already covered by the compaction checkpoint or recent slice.
    recent_set = set(recent_qids)
    uncompacted_set = set(uncompacted)
    pinned_candidates = [
        q for q in (session.pinned_qids or [])
        if q not in recent_set and (not summary or q in uncompacted_set)
    ]
    if pinned_candidates and budget > 0:
        pin_lines: list[str] = []
        pin_budget = min(1500, max(400, budget // 3))
        for qid in pinned_candidates:
            q_text, _ = compaction.read_turn_texts(d, qid)
            if not q_text:
                continue
            if len(q_text) > 500:
                q_text = q_text[:500].rstrip() + f"... (full: {shown}/questions/{qid}.md)"
            line = f"- [{qid}] {q_text}"
            if pin_lines and len(line) > pin_budget:
                break
            pin_lines.append(line)
            pin_budget -= len(line) + 1
        if pin_lines:
            sections.append("[Pinned User Instructions]\n" + "\n".join(pin_lines))

    if recent_qids and budget > 0:
        entries, omitted, remaining = [], [], budget
        per_q, per_a = min(800, max(200, budget // 4)), min(2000, max(300, budget // 2))
        for qid in reversed(recent_qids):
            q_text, a_text = compaction.read_turn_texts(d, qid)
            if not q_text and not a_text:
                continue
            if len(q_text) > per_q:
                q_text = q_text[:per_q].rstrip() + f"... (full: {shown}/questions/{qid}.md)"
            if len(a_text) > per_a:
                a_text = a_text[:per_a].rstrip() + f"... (full: {shown}/answers/{qid}.md)"
            block = f"[{qid}] Q: {q_text}\nA: {a_text}"
            if remaining <= 0 or (entries and len(block) > remaining):
                omitted.append(qid)
                continue
            if len(block) > remaining:
                block = block[:remaining].rstrip() + f"... (full: {shown}/answers/{qid}.md)"
            remaining -= len(block) + 2
            entries.append(block)
        if entries:
            extra = f"; earlier turns omitted, read if needed: {', '.join(f'{shown}/questions/{q}.md+{shown}/answers/{q}.md' for q in reversed(omitted))}" if omitted else ""
            sections.append(f"Prior turns in this session (oldest first{extra}):\n" + "\n\n".join(reversed(entries)))
        elif not summary and not plan_block:
            return f"{fallback_body(recent_qids)}\n\n{compaction.USER_PROMPT_MARKER}\n"
    elif recent_qids and budget <= 0:
        sections.append(fallback_body(recent_qids))

    if len(sections) == 1:
        return ""
    return "\n\n".join(sections) + f"\n\n{compaction.USER_PROMPT_MARKER}\n"
