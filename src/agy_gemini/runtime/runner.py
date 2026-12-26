"""Turn runner shared by the ACP agent and the terminal CLI."""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from agy_gemini.browser import chrome
from agy_gemini.core import config, winplat
from agy_gemini.runtime import chats, compaction, skills

USAGE_LIMIT_EXIT = 7
GOOGLE_VERIFICATION_EXIT = 9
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
}
SAVED = (
    "cwd", "mode", "model", "thought_level", "started", "chat", "chat_account", "chat_mode",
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
ABS_PATH = re.compile(r"(?<![\w.~-])(/[\w.@+-]+(?:/[\w.@+-]+)*)")
INBOX_TOOLS = ("submit_answer", "report_progress")
_NEW_CMD_PREFIX_RE = re.compile(r"^(?P<prefix>\s*)/new(?:\s+|$)", re.I)
_COMPACT_CMD_PREFIX_RE = re.compile(r"^\s*/compact(?:\s+(?P<focus>.*))?$", re.I | re.S)
_DELEGATE_CALLBACK_RE = re.compile(
    r"^\s*(?:Delegated task\s+[\"']|Subagent\s+[\"']|<delegate_result>|\[delegate\b)",
    re.I,
)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
_BACKGROUND_TASKS: set[asyncio.Task] = set()
under = config.is_under


def _spawn_bg(coro) -> None:
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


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


def compaction_path(session: "Session") -> Path:
    """Return the per-session compaction checkpoint markdown path."""
    return compaction.checkpoint_path(session.cwd, session.id)


def read_compaction_summary(session: "Session") -> str:
    """Read the saved compaction checkpoint for ``session``, or empty string if absent."""
    return compaction.read_summary(session.cwd, session.id)


def _slice_after_qid(qids: list[str], marker: str) -> list[str]:
    cleaned = (marker or "").strip()
    if cleaned and cleaned in qids:
        idx = len(qids) - 1 - qids[::-1].index(cleaned)
        return qids[idx + 1:]
    return qids


def active_qids(session: "Session") -> list[str]:
    """Return session qids recorded after the latest /new cutoff (if any)."""
    return _slice_after_qid(list(session.qids or []), session.reset_through_qid)


def uncompacted_qids(session: "Session", *, has_summary: bool | None = None) -> list[str]:
    """Return active session qids recorded after ``session.compacted_through_qid``."""
    qids = active_qids(session)
    if has_summary is False:
        return qids
    return _slice_after_qid(qids, session.compacted_through_qid)


def record_pinned_qid(session: "Session", qid: str, prompt_text: str) -> None:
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


def reset_session_context(session: "Session", *, persist: bool = False) -> None:
    """Clear conversation, plan, and compaction state for a clean-slate /new reset."""
    session.chat = session.chat_account = None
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
        config.write_private(config.SESS_DIR / f"{self.id}.json", json.dumps({k: getattr(self, k) for k in SAVED}), fsync=False)

    @classmethod
    def exists(cls, sid: str) -> bool:
        return valid_sid(sid) and (config.SESS_DIR / f"{sid}.json").exists()

    @classmethod
    def load(cls, sid: str, cwd: str | None = None) -> "Session":
        if not valid_sid(sid):
            raise ValueError(f"invalid session id: {sid!r}")
        data = config.read_json(config.SESS_DIR / f"{sid}.json", None)
        if not isinstance(data, dict):
            mode = config.current_default_mode()
            data = {"cwd": cwd, "mode": mode, "model": config.current_default_model(mode=mode), "started": True}
        mode = str(data.get("mode") or "").strip().lower() or ("task" if "mode" not in data else "")
        return cls(
            id=sid, cwd=cwd or data.get("cwd") or os.getcwd(),
            mode=mode,
            model=data.get("model") or "",
            thought_level=str(data.get("thought_level") or ""),
            started=bool(data.get("started", False)), chat=data.get("chat"),
            chat_account=data.get("chat_account"),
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


def strip_progress(line: str) -> tuple[bool, str]:
    if line.startswith("[progress] "):
        return True, line[len("[progress] "):].replace("\\n", "\n")
    return False, line


def close_tab(
    session: Session,
    *,
    target_id: str | None = None,
    chat_url: str | None = None,
    cancelled: bool | None = None,
    close_target_only: bool = False,
) -> None:
    tid = config.active_tab_for_run(session.run_key or "") if target_id is None else target_id
    url = session.chat if chat_url is None else chat_url
    is_cancelled = session.cancelled if cancelled is None else cancelled
    try:
        if is_cancelled and not session._stop_sent:
            session._stop_sent = True
            if (stopped := chrome.stop_chat_tabs(url, target_id=tid)):
                config.debug(f"clicked Stop on {stopped} tab(s) for {session.id}")
        if close_target_only:
            if tid and chrome.close_cdp_target(tid):
                config.debug(f"closed cancelled tab target {tid} for {session.id}")
        elif (count := chrome.close_chat_tabs(url)):
            config.debug(f"closed {count} tab(s) for {url}")
        elif is_cancelled and tid:
            if chrome.close_cdp_target(tid):
                config.debug(f"closed cancelled tab target {tid} for {session.id}")
    except (OSError, ValueError) as e:
        config.debug(f"close tab via CDP: {e}")
    try:
        chrome.release_warm_tab(owner=session.run_key or "")
    except Exception as e:
        config.debug(f"release warm tab: {e}")


def prune_idle_browser() -> bool:
    try:
        with config.file_lock(config.CACHE_DIR / "browser-tabs.lock"):
            if active_runs():
                return False
            with config.file_lock(config.CACHE_DIR / "browser-probe.lock", blocking=False):
                try:
                    from agy_gemini.browser import usage

                    usage.refresh_usage_if_stale()
                except Exception as e:
                    config.debug(f"pre-prune usage refresh skipped: {e}")
                chrome.prune_idle_tabs()
                verify_flag = config.CACHE_DIR / "verify-visible.flag"
                if verify_flag.exists() and config.headless_browser_enabled():
                    is_headless = chrome.running_headless()
                    if is_headless is False:
                        cooldown = config.verify_visible_cooldown_seconds()
                        try:
                            flag_ts = float(verify_flag.read_text(encoding="utf-8").strip())
                        except (OSError, ValueError):
                            flag_ts = 0.0
                        if cooldown > 0 and flag_ts > 0 and (time.time() - flag_ts) < cooldown:
                            return True
                        chrome.stop_browser()
                    elif is_headless is None:
                        chrome.clear_stale_pid()
                    verify_flag.unlink(missing_ok=True)
            return True
    except (OSError, TimeoutError):
        return False


def evidence_paths(rec: dict) -> list[str]:
    a = rec.get("args") or {}
    raw = [v for k in ("path", "cwd", "project") if isinstance(v := a.get(k), str) and v]
    if isinstance(a.get("paths"), list):
        raw += [p for p in a["paths"] if isinstance(p, str) and p]
    if isinstance(a.get("edits"), list):
        raw += [e["path"] for e in a["edits"] if isinstance(e, dict) and isinstance(e.get("path"), str) and e["path"]]
    if isinstance(a.get("command"), str):
        raw += ABS_PATH.findall(a["command"])
    out: list[str] = []
    for item in raw:
        try:
            out.append(os.path.normpath(config.to_host_path(item)))
        except (OSError, ValueError):
            continue
    return out


def active_runs() -> dict[str, str]:
    runs: dict[str, str] = {}
    try:
        entries = list(config.ACTIVE_DIR.glob("*"))
    except OSError:
        return runs
    for f in entries:
        try:
            pid = int(f.name.split("-", 1)[0])
            if not winplat.pid_alive(pid):
                raise ProcessLookupError(pid)
            runs[f.name] = os.path.normpath(f.read_text(encoding="utf-8").strip())
        except (ValueError, OSError, ProcessLookupError):
            f.unlink(missing_ok=True)
    return runs


def belongs_to(rec: dict, me: str, my_cwd: str, runs: dict[str, str] | None = None, *, sid: str = "") -> bool:
    if (rec_sid := str(rec.get("sid") or "").strip()):
        my_sid = (sid or "").strip() or (me.split("-", 1)[1] if "-" in me else "")
        return bool(my_sid) and rec_sid == my_sid
    runs = dict(runs) if runs is not None else active_runs()
    runs.setdefault(me, os.path.normpath(my_cwd))
    best_len, best_keys = -1, set()
    for path in evidence_paths(rec):
        for key, cwd in runs.items():
            if under(path, cwd):
                if len(cwd) > best_len:
                    best_len, best_keys = len(cwd), {key}
                elif len(cwd) == best_len:
                    best_keys.add(key)
    return (len(best_keys) == 1 and me in best_keys) if best_keys else (len(runs) == 1)


def is_plumbing(rec: dict) -> bool:
    return rec.get("tool") in INBOX_TOOLS


LIVE_USAGE_MIN_INTERVAL_S = 1.5


def _build_live_pressure(live_usage: dict[str, int], stats: dict[str, int]) -> compaction.ContextPressure:
    """Compute an ephemeral in-flight ContextPressure snapshot without mutating session state."""
    turn_tc = max(0, int(stats.get("tool_calls", 0) or 0))
    turn_chars = max(0, int(stats.get("tool_chars", 0) or 0))
    delta_tokens = compaction.estimate_turn_tokens(
        prompt_chars=live_usage["prompt_chars"],
        answer_chars=0,
        tool_calls=turn_tc,
        tool_chars=turn_chars,
        elapsed_s=0.0,
        attachments=live_usage["attachments"],
    )
    return compaction.ContextPressure(
        est_tokens=live_usage["base_tokens"] + delta_tokens,
        max_tokens=config.compact_max_tokens(),
        tool_calls=live_usage["base_tool_calls"] + turn_tc,
        max_tool_calls=config.compact_max_tool_calls(),
        dom_chars=live_usage["base_dom_chars"],
        max_dom_chars=config.compact_max_dom_chars(),
        turns=live_usage["turns"],
        max_turns=config.max_turns_per_chat(),
        soft_ratio=config.compact_soft_ratio(),
    )


async def tail_activity(
    session: Session,
    start: int,
    stop: asyncio.Event,
    sink: Sink,
    *,
    stats: dict[str, int] | None = None,
    live_usage: dict[str, int] | None = None,
    live_usage_interval: float = LIVE_USAGE_MIN_INTERVAL_S,
) -> None:
    pos, shown, me, cwd, log_path = start, set(), session.run_key, session.cwd, config.activity_path()
    cached_runs: dict[str, str] | None = None
    cached_runs_ts = 0.0
    last_live_usage_ts = 0.0
    usage_dirty = False

    def _get_runs() -> dict[str, str]:
        nonlocal cached_runs, cached_runs_ts
        now = time.monotonic()
        if cached_runs is None or now - cached_runs_ts >= 1.0:
            cached_runs = active_runs()
            cached_runs_ts = now
        return cached_runs

    if live_usage is not None and stats is not None:
        await sink.usage_update(_build_live_pressure(live_usage, stats))
        last_live_usage_ts = time.monotonic()

    while True:
        try:
            size = log_path.stat().st_size if log_path.exists() else 0
            if size < pos:
                pos = 0
            if size > pos:
                with open(log_path, "rb") as f:
                    f.seek(pos)
                    chunk = f.read()
                cut = chunk.rfind(b"\n") + 1
                pos += cut
                for line in chunk[:cut].splitlines():
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    phase, rid = rec.get("phase"), rec.get("id")
                    if phase == "start":
                        if rec.get("tool") == "report_progress":
                            batch_runs = _get_runs()
                            args = rec.get("args") or {}
                            proj_arg = str(args.get("project") or "").strip()
                            has_sid = bool(str(rec.get("sid") or "").strip())
                            if (belongs_to(rec, me, cwd, runs=batch_runs, sid=session.id)
                                    or (not has_sid and proj_arg in ("", ".") and len(batch_runs) <= 1)):
                                if (msg := str(args.get("message") or "").strip()):
                                    await sink.update(msg)
                            continue
                        if is_plumbing(rec):
                            continue
                        batch_runs = _get_runs()
                        if belongs_to(rec, me, cwd, runs=batch_runs, sid=session.id):
                            if rec.get("tool") == "update_plan":
                                entries = normalize_plan_entries((rec.get("args") or {}).get("entries"))
                                if entries:
                                    session.plan = entries
                            shown.add(rid)
                            if stats is not None:
                                stats["tool_calls"] = stats.get("tool_calls", 0) + 1
                                raw_ac = rec.get("args_chars")
                                ac = (
                                    int(raw_ac)
                                    if isinstance(raw_ac, int) and not isinstance(raw_ac, bool) and raw_ac >= 0
                                    else len(json.dumps(rec.get("args") or {}, ensure_ascii=False))
                                )
                                stats["tool_chars"] = stats.get("tool_chars", 0) + ac
                                usage_dirty = True
                            await sink.tool_start(rec)
                    elif phase == "progress" and rid in shown:
                        await sink.tool_progress(rec)
                    elif phase == "end" and rid in shown:
                        if stats is not None:
                            raw_rc = rec.get("result_chars")
                            rc = (
                                int(raw_rc)
                                if isinstance(raw_rc, int) and not isinstance(raw_rc, bool) and raw_rc >= 0
                                else len(str(rec.get("preview") or ""))
                            )
                            stats["tool_chars"] = stats.get("tool_chars", 0) + rc
                            usage_dirty = True
                        await sink.tool_end(rec)
        except (FileNotFoundError, OSError):
            pass
        if stop.is_set():
            return
        if (
            usage_dirty
            and live_usage is not None
            and stats is not None
            and (time.monotonic() - last_live_usage_ts) >= max(0.0, live_usage_interval)
        ):
            await sink.usage_update(_build_live_pressure(live_usage, stats))
            last_live_usage_ts = time.monotonic()
            usage_dirty = False
        try:
            await asyncio.wait_for(stop.wait(), 0.15)
        except asyncio.TimeoutError:
            pass


def cancel(session: Session) -> None:
    session.cancelled = True
    if session.id:
        config.mark_session_cancelled(session.id)
    if session.proc and session.proc.returncode is None:
        tid = config.active_tab_for_run(session.run_key or "")
        chat_url = session.chat
        if (tid or chat_url) and not session._stop_sent:
            session._stop_sent = True
            abort = threading.Event()
            session._stop_abort = abort
            t = threading.Thread(
                target=chrome.stop_chat_tabs,
                kwargs={"chat_url": chat_url, "target_id": tid, "abort": abort},
                daemon=True,
            )
            session._stop_thread = t
            t.start()
        try:
            winplat.kill_tree(session.proc.pid)
        except OSError:
            pass


def extract_new_chat_command(text: str) -> tuple[bool, str]:
    m = _NEW_CMD_PREFIX_RE.match(text or "")
    return (True, (m.group("prefix") + (text or "")[m.end():]).strip()) if m else (False, text)


def extract_compact_command(text: str) -> tuple[bool, str]:
    m = _COMPACT_CMD_PREFIX_RE.match(text or "")
    return (True, (m.group("focus") or "").strip()) if m else (False, text)


def _archive_chat(session: Session, url: str | None) -> None:
    if url and chrome.conversation_id(url) and url not in session.prior_chats:
        session.prior_chats = (session.prior_chats + [url])[-10:]
    if url and config.auto_delete_chats_enabled():
        try:
            chats.enqueue_chat(url, account=session.chat_account or session.account or "", reason="rollover")
        except OSError:
            pass


def _rollover_chat(session: Session, url: str | None, *, started: bool | None = None) -> None:
    """Archive the current Gemini chat and reset chat-specific fields before starting a fresh thread."""
    if url:
        _archive_chat(session, url)
    session.chat = session.chat_account = None
    session.chat_mode, session.chat_turns = "", 0
    session.chat_est_tokens = 0
    session.chat_tool_calls = 0
    session.chat_dom_chars = 0
    session.last_turn_cancelled = False
    if started is not None:
        session.started = started
    session.save()


def _record_turn_qid(session: Session, run_qids: list[str], text: str) -> None:
    if not run_qids:
        return
    last_qid = run_qids[-1]
    if last_qid not in (session.qids or []):
        session.qids = ((session.qids or []) + [last_qid])[-MAX_SAVED_QIDS:]
    record_pinned_qid(session, last_qid, text)


def _build_bridge_argv(
    session: Session,
    window: str,
    timeout: str,
    *,
    persistent_chat: bool,
    resume: str | None,
    mode_override: str | None = None,
    model_override: str | None = None,
    skip_model: bool = False,
) -> list[str]:
    mode = "task" if (mode_override or session.mode) == "task" else "chat"
    model = model_override or session.model
    argv = [*config.BRIDGE_CMD, "-C", session.cwd]
    if not skip_model and model:
        argv.extend(["--model", model])
    argv.extend(["--mode", mode])
    if session.id:
        argv.extend(["--session-id", session.id])
    if persistent_chat:
        argv.append("--persistent-chat")
    if mode == "task":
        argv.append("--task")
    elif not skip_model and not model_override and session.thought_level and config.model_supports_thought_level(mode, model, session.account):
        argv.extend(["--thought-level", session.thought_level])
    argv.extend(["--window", window, "--timeout", timeout])
    if resume:
        argv.extend(["--resume-chat", resume, "--account", session.chat_account])
        if session.last_turn_cancelled:
            argv.append("--stop-if-busy")
    elif session.account:
        argv.extend(["--account", session.account])
    if not resume and (not session.started or window == "0" or (not session.chat and bool(session.compacted_at))):
        argv.append("--new")
    return argv


def _activity_offset() -> int:
    try:
        return config.activity_path().stat().st_size
    except OSError:
        return 0


async def compact_session(
    session: Session,
    sink: Sink,
    *,
    reason: str,
    focus: str = "",
    allow_in_place: bool = True,
    allow_fallback: bool = True,
    force: bool = False,
    pre_pressure: compaction.ContextPressure | None = None,
    window: str = "0",
    timeout: str | None = None,
    defer_housekeeping: bool = False,
    skip_local_health: bool = False,
) -> tuple[str, str]:
    """Run Tier 1 (in-place) and/or Tier 2 (auto-chat transcript) compaction."""
    return await compaction.run_compaction(
        session,
        sink,
        reason=reason,
        focus=focus,
        allow_in_place=allow_in_place,
        allow_fallback=allow_fallback,
        force=force,
        pre_pressure=pre_pressure,
        window=window,
        timeout=timeout,
        defer_housekeeping=defer_housekeeping,
        skip_local_health=skip_local_health,
        recent_keep=COMPACTED_RECENT_KEEP,
        usage_limit_exit=USAGE_LIMIT_EXIT,
        google_verification_exit=GOOGLE_VERIFICATION_EXIT,
        active_qids_fn=active_qids,
        uncompacted_qids_fn=uncompacted_qids,
        activity_offset_fn=_activity_offset,
        build_argv_fn=_build_bridge_argv,
        run_turn_fn=_run,
    )


async def _post_turn_housekeeping(session: Session, *, cancelled: bool, account: str | None) -> None:
    try:
        idle = await asyncio.to_thread(prune_idle_browser)
        if idle and not cancelled and config.warm_tab_enabled():
            await asyncio.to_thread(chrome.prewarm_tab, account=account)
        if idle:
            await asyncio.to_thread(chats.prune_empty_sessions)
        if config.auto_delete_chats_enabled():
            await asyncio.to_thread(chats.enqueue_stale_sessions)
            if idle and chats.pending_count() > 0 and await asyncio.to_thread(chats.can_auto_drain):
                await asyncio.to_thread(chats.spawn_drain_background)
    except Exception as exc:
        config.debug(f"post-turn housekeeping: {exc}")


async def _acquire_concurrency_slot(session: Session, marker: Path, sink: Sink) -> bool:
    limit = config.max_concurrent_turns()
    notified = False
    while True:
        if session.cancelled:
            return False
        active_count = 0
        with config.file_lock(config.CACHE_DIR / "browser-tabs.lock"):
            if limit <= 0:
                config.write_private(marker, session.cwd, fsync=False)
                return True
            others = {k: v for k, v in active_runs().items() if k != session.run_key}
            active_count = len(others)
            if active_count < limit:
                config.write_private(marker, session.cwd, fsync=False)
                return True
        if not notified:
            await sink.progress(f"[agy-gemini] waiting for a free slot ({active_count}/{limit} active turns)...")
            notified = True
        await asyncio.sleep(1.0)


async def run_turn(
    session: Session, text: str, sink: Sink, *,
    persistent_chat: bool = False, defer_housekeeping: bool = False, skip_local_health: bool = False,
) -> str:
    window = "0" if persistent_chat else (str(session.window) if session.window is not None else config.WINDOW)
    timeout = str(session.timeout) if session.timeout is not None else config.TIMEOUT
    forced_compact, compact_focus = extract_compact_command(text)
    forced_new, text = (False, text) if forced_compact else extract_new_chat_command(text)
    if forced_new:
        _archive_chat(session, session.chat)
        reset_session_context(session, persist=True)
        await sink.usage_update(compaction.compute_pressure(session))
        await sink.progress("[agy-gemini] starting a fresh Gemini thread (/new)")
    resume = session.chat if persistent_chat and session.started and session.chat_account else None
    mode_mismatch = bool(persistent_chat and resume and session.chat_mode and session.chat_mode != session.mode)

    session.run_key = f"{os.getpid()}-{session.id}"
    session.cancelled = False
    session._stop_sent = False
    session._stop_thread = None
    if session._stop_abort is not None:
        session._stop_abort.set()
        session._stop_abort = None
    if session.id:
        config.clear_session_cancelled(session.id)
    marker = config.ACTIVE_DIR / session.run_key
    if not await _acquire_concurrency_slot(session, marker, sink):
        return "cancelled"
    async def _compact(
        reason: str,
        *,
        focus: str = "",
        allow_in_place: bool = True,
        force: bool = False,
        pre_pressure: compaction.ContextPressure | None = None,
    ) -> tuple[str, str]:
        return await compact_session(
            session, sink, reason=reason, focus=focus,
            allow_in_place=allow_in_place, allow_fallback=True, force=force,
            pre_pressure=pre_pressure,
            window=window, timeout=timeout, defer_housekeeping=defer_housekeeping,
            skip_local_health=skip_local_health,
        )

    try:
        if forced_compact:
            if not session.chat and not active_qids(session) and not read_compaction_summary(session) and not session.plan:
                await sink.answer("Nothing to compact yet — this session has no conversation history.", None)
                return "end_turn"
            if not sink.supports_compaction_updates():
                await sink.progress("[agy-gemini] compacting thread context (/compact)...")
            outcome, summary = await _compact("manual", focus=compact_focus, force=True)
            if outcome == "cancelled":
                return "cancelled"
            if outcome == "compacted":
                _rollover_chat(session, session.chat, started=True)
                await sink.usage_update(compaction.compute_pressure(session))
                if sink.supports_compaction_updates():
                    await sink.answer("Context compacted. Your next turn will start in a fresh Gemini thread with this checkpoint.", None)
                else:
                    await sink.answer(
                        f"**Context compacted.** Your next turn will start in a fresh Gemini thread with this checkpoint.\n\n{summary}",
                        None,
                    )
                return "end_turn"
            await sink.answer("Could not compact context right now — keeping your current Gemini thread intact.", None)
            return "end_turn"
        if mode_mismatch:
            old_mode = session.chat_mode
            if config.auto_compact_enabled():
                if not sink.supports_compaction_updates():
                    await sink.progress(f"[agy-gemini] switching Gemini mode ({old_mode} -> {session.mode}); compacting context before rolling over...")
                outcome, _ = await _compact("mode_switch")
                if outcome == "cancelled":
                    return "cancelled"
            else:
                await sink.progress(f"[agy-gemini] switching Gemini mode ({old_mode} -> {session.mode}); rolling over to a fresh thread")
            _rollover_chat(session, resume)
            await sink.usage_update(compaction.compute_pressure(session))
            resume = None
        elif persistent_chat and resume:
            should_trigger, trigger_reason, pressure = compaction.should_auto_compact(
                session, incoming_text=text, is_delegate_fn=is_delegate_callback,
            )
            can_compact = config.auto_compact_enabled() and session.compact_failures < compaction.MAX_CONSECUTIVE_FAILURES
            if should_trigger and can_compact:
                if not sink.supports_compaction_updates():
                    await sink.progress(
                        f"[agy-gemini] context pressure at {pressure.percent}% ({trigger_reason}); "
                        "compacting context before rolling over..."
                    )
                outcome, _ = await _compact(trigger_reason)
                if outcome == "cancelled":
                    return "cancelled"
                if outcome == "compacted" or trigger_reason.startswith("hard_"):
                    _rollover_chat(session, resume)
                    await sink.usage_update(compaction.compute_pressure(session))
                    resume = None
            elif should_trigger and trigger_reason.startswith("hard_"):
                config.debug(
                    f"rollover sid={session.id} reason={trigger_reason} {compaction.format_pressure_log(pressure)}"
                )
                await sink.progress(
                    f"[agy-gemini] rolling over to a fresh Gemini thread ({trigger_reason}, pressure {pressure.percent}%)"
                )
                _rollover_chat(session, resume)
                await sink.usage_update(compaction.compute_pressure(session))
                resume = None
        elif persistent_chat and session.started and not resume and not forced_new:
            outcome, _ = await _compact("missing_chat_fallback", allow_in_place=False)
            if outcome == "cancelled":
                return "cancelled"

        if session.cancelled:
            return "cancelled"
        argv = _build_bridge_argv(session, window, timeout, persistent_chat=persistent_chat, resume=resume)
        start = _activity_offset()
        status, code, err_tail, answer = await _run(
            session, argv, start, text, window, sink, persistent_chat=persistent_chat, resume=resume,
            skip_history=forced_new, defer_failure=bool(persistent_chat and resume),
            defer_housekeeping=defer_housekeeping, skip_local_health=skip_local_health)
        if status != "cancelled" and code in (1, 3) and persistent_chat and resume:
            pre_pressure = compaction.compute_pressure(session)
            _rollover_chat(session, resume)
            await sink.usage_update(compaction.compute_pressure(session))
            await sink.progress("[agy-gemini] saved Gemini chat could not be resumed; rolling over to a fresh thread")
            outcome, _ = await _compact("resume_failed", allow_in_place=False, pre_pressure=pre_pressure)
            if outcome == "cancelled":
                return "cancelled"
            retry_start = _activity_offset()
            retry_argv = _build_bridge_argv(session, window, timeout, persistent_chat=True, resume=None)
            status, *_ = await _run(
                session, retry_argv, retry_start, text, window, sink, persistent_chat=True, resume=None,
                skip_history=False, defer_failure=False, defer_housekeeping=defer_housekeeping, skip_local_health=skip_local_health)
            return status
        if status != "cancelled" and code != 0 and persistent_chat and resume:
            await sink.failed(code, EXIT_HINTS.get(code, "error"), err_tail, answer)
        return status
    finally:
        marker.unlink(missing_ok=True)
        config.unregister_active_tab(session.run_key)
        if window == "0" or session.cancelled:
            coro = _post_turn_housekeeping(session, cancelled=session.cancelled, account=session.chat_account or session.account)
            _spawn_bg(coro) if defer_housekeeping else await coro


def _external_mcp_server_names(session: Session) -> list[str]:
    """Return sorted external (deferred) MCP server names attached to ``session``."""
    servers = session.mcp_servers or []
    if not servers:
        return []
    from agy_gemini.mcp import client_proxy

    raw_direct = config.effective_setting("PROXY_DIRECT_SERVERS", "auto")[0]
    mode, direct_names = client_proxy.parse_direct_servers(raw_direct)
    if mode == "all":
        return []
    ck = str(session.client_kind or "").strip()
    client_kinds = {ck} if ck else set()
    seen: set[str] = set()
    names: list[str] = []
    for entry in servers:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        low = name.lower()
        if low in seen:
            continue
        if client_proxy.is_direct_server(name, mode=mode, direct_names=direct_names, client_kinds=client_kinds):
            continue
        seen.add(low)
        names.append(name)
    return sorted(names, key=str.lower)


async def _run(session: Session, argv: list[str], start: int, text: str, window: str, sink: Sink, *,
               persistent_chat: bool, resume: str | None, skip_history: bool = False,
               defer_failure: bool = False, defer_housekeeping: bool = False, skip_local_health: bool = False,
               internal: bool = False) -> tuple[str, int, list[str], str]:
    if session.cancelled:
        return "cancelled", 0, [], ""
    t0 = time.monotonic()
    flags = (winplat.CREATE_NO_WINDOW | winplat.CREATE_NEW_PROCESS_GROUP) if winplat.IS_WINDOWS else 0
    child_env = {**config.child_env(), "AGY_GEMINI_RUN_KEY": session.run_key,
                 **({"AGY_GEMINI_SESSION_ID": session.id} if session.id else {}),
                 **({"AGY_GEMINI_SKIP_LOCAL_HEALTH": "1"} if skip_local_health else {}),
                 **({"AGY_GEMINI_INTERNAL_COMPACT": "1"} if internal else {})}
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        limit=1024 * 1024, cwd=session.cwd, env=child_env, creationflags=flags)
    if session._stop_abort is not None:
        session._stop_abort.set()
        session._stop_abort = None
    session.proc, session._stop_sent, session._stop_thread = proc, False, None
    stop = asyncio.Event()
    turn_stats: dict[str, int] = {"tool_calls": 0, "tool_chars": 0}
    saved_chat = session.chat
    prior_cid = chrome.conversation_id(saved_chat or "")
    session.chat = None if (window == "0" or internal) else session.chat
    extracted_client_inst = ""
    if not internal:
        extracted_client_inst, _ = compaction.split_client_instructions(text)
        if extracted_client_inst:
            session.client_instructions = extracted_client_inst[:65536]
    need_lead = session.started and not resume and not skip_history and (window == "0" or (not saved_chat and bool(session.compacted_at)))
    lead = "" if internal else (history_note(session) if need_lead else "")
    if not internal and not resume:
        preamble: list[str] = []
        if session.system_prompt.strip():
            preamble.append(f"[System Instructions]\n{session.system_prompt.strip()}")
        if not extracted_client_inst and session.client_instructions.strip():
            preamble.append(f"[Client Instructions]\n{session.client_instructions.strip()}")
        if (ext_servers := _external_mcp_server_names(session)):
            preamble.append(
                "[Attached External MCP Servers]\n"
                f"Available via mcp_search / mcp_call: {', '.join(ext_servers)}"
            )
        is_sandbox = config.server_settings().get("ACCESS") != "full"
        if (skills_block := skills.format_catalog_section(skills.discover_skills(session.cwd), sandbox=is_sandbox)):
            preamble.append(skills_block)
        if preamble:
            pre_block = "\n\n".join(preamble) + "\n\n"
            lead = f"{pre_block}{lead}" if lead else f"{pre_block}{compaction.USER_PROMPT_MARKER}\n"
    attachments = 0 if internal else len(re.findall(r'\[Attached (?:image|audio|media|file) "', text))
    live_usage_ctx: dict[str, int] | None = None
    if not internal:
        base_tokens = (
            max(0, int(session.chat_est_tokens or 0))
            if resume
            else compaction.baseline_tokens(session.chat_mode or session.mode)
        )
        live_usage_ctx = {
            "base_tokens": base_tokens,
            "base_tool_calls": max(0, int(session.chat_tool_calls or 0)) if resume else 0,
            "base_dom_chars": max(0, int(session.chat_dom_chars or 0)) if resume else 0,
            "turns": (max(0, int(session.chat_turns or 0)) + 1) if resume else 1,
            "prompt_chars": len(lead) + len(text),
            "attachments": attachments,
        }
    tailer = asyncio.create_task(
        tail_activity(
            session,
            start,
            stop,
            sink,
            stats=None if internal else turn_stats,
            live_usage=live_usage_ctx,
        )
    )
    assert proc.stdin is not None
    proc.stdin.write((lead + text).encode("utf-8"))
    await proc.stdin.drain()
    proc.stdin.close()

    err_tail: list[str] = []
    run_qids: list[str] = []
    verified_account: str | None = None
    run_dom_chars = 0

    async def pump_err() -> None:
        nonlocal verified_account, run_dom_chars
        assert proc.stderr is not None
        while True:
            try:
                raw = await proc.stderr.readline()
            except (ValueError, OSError):
                break
            if not raw:
                break
            if not (line := raw.decode("utf-8", errors="replace").rstrip()):
                continue
            if (am := re.fullmatch(r"\[agy-gemini [^\]]+\] chat account: ([^\s@]+@[^\s@]+)", line)):
                verified_account = am.group(1)
                continue
            if (dm := re.search(r"\] q\d+: dom_chars=(\d+)\s*$", line)):
                run_dom_chars = max(run_dom_chars, int(dm.group(1)))
                continue
            err_tail.append(_EMAIL_RE.sub("<redacted-email>", line))
            del err_tail[:-15]
            if (m := re.search(r"chat: (\S+)|open session \((\S+)\)", line)) and chrome.conversation_id(url := (m.group(1) or m.group(2))):
                session.chat = url
            if (q := re.search(r"\] (?:(q\d+): |resuming Gemini conversation for (q\d+)\b)", line)):
                if (qid_hit := q.group(1) or q.group(2)) and qid_hit not in run_qids:
                    run_qids.append(qid_hit)
            await sink.progress(line)

    err_task = asyncio.create_task(pump_err())
    assert proc.stdout is not None
    try:
        answer = (await proc.stdout.read()).decode("utf-8", errors="replace")
    except (ValueError, OSError):
        answer = ""
    await err_task
    code = await proc.wait()
    stop.set()
    await tailer
    session.proc = None
    elapsed_s = time.monotonic() - t0
    err_summary = (err_tail[-1][:180] if err_tail else "")
    config.debug(
        f"turn sid={session.id} qid={','.join(run_qids) or '-'} code={code} "
        f"cancelled={session.cancelled} internal={internal} elapsed={elapsed_s:.1f}s"
        + (f" err={err_summary}" if code != 0 and err_summary else "")
    )

    active_tid = config.active_tab_for_run(session.run_key or "")
    if session.cancelled:
        stop_t, session._stop_thread = session._stop_thread, None
        stop_abort, session._stop_abort = session._stop_abort, None
        if stop_t is not None:
            await asyncio.to_thread(stop_t.join, 6.0)
            if stop_t.is_alive() and stop_abort is not None:
                stop_abort.set()
        elif not session._stop_sent and (active_tid or session.chat or resume):
            session._stop_sent = True
            await asyncio.to_thread(chrome.stop_chat_tabs, chat_url=session.chat or resume, target_id=active_tid)

    effective_chat = session.chat or resume
    effective_cid = chrome.conversation_id(effective_chat or "")
    effective_account = verified_account or session.chat_account or session.account
    preserve_cancelled_chat = bool(
        not internal and persistent_chat and session.cancelled and effective_cid and effective_account
    )

    keep_tab = (
        not internal
        and persistent_chat
        and config.keep_session_tab_enabled()
        and bool(effective_cid)
        and ((code == 0 and not session.cancelled) or preserve_cancelled_chat)
    )
    need_close = (window == "0" or session.cancelled or internal) and not keep_tab
    new_cid = chrome.conversation_id(session.chat or "")
    leaked_chat = (
        session.chat
        if (not resume and new_cid and new_cid != prior_cid and not preserve_cancelled_chat)
        else None
    )

    def _record_usage(*, include_elapsed: bool = True) -> None:
        turn_tokens = compaction.estimate_turn_tokens(
            prompt_chars=len(lead) + len(text),
            answer_chars=len(answer),
            tool_calls=turn_stats["tool_calls"],
            tool_chars=turn_stats["tool_chars"],
            elapsed_s=elapsed_s if include_elapsed else 0.0,
            attachments=attachments,
        )
        session.chat_est_tokens += turn_tokens
        session.chat_tool_calls += turn_stats["tool_calls"]
        if run_dom_chars > 0:
            session.chat_dom_chars = max(session.chat_dom_chars, run_dom_chars)

    if internal:
        if leaked_chat and config.auto_delete_chats_enabled():
            try:
                chats.enqueue_chat(
                    leaked_chat,
                    account=verified_account or session.chat_account or session.account or "",
                    reason="compaction",
                )
            except OSError:
                pass
        if resume and not session.chat:
            session.chat = resume
        if need_close:
            if not session.chat and (tid := config.active_tab_for_run(session.run_key or "")):
                await asyncio.to_thread(chrome.close_cdp_target, tid)
            await asyncio.to_thread(close_tab, session)
        session.chat = saved_chat
        if resume and saved_chat == resume and (text or answer):
            _record_usage(include_elapsed=False)
            session.save()
        return ("cancelled" if session.cancelled else "end_turn"), code, err_tail, answer

    if leaked_chat and (session.cancelled or code != 0) and config.auto_delete_chats_enabled():
        try:
            chats.enqueue_chat(
                leaked_chat,
                account=verified_account or session.chat_account or session.account or "",
                reason="cancelled" if session.cancelled else "failed",
            )
        except OSError:
            pass
    if resume:
        session.chat = resume
    elif preserve_cancelled_chat:
        session.chat = effective_chat
    elif session.cancelled or code != 0:
        session.chat = None

    async def _close_if_needed() -> None:
        if need_close:
            coro = asyncio.to_thread(
                close_tab,
                session,
                target_id=active_tid,
                chat_url=session.chat,
                cancelled=session.cancelled,
                close_target_only=preserve_cancelled_chat,
            )
            if defer_housekeeping and not session.cancelled:
                _spawn_bg(coro)
            else:
                await coro

    if session.cancelled:
        retained_work = bool((resume or preserve_cancelled_chat) and (turn_stats["tool_calls"] > 0 or run_qids or answer))
        if preserve_cancelled_chat:
            session.started = True
            session.last_turn_cancelled = True
            if not resume:
                session.chat_turns = max(session.chat_turns, 1)
                session.chat_mode = session.mode
                session.chat_account = effective_account
                session.chat_est_tokens = max(
                    session.chat_est_tokens,
                    compaction.baseline_tokens(session.chat_mode or session.mode),
                )
            elif retained_work:
                session.chat_turns += 1
            if keep_tab and active_tid and effective_chat:
                chrome.record_session_tab(effective_chat, active_tid)
        elif resume:
            session.last_turn_cancelled = True
        if retained_work:
            _record_usage()
        if preserve_cancelled_chat or retained_work:
            session.last_turn_ts = time.time()
        if session.started and run_qids:
            _record_turn_qid(session, run_qids, text)
        if preserve_cancelled_chat or retained_work or (session.started and run_qids) or resume:
            session.save()
        if retained_work:
            await sink.usage_update(compaction.compute_pressure(session))
        await _close_if_needed()
        if not need_close and session.run_key:
            await asyncio.to_thread(chrome.release_warm_tab, owner=session.run_key, discard=False)
        return "cancelled", code, err_tail, answer
    if code == 0:
        session.started = True
        session.last_turn_cancelled = False
        session.chat_turns = (session.chat_turns + 1) if resume else 1
        if persistent_chat and not resume:
            session.chat_mode = session.mode
            if verified_account and chrome.conversation_id(session.chat or ""):
                session.chat_account = verified_account
        elif persistent_chat and resume and not session.chat_mode:
            session.chat_mode = session.mode
        if not resume:
            session.chat_est_tokens = compaction.baseline_tokens(session.chat_mode or session.mode)
            session.chat_tool_calls = 0
            session.chat_dom_chars = 0
        _record_usage()
        session.last_turn_ts = time.time()
        _record_turn_qid(session, run_qids, text)
        session.save()
        await sink.answer(answer, session.chat)
        await sink.usage_update(compaction.compute_pressure(session))
    else:
        cleared_cancel = session.last_turn_cancelled
        if cleared_cancel:
            session.last_turn_cancelled = False
        retained_work = bool(
            resume
            and (not defer_failure or code not in (1, 3))
            and (turn_stats["tool_calls"] > 0 or run_qids or answer)
        )
        if retained_work:
            _record_usage()
        if not defer_failure:
            if session.started and run_qids:
                _record_turn_qid(session, run_qids, text)
            if cleared_cancel or retained_work or (session.started and run_qids):
                session.save()
            await sink.failed(code, EXIT_HINTS.get(code, "error"), err_tail, answer)
            if retained_work:
                await sink.usage_update(compaction.compute_pressure(session))
        elif cleared_cancel or retained_work:
            session.save()
            if retained_work:
                await sink.usage_update(compaction.compute_pressure(session))
    await _close_if_needed()
    return "end_turn", code, err_tail, answer
