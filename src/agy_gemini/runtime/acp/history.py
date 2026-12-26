"""ACP session history replay and session listing pagination helpers."""

from __future__ import annotations

import asyncio
import base64
import datetime
import json
import os
import re
from typing import TYPE_CHECKING

from agy_gemini.runtime import chats, compaction, inbox
from agy_gemini.runtime.runner import Session, valid_sid

if TYPE_CHECKING:
    from agy_gemini.runtime.acp.server import ACPServer

_SESSION_LIST_PAGE_SIZE = 50


def _utc_iso(ts: float | None = None) -> str:
    dt = (
        datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
        if ts is not None
        else datetime.datetime.now(datetime.timezone.utc)
    )
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _decode_list_cursor(raw: object) -> int:
    if raw is None or raw == "":
        return 0
    if not isinstance(raw, str):
        raise ValueError("invalid cursor")
    try:
        padded = raw + "=" * (-len(raw) % 4)
        obj = json.loads(base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True).decode("utf-8"))
        if not isinstance(obj, dict):
            raise ValueError("cursor payload must be an object")
        raw_offset = obj.get("offset")
        if not isinstance(raw_offset, int) or isinstance(raw_offset, bool) or raw_offset < 0:
            raise ValueError("invalid offset")
        return raw_offset
    except Exception as exc:
        raise ValueError("invalid cursor") from exc


def _encode_list_cursor(offset: int) -> str:
    raw = json.dumps({"offset": offset}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def list_sessions(raw_cwd: object = None, offset: int = 0) -> dict[str, object]:
    """List persisted ACP sessions filtered by optional cwd, sorted newest-first with cursor pagination."""
    want_cwd = os.path.normcase(os.path.normpath(str(raw_cwd))) if raw_cwd else ""
    rows: list[tuple[int, str, dict[str, object]]] = []
    for fp in chats._iter_session_files():
        if not valid_sid(fp.stem):
            continue
        try:
            st, data = fp.stat(), json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        scwd = str(data.get("cwd") or "")
        if want_cwd and os.path.normcase(os.path.normpath(scwd)) != want_cwd:
            continue
        entry: dict[str, object] = {
            "sessionId": fp.stem,
            "cwd": scwd,
            "updatedAt": _utc_iso(st.st_mtime),
            **({"title": str(data["title"])} if data.get("title") else {}),
        }
        rows.append((st.st_mtime_ns, fp.stem, entry))
    rows.sort(key=lambda row: (-row[0], row[1]))
    page_end = offset + _SESSION_LIST_PAGE_SIZE
    page_items = [row[2] for row in rows[offset:page_end]]
    res_list: dict[str, object] = {"sessions": page_items}
    if page_end < len(rows):
        res_list["nextCursor"] = _encode_list_cursor(page_end)
    return res_list


async def _replay_session_history(
    s: Session,
    *,
    cwd: str | None = None,
    server: ACPServer | None = None,
) -> None:
    """Replay persisted Q&A turns (and compaction boundary if supported) on session/load."""
    hist_cwd = cwd if cwd is not None else s.cwd
    if not hist_cwd:
        return
    if server is None:
        from agy_gemini.runtime.acp.server import _default_server
        server = _default_server
    replay_summary = (
        await asyncio.to_thread(compaction.read_summary, hist_cwd, s.id)
        if (server._client_supports_compaction() and s.id)
        else ""
    )

    async def _emit_replay_compaction() -> None:
        if not replay_summary:
            return
        await server.notify(s.id, {
            "sessionUpdate": "compaction_update",
            "compactionId": f"cmp_replay_{s.compacted_through_qid or 'latest'}",
            "status": "completed",
            "summary": [{"type": "text", "text": replay_summary}],
        })

    compaction_emitted = False
    target_qid = s.compacted_through_qid or ""
    if replay_summary and (not s.qids or not target_qid or target_qid not in s.qids):
        await _emit_replay_compaction()
        compaction_emitted = True
    if not s.qids:
        return
    for qid in s.qids:
        if not isinstance(qid, str) or not re.fullmatch(r"q\d+", qid):
            continue
        try:
            q_text = compaction.strip_injected_history(await asyncio.to_thread(inbox.read_question, hist_cwd, qid) or "")
            a_text = (await asyncio.to_thread(inbox.read_answer, hist_cwd, qid) or "").strip()
        except (OSError, RuntimeError, ValueError):
            continue
        if q_text:
            await server.text_update(s.id, "user_message_chunk", q_text)
        if a_text:
            await server.text_update(s.id, "agent_message_chunk", a_text)
        if replay_summary and not compaction_emitted and qid == target_qid:
            await _emit_replay_compaction()
            compaction_emitted = True
    if replay_summary and not compaction_emitted:
        await _emit_replay_compaction()
