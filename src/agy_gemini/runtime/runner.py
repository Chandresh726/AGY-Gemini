"""Turn runner shared by the ACP agent and the terminal CLI."""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from agy_gemini.browser import chrome
from agy_gemini.core import config, winplat
from agy_gemini.runtime import chats, compaction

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
    "qids", "pinned_qids", "plan", "chat_turns", "prior_chats", "title",
    "reset_through_qid", "compacted_through_qid", "compacted_at", "compact_failures",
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
    return Path(session.cwd) / config.STATE_FOLDER / "compactions" / f"{session.id}.md"


def read_compaction_summary(session: "Session") -> str:
    """Read the saved compaction checkpoint for ``session``, or empty string if absent."""
    try:
        p = compaction_path(session)
        return p.read_text(encoding="utf-8", errors="replace").strip() if p.is_file() else ""
    except OSError:
        return ""


def active_qids(session: "Session") -> list[str]:
    """Return session qids recorded after the latest /new cutoff (if any)."""
    qids = list(session.qids or [])
    cutoff = (session.reset_through_qid or "").strip()
    if cutoff and cutoff in qids:
        idx = len(qids) - 1 - qids[::-1].index(cutoff)
        return qids[idx + 1:]
    return qids


def uncompacted_qids(session: "Session", *, has_summary: bool | None = None) -> list[str]:
    """Return active session qids recorded after ``session.compacted_through_qid``."""
    qids = active_qids(session)
    if has_summary is False:
        return qids
    marker = (session.compacted_through_qid or "").strip()
    if marker and marker in qids:
        idx = len(qids) - 1 - qids[::-1].index(marker)
        return qids[idx + 1:]
    return qids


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
    session.plan = []
    session.pinned_qids = []
    if session.qids:
        session.reset_through_qid = session.qids[-1]
    session.compacted_through_qid = ""
    session.compacted_at = ""
    session.compact_failures = 0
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
    prior_chats: list[str] = field(default_factory=list)
    title: str = ""
    reset_through_qid: str = ""
    compacted_through_qid: str = ""
    compacted_at: str = ""
    compact_failures: int = 0
    client_kind: str = "generic"
    mcp_servers: list[dict] = field(default_factory=list)
    proc: asyncio.subprocess.Process | None = field(default=None, init=False, repr=False)
    cancelled: bool = field(default=False, init=False)
    _stop_sent: bool = field(default=False, init=False, repr=False)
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
        self.chat_turns = int(self.chat_turns or 0)
        self.prior_chats = list(self.prior_chats or [])
        self.title = str(self.title or "")
        self.reset_through_qid = str(self.reset_through_qid or "")
        self.compacted_through_qid = str(self.compacted_through_qid or "")
        self.compacted_at = str(self.compacted_at or "")
        self.compact_failures = max(0, int(self.compact_failures or 0))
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
            chat_turns=int(data.get("chat_turns") or 0), prior_chats=list(data.get("prior_chats") or []),
            title=str(data.get("title") or ""),
            reset_through_qid=str(data.get("reset_through_qid") or ""),
            compacted_through_qid=str(data.get("compacted_through_qid") or ""),
            compacted_at=str(data.get("compacted_at") or ""),
            compact_failures=int(data.get("compact_failures") or 0),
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


class _CompactionSink(Sink):
    """Quiet sink for internal compaction turns (suppresses noisy tool/answer output)."""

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


def _format_plan_section(plan: list[dict[str, str]]) -> str:
    if not plan:
        return ""
    lines = [f"- [{item['status']}] {item['content']}" for item in plan if item.get("content")]
    return ("[Active Plan]\n" + "\n".join(lines)) if lines else ""


def _read_turn_texts(d: Path, qid: str) -> tuple[str, str]:
    qp, ap = d / "questions" / f"{qid}.md", d / "answers" / f"{qid}.md"
    try:
        q_text = compaction.strip_injected_history(qp.read_text(encoding="utf-8", errors="replace")) if qp.is_file() else ""
        a_text = ap.read_text(encoding="utf-8", errors="replace").strip() if ap.is_file() else ""
    except OSError:
        return "", ""
    return q_text, a_text


def history_note(session: Session) -> str:
    summary = read_compaction_summary(session)
    plan_block = _format_plan_section(session.plan)
    uncompacted = uncompacted_qids(session, has_summary=bool(summary))
    keep_n = COMPACTED_RECENT_KEEP if summary else HISTORY_KEEP
    recent_qids = uncompacted[-keep_n:] if keep_n > 0 else []
    if not summary and not plan_block and not recent_qids and not session.pinned_qids:
        return ""

    d = Path(session.cwd) / config.STATE_FOLDER
    shown = (config.to_model_path(str(d)) or str(d)).replace("\\", "/").rstrip("/")
    budget = config.history_chars()
    fallback = lambda qs: f"(Prior turns, oldest first: {', '.join(f'{shown}/questions/{q}.md + {shown}/answers/{q}.md' for q in qs)}. Use read_file if you need context.)\n\n{compaction.USER_PROMPT_MARKER}\n"  # noqa: E731
    if budget <= 0 and not summary and not plan_block:
        return fallback(recent_qids or active_qids(session)[-HISTORY_KEEP:])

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
            q_text, _ = _read_turn_texts(d, qid)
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
            q_text, a_text = _read_turn_texts(d, qid)
            if not q_text and not a_text:
                continue
            if q_text and not a_text:
                a_text = "(interrupted before answer)"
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
            return fallback(recent_qids)
    elif recent_qids and budget <= 0:
        sections.append(fallback(recent_qids).strip())

    if len(sections) == 1:
        return ""
    return "\n\n".join(sections) + f"\n\n{compaction.USER_PROMPT_MARKER}\n"


def strip_progress(line: str) -> tuple[bool, str]:
    if line.startswith("[progress] "):
        return True, line[len("[progress] "):].replace("\\n", "\n")
    return False, line


def close_tab(session: Session) -> None:
    tid = config.active_tab_for_run(session.run_key or "")
    try:
        if session.cancelled and not session._stop_sent:
            session._stop_sent = True
            if (stopped := chrome.stop_chat_tabs(session.chat, target_id=tid)):
                config.debug(f"clicked Stop on {stopped} tab(s) for {session.id}")
        if (count := chrome.close_chat_tabs(session.chat)):
            config.debug(f"closed {count} tab(s) for {session.chat}")
        elif session.cancelled and tid:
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
                    if chrome.running_headless() is False:
                        chrome.stop_browser()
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


async def tail_activity(session: Session, start: int, stop: asyncio.Event, sink: Sink) -> None:
    pos, shown, me, cwd, log_path = start, set(), session.run_key, session.cwd, config.activity_path()
    cached_runs: dict[str, str] | None = None
    cached_runs_ts = 0.0

    def _get_runs() -> dict[str, str]:
        nonlocal cached_runs, cached_runs_ts
        now = time.monotonic()
        if cached_runs is None or now - cached_runs_ts >= 1.0:
            cached_runs = active_runs()
            cached_runs_ts = now
        return cached_runs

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
                            await sink.tool_start(rec)
                    elif phase == "progress" and rid in shown:
                        await sink.tool_progress(rec)
                    elif phase == "end" and rid in shown:
                        await sink.tool_end(rec)
        except (FileNotFoundError, OSError):
            pass
        if stop.is_set():
            return
        try:
            await asyncio.wait_for(stop.wait(), 0.15)
        except asyncio.TimeoutError:
            pass


def cancel(session: Session) -> None:
    if session.id:
        config.mark_session_cancelled(session.id)
    if session.proc and session.proc.returncode is None:
        session.cancelled = True
        tid = config.active_tab_for_run(session.run_key or "")
        chat_url = session.chat
        if (tid or chat_url) and not session._stop_sent:
            session._stop_sent = True
            threading.Thread(
                target=chrome.stop_chat_tabs,
                kwargs={"chat_url": chat_url, "target_id": tid},
                daemon=True,
            ).start()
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
    elif session.account:
        argv.extend(["--account", session.account])
    if not resume and (not session.started or window == "0"):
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
    window: str = "0",
    timeout: str | None = None,
    defer_housekeeping: bool = False,
    skip_local_health: bool = False,
) -> tuple[str, str]:
    """Run Tier 1 (in-place) and/or Tier 2 (auto-chat transcript) compaction.

    Returns ``(outcome, summary)`` where ``outcome`` is one of:
    ``"compacted"``, ``"cancelled"``, ``"skipped"``, or ``"failed"``.
    """
    if not force and not config.auto_compact_enabled():
        return "skipped", ""
    if not force and session.compact_failures >= compaction.MAX_CONSECUTIVE_FAILURES:
        return "skipped", ""

    active = active_qids(session)
    through_qid = active[-1] if active else ""
    timeout_s = str(timeout if timeout is not None else (session.timeout if session.timeout is not None else config.TIMEOUT))
    quiet = _CompactionSink()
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

    try:
        # Tier 1: Healthy in-place compaction on the live Gemini conversation.
        if allow_in_place and session.chat and session.chat_account and session.started:
            attempted = True
            await _emit_start()
            in_place_prompt = compaction.build_in_place_prompt(focus=focus)
            in_place_argv = _build_bridge_argv(
                session,
                window,
                timeout_s,
                persistent_chat=True,
                resume=session.chat,
                mode_override=(session.chat_mode or session.mode),
                skip_model=True,
            )
            status, code, _err, raw = await _run(
                session,
                in_place_argv,
                _activity_offset(),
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
            if status == "cancelled":
                await _emit_end("cancelled")
                return "cancelled", ""
            if code in (USAGE_LIMIT_EXIT, GOOGLE_VERIFICATION_EXIT):
                err_msg = "Gemini usage limit reached during compaction." if code == USAGE_LIMIT_EXIT else "Google verification required during compaction."
                await _emit_end("failed", error=err_msg)
                return "failed", ""
            if code == 0 and (summary := compaction.extract_summary(raw)):
                try:
                    compaction.write_summary(session, summary, through_qid=through_qid)
                except OSError as exc:
                    config.debug(f"compaction write failed sid={session.id} tier=1 reason={reason}: {exc}")
                    session.compact_failures += 1
                    try:
                        session.save()
                    except OSError:
                        pass
                    await _emit_end("failed", error="Failed to write compaction checkpoint to disk.")
                    return "failed", ""
                config.debug(f"compacted sid={session.id} tier=1 reason={reason} through={through_qid or '-'} chars={len(summary)}")
                await _emit_end("completed", summary=summary)
                return "compacted", summary
            if not allow_fallback:
                session.compact_failures += 1
                session.save()
                await _emit_end("failed", error="Compaction did not return a valid summary.")
                return "failed", ""

        # Tier 2: Dead-chat / fallback compactor in a fresh auto-chat thread.
        if allow_fallback:
            prior_summary = read_compaction_summary(session)
            uncomp = uncompacted_qids(session, has_summary=bool(prior_summary))
            min_turns = (
                min(config.compact_min_uncompacted_turns(), COMPACTED_RECENT_KEEP)
                if prior_summary
                else config.compact_min_uncompacted_turns()
            )
            if not force and len(uncomp) <= min_turns:
                if attempted:
                    session.compact_failures += 1
                    session.save()
                    await _emit_end("failed", error="Compaction did not return a valid summary.")
                    return "failed", ""
                return "skipped", ""
            if not uncomp and not prior_summary and not session.plan:
                if attempted:
                    session.compact_failures += 1
                    session.save()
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
            transcript_prompt = compaction.build_transcript_prompt(
                session,
                prior_summary=prior_summary,
                plan_block=_format_plan_section(session.plan),
                qids=uncomp,
                focus=focus,
            )
            fallback_argv = _build_bridge_argv(
                session,
                "0",
                timeout_s,
                persistent_chat=False,
                resume=None,
                mode_override=c_mode,
                model_override=c_model,
            )
            status, code, _err, raw = await _run(
                session,
                fallback_argv,
                _activity_offset(),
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
            if status == "cancelled":
                await _emit_end("cancelled")
                return "cancelled", ""
            if code in (USAGE_LIMIT_EXIT, GOOGLE_VERIFICATION_EXIT):
                err_msg = "Gemini usage limit reached during compaction." if code == USAGE_LIMIT_EXIT else "Google verification required during compaction."
                await _emit_end("failed", error=err_msg)
                return "failed", ""
            if code == 0 and (summary := compaction.extract_summary(raw)):
                try:
                    compaction.write_summary(session, summary, through_qid=through_qid)
                except OSError as exc:
                    config.debug(f"compaction write failed sid={session.id} tier=2 reason={reason}: {exc}")
                    session.compact_failures += 1
                    try:
                        session.save()
                    except OSError:
                        pass
                    await _emit_end("failed", error="Failed to write compaction checkpoint to disk.")
                    return "failed", ""
                config.debug(f"compacted sid={session.id} tier=2 reason={reason} through={through_qid or '-'} chars={len(summary)}")
                await _emit_end("completed", summary=summary)
                return "compacted", summary

        if attempted:
            session.compact_failures += 1
            session.save()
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


async def _post_turn_housekeeping(session: Session, *, cancelled: bool, account: str | None) -> None:
    try:
        idle = await asyncio.to_thread(prune_idle_browser)
        if idle and not cancelled and config.warm_tab_enabled():
            await asyncio.to_thread(chrome.prewarm_tab, account=account)
        if idle:
            await asyncio.to_thread(chats.prune_empty_sessions)
        if config.auto_delete_chats_enabled():
            await asyncio.to_thread(chats.enqueue_stale_sessions)
            if idle and chats.pending_count() > 0:
                await asyncio.to_thread(chats.spawn_drain_background)
    except Exception as exc:
        config.debug(f"post-turn housekeeping: {exc}")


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
        await sink.progress("[agy-gemini] starting a fresh Gemini thread (/new)")
    resume = session.chat if persistent_chat and session.started and session.chat_account else None
    max_turns = config.max_turns_per_chat()
    mode_mismatch = bool(persistent_chat and resume and session.chat_mode and session.chat_mode != session.mode)

    session.run_key = f"{os.getpid()}-{session.id}"
    if session.id:
        config.clear_session_cancelled(session.id)
    marker = config.ACTIVE_DIR / session.run_key
    with config.file_lock(config.CACHE_DIR / "browser-tabs.lock"):
        config.write_private(marker, session.cwd, fsync=False)
    try:
        if forced_compact:
            if not session.chat and not active_qids(session) and not read_compaction_summary(session) and not session.plan:
                await sink.answer("Nothing to compact yet — this session has no conversation history.", None)
                return "end_turn"
            if not sink.supports_compaction_updates():
                await sink.progress("[agy-gemini] compacting thread context (/compact)...")
            outcome, summary = await compact_session(
                session, sink, reason="manual", focus=compact_focus,
                allow_in_place=True, allow_fallback=True, force=True,
                window=window, timeout=timeout, defer_housekeeping=defer_housekeeping,
                skip_local_health=skip_local_health,
            )
            if outcome == "cancelled":
                return "cancelled"
            if outcome == "compacted":
                if session.chat:
                    _archive_chat(session, session.chat)
                session.chat = session.chat_account = None
                session.chat_mode, session.chat_turns = "", 0
                session.started = True
                session.save()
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
                outcome, _ = await compact_session(
                    session, sink, reason="mode_switch", allow_in_place=True, allow_fallback=True,
                    window=window, timeout=timeout, defer_housekeeping=defer_housekeeping,
                    skip_local_health=skip_local_health,
                )
                if outcome == "cancelled":
                    return "cancelled"
            else:
                await sink.progress(f"[agy-gemini] switching Gemini mode ({old_mode} -> {session.mode}); rolling over to a fresh thread")
            _archive_chat(session, resume)
            session.chat = session.chat_account = None
            session.chat_mode, session.chat_turns, resume = "", 0, None
            session.save()
        elif persistent_chat and resume and max_turns > 0 and session.chat_turns >= max_turns:
            if config.auto_compact_enabled():
                if not sink.supports_compaction_updates():
                    await sink.progress(f"[agy-gemini] compacting thread context before rolling over after {max_turns} turns...")
                outcome, _ = await compact_session(
                    session, sink, reason="max_turns", allow_in_place=True, allow_fallback=True,
                    window=window, timeout=timeout, defer_housekeeping=defer_housekeeping,
                    skip_local_health=skip_local_health,
                )
                if outcome == "cancelled":
                    return "cancelled"
            else:
                await sink.progress(f"[agy-gemini] rolling over to a fresh Gemini thread after {max_turns} turns")
            _archive_chat(session, resume)
            session.chat = session.chat_account = None
            session.chat_mode, session.chat_turns, resume = "", 0, None
            session.save()
        elif persistent_chat and session.started and not resume and not forced_new:
            outcome, _ = await compact_session(
                session, sink, reason="missing_chat_fallback", allow_in_place=False, allow_fallback=True,
                window=window, timeout=timeout, defer_housekeeping=defer_housekeeping,
                skip_local_health=skip_local_health,
            )
            if outcome == "cancelled":
                return "cancelled"

        argv = _build_bridge_argv(session, window, timeout, persistent_chat=persistent_chat, resume=resume)
        start = _activity_offset()
        status, code, err_tail, answer = await _run(
            session, argv, start, text, window, sink, persistent_chat=persistent_chat, resume=resume,
            skip_history=forced_new, defer_failure=bool(persistent_chat and resume),
            defer_housekeeping=defer_housekeeping, skip_local_health=skip_local_health)
        if status != "cancelled" and code in (1, 3) and persistent_chat and resume:
            _archive_chat(session, resume)
            session.chat = session.chat_account = None
            session.chat_mode, session.chat_turns = "", 0
            session.save()
            await sink.progress("[agy-gemini] saved Gemini chat could not be resumed; rolling over to a fresh thread")
            outcome, _ = await compact_session(
                session, sink, reason="resume_failed", allow_in_place=False, allow_fallback=True,
                window=window, timeout=timeout, defer_housekeeping=defer_housekeeping,
                skip_local_health=skip_local_health,
            )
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


async def _run(session: Session, argv: list[str], start: int, text: str, window: str, sink: Sink, *,
               persistent_chat: bool, resume: str | None, skip_history: bool = False,
               defer_failure: bool = False, defer_housekeeping: bool = False, skip_local_health: bool = False,
               internal: bool = False) -> tuple[str, int, list[str], str]:
    t0 = time.monotonic()
    flags = (winplat.CREATE_NO_WINDOW | winplat.CREATE_NEW_PROCESS_GROUP) if winplat.IS_WINDOWS else 0
    child_env = {**config.child_env(), "AGY_GEMINI_RUN_KEY": session.run_key,
                 **({"AGY_GEMINI_SESSION_ID": session.id} if session.id else {}),
                 **({"AGY_GEMINI_SKIP_LOCAL_HEALTH": "1"} if skip_local_health else {}),
                 **({"AGY_GEMINI_INTERNAL_COMPACT": "1"} if internal else {})}
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        limit=1024 * 1024, cwd=session.cwd, env=child_env, creationflags=flags)
    session.proc, session.cancelled, session._stop_sent = proc, False, False
    stop = asyncio.Event()
    tailer = asyncio.create_task(tail_activity(session, start, stop, sink))
    saved_chat = session.chat
    prior_cid = chrome.conversation_id(saved_chat or "")
    session.chat = None if (window == "0" or internal) else session.chat
    lead = "" if internal else (history_note(session) if (session.started and window == "0" and not resume and not skip_history) else "")
    assert proc.stdin is not None
    proc.stdin.write((lead + text).encode("utf-8"))
    await proc.stdin.drain()
    proc.stdin.close()

    err_tail: list[str] = []
    run_qids: list[str] = []
    verified_account: str | None = None

    async def pump_err() -> None:
        nonlocal verified_account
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
            err_tail.append(_EMAIL_RE.sub("<redacted-email>", line))
            del err_tail[:-15]
            if (m := re.search(r"chat: (\S+)|open session \((\S+)\)", line)) and chrome.conversation_id(url := (m.group(1) or m.group(2))):
                session.chat = url
            if (q := re.search(r"\] (q\d+): ", line)) and q.group(1) not in run_qids:
                run_qids.append(q.group(1))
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
    err_summary = (err_tail[-1][:180] if err_tail else "")
    config.debug(
        f"turn sid={session.id} qid={','.join(run_qids) or '-'} code={code} "
        f"cancelled={session.cancelled} internal={internal} elapsed={time.monotonic() - t0:.1f}s"
        + (f" err={err_summary}" if code != 0 and err_summary else "")
    )

    keep_tab = (not internal and persistent_chat and code == 0 and not session.cancelled
                and config.keep_session_tab_enabled() and bool(chrome.conversation_id(session.chat or resume or "")))
    need_close = (window == "0" or session.cancelled or internal) and not keep_tab
    new_cid = chrome.conversation_id(session.chat or "")
    leaked_chat = session.chat if (not resume and new_cid and new_cid != prior_cid) else None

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
    elif session.cancelled or code != 0:
        session.chat = None

    async def _close_if_needed() -> None:
        if need_close:
            coro = asyncio.to_thread(close_tab, session)
            _spawn_bg(coro) if defer_housekeeping else await coro

    if session.cancelled:
        if session.started and run_qids:
            last_qid = run_qids[-1]
            if last_qid not in (session.qids or []):
                session.qids = ((session.qids or []) + [last_qid])[-MAX_SAVED_QIDS:]
            record_pinned_qid(session, last_qid, text)
            session.save()
        await _close_if_needed()
        return "cancelled", code, err_tail, answer
    if code == 0:
        session.started = True
        session.chat_turns = (session.chat_turns + 1) if resume else 1
        if persistent_chat and not resume:
            session.chat_mode = session.mode
            if verified_account and chrome.conversation_id(session.chat or ""):
                session.chat_account = verified_account
        elif persistent_chat and resume and not session.chat_mode:
            session.chat_mode = session.mode
        if run_qids:
            last_qid = run_qids[-1]
            if last_qid not in (session.qids or []):
                session.qids = ((session.qids or []) + [last_qid])[-MAX_SAVED_QIDS:]
            record_pinned_qid(session, last_qid, text)
        session.save()
        await sink.answer(answer, session.chat)
    elif not defer_failure:
        if session.started and run_qids:
            last_qid = run_qids[-1]
            if last_qid not in (session.qids or []):
                session.qids = ((session.qids or []) + [last_qid])[-MAX_SAVED_QIDS:]
            record_pinned_qid(session, last_qid, text)
            session.save()
        await sink.failed(code, EXIT_HINTS.get(code, "error"), err_tail, answer)
    await _close_if_needed()
    return "end_turn", code, err_tail, answer
