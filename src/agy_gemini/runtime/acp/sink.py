"""ACP output sink, tool UI formatting, and quota/verification error helpers."""

from __future__ import annotations

import datetime
import re
from typing import TYPE_CHECKING

from agy_gemini.runtime import compaction, runner
from agy_gemini.runtime.runner import Sink

if TYPE_CHECKING:
    from agy_gemini.runtime.acp.server import ACPServer

KIND = {
    "read_file": "read", "list_files": "search", "search": "search", "glob": "search",
    "write_file": "edit", "edit_file": "edit", "delete_file": "delete",
    "run_command": "execute", "submit_answer": "other", "report_progress": "other",
    "update_plan": "think", "ask_user": "other",
}
_BRIDGE_LOG_RE = re.compile(r"^\[agy-gemini \d{2}:\d{2}:\d{2}\]\s*")
_BRIDGE_NOTICE_RE = re.compile(r"rolling over|starting a fresh|usage limit|switched this chat|error:|timed out|no tools", re.I)

# Standard JSON-RPC 2.0 & ACP error codes (schema v1 + unstable v1.36.0 quota code).
ACP_INVALID_REQUEST = -32600
ACP_INVALID_PARAMS = -32602
ACP_INTERNAL_ERROR = -32603
ACP_AUTH_REQUIRED = -32000
ACP_RESOURCE_NOT_FOUND = -32002
ACP_QUOTA_EXCEEDED = -32003
# Implementation-specific error code outside JSON-RPC/ACP reserved ranges (-32768..-32000, -32899..-32800).
ACP_SESSION_BUSY = -33001
_ISO_OFFSET_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$", re.I)


def _unwrap_tool(rec: dict) -> tuple[str, dict, bool]:
    tool, a = str(rec.get("tool") or "?"), rec.get("args") or {}
    if tool in ("tool_call", "mcp_call") and isinstance(a, dict) and isinstance(a.get("name"), str) and a["name"].strip():
        inner = a.get("arguments")
        inner_name = a["name"].strip()
        if tool == "mcp_call":
            srv = str(a.get("server") or "").strip()
            if srv:
                inner_name = f"[{srv}] {inner_name}"
        return inner_name, (inner if isinstance(inner, dict) else {}), True
    return tool, (a if isinstance(a, dict) else {}), False


def tool_title(rec: dict) -> tuple[str, list]:
    tool, a, unwrapped = _unwrap_tool(rec)
    if tool == "run_command":
        return f"$ {a.get('command', '')[:200]}", []
    if tool in ("search", "glob"):
        return f"{tool} {a.get('pattern', '')!r} in {a.get('path', '.')}", []
    if tool == "update_plan":
        return f"update_plan ({len(a.get('entries') or ())} steps)", []
    if tool == "ask_user":
        return f"ask_user: {str(a.get('message') or '')[:120]}", []
    path = a.get("path") or a.get("cwd")
    locs: list[dict] = []
    if path and (str(path).startswith("/") or re.match(r"^[A-Za-z]:[\\/]", str(path))):
        loc: dict[str, object] = {"path": path}
        if tool == "read_file" and a.get("offset") is not None and not isinstance(a["offset"], bool):
            try:
                line_no = int(a["offset"])
                if line_no >= 1:
                    loc["line"] = line_no
            except (TypeError, ValueError):
                pass
        locs.append(loc)
    if unwrapped:
        return tool, locs
    return f"{tool} {path or ''}".strip(), locs


def tool_content(rec: dict) -> list:
    a, tool = rec.get("args") or {}, rec.get("tool")
    if tool == "edit_file" and a.get("path"):
        return [{"type": "diff", "path": a["path"], "oldText": a.get("old_string", ""), "newText": a.get("new_string", "")}]
    if tool == "write_file" and a.get("path"):
        if rec.get("diff_omitted"):
            return []
        new_text = rec["new_text"] if "new_text" in rec else a.get("content", "")
        return [{"type": "diff", "path": a["path"], "oldText": rec.get("old_text"), "newText": new_text}]
    return []


def _future_iso_utc(raw: str | None, *, now: datetime.datetime | None = None) -> str | None:
    """Validate an ISO-8601 timestamp with timezone offset and return UTC 'Z' if strictly in the future."""
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not _ISO_OFFSET_RE.match(s):
        return None
    try:
        dt = datetime.datetime.fromisoformat(s[:-1] + "+00:00" if s[-1] in ("Z", "z") else s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    ref = now if now is not None else datetime.datetime.now(datetime.UTC)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=datetime.UTC)
    if dt <= ref:
        return None
    return dt.astimezone(datetime.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_quota_reset_from_message(message: str, *, now: datetime.datetime | None = None) -> str | None:
    """Fast path: parse a future UTC ISO-8601 reset timestamp directly from a Gemini limit message."""
    from agy_gemini.browser import usage

    ref_utc = now if now is not None else datetime.datetime.now(datetime.UTC)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=datetime.UTC)
    parsed = usage.parse_reset_time(message, now=ref_utc.astimezone())
    return _future_iso_utc(parsed, now=ref_utc)


def _spent_reset_from_snapshot(snap: object, *, ref_utc: datetime.datetime) -> str | None:
    candidates: list[tuple[datetime.datetime, str]] = []
    for win in getattr(snap, "windows", ()) or ():
        if win.used_percent is None or win.used_percent < 100.0:
            continue
        if (win_iso := _future_iso_utc(win.resets_at, now=ref_utc)):
            dt = datetime.datetime.fromisoformat(win_iso[:-1] + "+00:00")
            candidates.append((dt, win_iso))
    if not candidates:
        return None
    # When multiple windows are spent (e.g. session and weekly), the account unblocks at the latest reset.
    candidates.sort(key=lambda pair: pair[0])
    return candidates[-1][1]


def _resolve_quota_reset_at(
    message: str,
    *,
    now: datetime.datetime | None = None,
    acct: str | None = None,
) -> str | None:
    """Resolve the future UTC ISO-8601 reset timestamp for a Gemini usage limit error."""
    from agy_gemini.browser import usage
    from agy_gemini.core import accounts
    from agy_gemini.runtime import pool

    ref_utc = now if now is not None else datetime.datetime.now(datetime.UTC)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=datetime.UTC)

    # 1. Fast path: parse directly from the Gemini limit message/sublabel.
    if (iso := _parse_quota_reset_from_message(message, now=ref_utc)):
        return iso

    pinned_acct = (acct or "").strip()
    if not pinned_acct and accounts.is_multi_account():
        # Refresh running enabled accounts first so pool.earliest_pool_reset_iso() has fresh caches.
        try:
            results = usage.fetch_all_usage(force_refresh=True, timeout=8.0, ensure_running=False, allow_stale=True)
        except Exception:
            results = []
        pool_iso = pool.earliest_pool_reset_iso(now=ref_utc)
        per_acct_isos = [
            iso for _ctx, snap, _err in results
            if snap is not None and (iso := _spent_reset_from_snapshot(snap, ref_utc=ref_utc))
        ]
        all_isos = [*([pool_iso] if pool_iso else []), *per_acct_isos]
        return min(all_isos) if all_isos else None

    # 2. Single-account or pinned-account fallback: force a fresh live read from gemini.google.com/usage
    # so a cache from before the limit hit doesn't hide the newly spent window.
    fetch_kw: dict[str, object] = {"acct": pinned_acct} if pinned_acct else {}
    try:
        snap = usage.fetch_usage(force_refresh=True, timeout=8.0, ensure_running=False, allow_stale=False, **fetch_kw)
    except Exception:
        try:
            snap = usage.fetch_usage(force_refresh=False, timeout=1.0, ensure_running=False, allow_stale=True, **fetch_kw)
        except Exception:
            return None
    return _spent_reset_from_snapshot(snap, ref_utc=ref_utc)


class ACPSink(Sink):
    def __init__(self, sid: str, server: ACPServer | None = None) -> None:
        self.sid = sid
        self._server = server
        self.error_message: str | None = None
        self.error_code: int | None = None
        self.error_data: dict[str, object] | None = None
        self._plan_only_ids: set = set()
        self._terminal_ids: set = set()

    def _get_server(self) -> ACPServer:
        if self._server is not None:
            return self._server
        from agy_gemini.runtime.acp.server import _default_server
        return _default_server

    def supports_compaction_updates(self) -> bool:
        return self._get_server()._client_supports_compaction()

    async def usage_update(self, pressure: compaction.ContextPressure) -> None:
        await self._get_server()._emit_usage_update(self.sid, pressure)

    async def compaction_update(
        self,
        compaction_id: str,
        status: str,
        *,
        summary: str = "",
        error: str = "",
    ) -> None:
        srv = self._get_server()
        if not srv._client_supports_compaction():
            return
        payload: dict[str, object] = {
            "sessionUpdate": "compaction_update",
            "compactionId": compaction_id,
            "status": status,
        }
        if summary:
            payload["summary"] = [{"type": "text", "text": summary}]
        if error:
            payload["error"] = error
        await srv.notify(self.sid, payload)

    async def progress(self, line: str) -> None:
        is_prog, body = runner.strip_progress(line)
        if not is_prog and _BRIDGE_LOG_RE.match(body) and not _BRIDGE_NOTICE_RE.search(body):
            return
        await self._get_server().text_update(self.sid, "agent_thought_chunk", body + ("\n\n" if is_prog else "\n"))

    async def update(self, text: str) -> None:
        if (cleaned := (text or "").strip()):
            await self._get_server().text_update(self.sid, "agent_message_chunk", cleaned + "\n\n")

    async def tool_start(self, rec: dict) -> None:
        srv = self._get_server()
        if rec.get("tool") == "update_plan":
            entries = [
                {"content": str(item["content"]),
                 "status": s if (s := str(item.get("status") or "pending").lower()) in ("pending", "in_progress", "completed") else "pending",
                 "priority": pr if (pr := str(item.get("priority") or "medium").lower()) in ("high", "medium", "low") else "medium"}
                for item in ((rec.get("args") or {}).get("entries") or ())
                if isinstance(item, dict) and item.get("content")
            ]
            await srv.notify(self.sid, {"sessionUpdate": "plan", "entries": entries})
            self._plan_only_ids.add(rec.get("id"))
            return
        tool_name, raw_input, _ = _unwrap_tool(rec)
        title, locs = tool_title(rec)
        await srv.notify(self.sid, {
            "sessionUpdate": "tool_call", "toolCallId": f"agyg-{rec.get('id')}", "title": title,
            "kind": KIND.get(tool_name, "other"), "status": "in_progress",
            "locations": locs, "content": tool_content(rec), "rawInput": raw_input,
        })

    async def tool_progress(self, rec: dict) -> None:
        if rec.get("id") in self._plan_only_ids:
            return
        tid = str(rec.get("terminal_id") or "").strip()
        preview = str(rec.get("preview") or "")
        if tid:
            self._terminal_ids.add(rec.get("id"))
            content = [{"type": "terminal", "terminalId": tid}]
        elif preview:
            content = [{"type": "content", "content": {"type": "text", "text": preview}}]
        else:
            return
        await self._get_server().notify(self.sid, {
            "sessionUpdate": "tool_call_update",
            "toolCallId": f"agyg-{rec.get('id')}",
            "status": "in_progress",
            "content": content,
        })

    async def tool_end(self, rec: dict) -> None:
        if rec.get("id") in self._plan_only_ids:
            self._plan_only_ids.discard(rec.get("id"))
            return
        had_terminal = rec.get("id") in self._terminal_ids
        self._terminal_ids.discard(rec.get("id"))
        preview = rec.get("preview") or ""
        raw_output = rec.get("raw_output")
        content = [{"type": "content", "content": {"type": "text", "text": preview}}] if preview else []
        await self._get_server().notify(self.sid, {
            "sessionUpdate": "tool_call_update", "toolCallId": f"agyg-{rec.get('id')}",
            "status": "completed" if rec.get("ok") else "failed",
            **({"content": content} if (not rec.get("ok") or rec.get("tool") not in ("edit_file", "write_file")) and not had_terminal else {}),
            "rawOutput": raw_output if raw_output is not None else {"preview": preview},
        })

    async def answer(self, text: str, chat: str | None) -> None:
        del chat
        body = text.strip() or "(The model returned an empty answer.)"
        await self._get_server().text_update(self.sid, "agent_message_chunk", body)

    async def failed(self, code: int, hint: str, stderr_tail: list[str], partial: str) -> None:
        srv = self._get_server()
        self.error_data = None
        if code == runner.USAGE_LIMIT_EXIT:
            from agy_gemini.core import accounts
            from agy_gemini.runtime import pool

            messages = (_BRIDGE_LOG_RE.sub("", line, count=1) for line in reversed(stderr_tail))
            self.error_message = next((line.removeprefix("error: ") for line in messages if line.startswith("error: ")), hint)
            self.error_code = ACP_QUOTA_EXCEEDED
            # Fast-path message parsing only here so we never hold turn.lock during CDP fetches.
            resets_at = _parse_quota_reset_from_message(self.error_message)
            sess = srv.sessions.get(self.sid) if hasattr(srv, "sessions") else None
            pinned = bool(sess is not None and (sess.account or "").strip())
            if not pinned and accounts.is_multi_account():
                pool_reset = pool.earliest_pool_reset_iso()
                if pool_reset and (not resets_at or pool_reset < resets_at):
                    resets_at = pool_reset
            if resets_at:
                self.error_data = {"resetsAt": resets_at}
        elif code == runner.GOOGLE_VERIFICATION_EXIT:
            messages = (_BRIDGE_LOG_RE.sub("", line, count=1) for line in reversed(stderr_tail))
            self.error_message = next((line.removeprefix("error: ") for line in messages if line.startswith("error: ")), hint)
            self.error_code = ACP_AUTH_REQUIRED
            self.error_data = {"reason": "verification_required"}
            await srv.emit_notice(self.sid, "warning", "Google verification required", self.error_message)
        elif code == runner.CHAT_BUSY_EXIT:
            messages = (_BRIDGE_LOG_RE.sub("", line, count=1) for line in reversed(stderr_tail))
            self.error_message = next((line.removeprefix("error: ") for line in messages if line.startswith("error: ")), hint)
            self.error_code = ACP_SESSION_BUSY
            self.error_data = {"reason": "chat_busy"}
        else:
            self.error_code = ACP_INTERNAL_ERROR
            self.error_data = {"exitCode": code}
            self.error_message = (
                f"Bridge failed (exit {code}: {hint}). Run `agy-gemini doctor` in a terminal to check the setup.\n\n```\n"
                + "\n".join(stderr_tail) + "\n```"
            )
        if partial.strip():
            await srv.text_update(self.sid, "agent_message_chunk", partial.strip())
