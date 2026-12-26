"""ACP (Agent Client Protocol) stdio agent built on top of the shared runner."""

from __future__ import annotations

import asyncio
import base64
import datetime
import json
import os
import re
import sys
import threading
import time
import uuid

from agy_gemini import VERSION
from agy_gemini.browser import chrome
from agy_gemini.core import config
from agy_gemini.core.winplat import utf8_stdio
from agy_gemini.mcp import client_proxy
from agy_gemini.runtime import chats, commands, compaction, inbox, runner, skills
from agy_gemini.runtime.runner import Session, Sink, valid_sid

KIND = {
    "read_file": "read", "list_files": "search", "search": "search", "glob": "search",
    "write_file": "edit", "edit_file": "edit", "delete_file": "delete",
    "run_command": "execute", "submit_answer": "other", "report_progress": "other",
    "update_plan": "think", "ask_user": "other",
}
AGENT_INFO = {"name": "agy-gemini", "title": "AGY-Gemini", "version": VERSION}
_ACP_IMAGE_EXTS = set(config.MEDIA_EXTS)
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
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_SESSION_LIST_PAGE_SIZE = 50
_SUPPORTED_PROTOCOL_VERSIONS = (1,)

out_lock = asyncio.Lock()
sessions: dict[str, Session] = {}
_client_info: dict = {}
_client_capabilities: dict = {}
# True by default for direct unit-test calls to handle(); _serve() resets to False per connection.
_initialized: bool = True
_pending_client_calls: dict[int, asyncio.Future] = {}
_pending_client_sids: dict[int, str] = {}
_next_client_id = 1000
_rpc_url = ""
_rpc_token = ""


def available_models(mode: str | None = None) -> list[dict[str, str]]:
    if mode is None:
        return config.combined_models_for_account()
    return config.available_models_for_mode(mode)


def _build_config_options(s: Session) -> list[dict]:
    modes = config.available_modes_for_account()
    mode_ids = {m["value"] for m in modes}
    active_mode = s.mode if s.mode in mode_ids else "chat"
    if active_mode != s.mode:
        s.mode = active_mode
        s.task = active_mode == "task"

    mode_models = available_models(active_mode)
    model_ids = {m["modelId"] for m in mode_models}
    norm_model = config.normalize_model_id(s.model)
    if norm_model in model_ids:
        active_model = norm_model
    elif mode_models:
        active_model = mode_models[0]["modelId"]
    else:
        active_model = config.current_default_model(mode=active_mode)
    if active_model != s.model:
        s.model = active_model

    combined = config.combined_models_for_account()
    active_qualified = config.format_mode_model_id(active_mode, active_model)
    opts: list[dict] = [
        {
            "id": "model",
            "name": "Model",
            "description": "Gemini model and mode (Chat or Task)",
            "category": "model",
            "type": "select",
            "currentValue": active_qualified,
            "options": [{"value": m["modelId"], "name": m["name"]} for m in combined],
        },
    ]
    if config.model_supports_thought_level(active_mode, active_model):
        levels = config.cached_thinking_levels()
        level_ids = {lvl["value"] for lvl in levels}
        active_level = s.thought_level if s.thought_level in level_ids else config.valid_thought_level(None)
        if active_level != s.thought_level:
            s.thought_level = active_level
        opts.append({
            "id": "thought_level",
            "name": "Thinking level",
            "description": "Reasoning depth for Chat mode",
            "category": "thought_level",
            "type": "select",
            "currentValue": active_level,
            "options": levels,
        })
    return opts


def _session_config_payload(s: Session) -> dict:
    config_options = _build_config_options(s)
    model_opt = config_options[0]
    levels = config.cached_thinking_levels()
    effort_meta = [{"value": lvl["value"], "label": lvl["name"]} for lvl in levels]
    available_models_payload: list[dict[str, object]] = []
    for o in model_opt["options"]:
        m_mode, m_id = config.split_mode_model_id(o["value"])
        supports_effort = config.model_supports_thought_level(m_mode or s.mode, m_id)
        model_meta: dict[str, object] = (
            {"supportsReasoningEffort": True, "reasoningEfforts": effort_meta}
            if supports_effort
            else {"supportsReasoningEffort": False}
        )
        available_models_payload.append({
            "modelId": o["value"],
            "name": o["name"],
            "_meta": model_meta,
        })
    return {
        "configOptions": config_options,
        "models": {
            "currentModelId": model_opt["currentValue"],
            "availableModels": available_models_payload,
        },
    }


def _persist_session_config(s: Session) -> None:
    """Persist mode/model/thought_level on disk without replacing the live Session or clobbering saved cwd."""
    with config.file_lock(config.SESS_DIR / f"{s.id}.meta.lock", timeout=5):
        disk = config.read_json(config.SESS_DIR / f"{s.id}.json", None)
        if isinstance(disk, dict):
            disk["mode"] = s.mode
            disk["model"] = s.model
            disk["thought_level"] = s.thought_level
            if s.chat_mode:
                disk["chat_mode"] = s.chat_mode
            config.write_private(config.SESS_DIR / f"{s.id}.json", json.dumps(disk), fsync=False)
        else:
            s.save()


def _switch_mode_and_persist(s: Session, target_mode: str, target_model: str | None = None) -> list[dict]:
    """Update session mode under ``turn.lock``; defer chat rollover/compaction until the next turn."""
    if s.proc is not None:
        raise BlockingIOError("cannot change mode while a task is running in this session")
    with config.file_lock(config.SESS_DIR / f"{s.id}.turn.lock", blocking=False):
        old_mode = s.mode
        if s.chat and not s.chat_mode:
            s.chat_mode = old_mode
        s.mode = target_mode
        s.task = target_mode == "task"
        if target_model is not None:
            s.model = target_model
        else:
            mode_models = available_models(s.mode)
            model_ids = {m["modelId"] for m in mode_models}
            if s.model not in model_ids and mode_models:
                s.model = mode_models[0]["modelId"]
        opts = _build_config_options(s)
        _persist_session_config(s)
        return opts


def _apply_config_option(s: Session, config_id: str, raw_value: object) -> list[dict]:
    cid = str(config_id or "").strip()
    val = str(raw_value or "").strip()
    if cid == "mode":
        allowed_modes = {m["value"] for m in config.available_modes_for_account()}
        norm = val.lower()
        if norm not in allowed_modes:
            raise ValueError(f"unknown mode {raw_value!r}")
        if norm != s.mode:
            return _switch_mode_and_persist(s, norm)
    elif cid == "model":
        parsed_mode, parsed_model = config.split_mode_model_id(val)
        if parsed_mode is not None:
            allowed_modes = {m["value"] for m in config.available_modes_for_account()}
            if parsed_mode not in allowed_modes:
                raise ValueError(f"unknown model {raw_value!r}")
            target_mode = parsed_mode
        else:
            target_mode = s.mode
        norm = config.normalize_model_id(parsed_model, mode=target_mode)
        mode_models = available_models(target_mode)
        allowed_models = {m["modelId"] for m in mode_models}
        if (not norm or norm not in allowed_models) and parsed_mode is None:
            for alt_mode in (m["value"] for m in config.available_modes_for_account() if m["value"] != target_mode):
                alt_norm = config.normalize_model_id(parsed_model, mode=alt_mode)
                if alt_norm and alt_norm in {m["modelId"] for m in available_models(alt_mode)}:
                    target_mode, norm, allowed_models = alt_mode, alt_norm, {alt_norm}
                    break
        if not norm or norm not in allowed_models:
            raise ValueError(f"unknown model {raw_value!r}")
        if target_mode != s.mode:
            return _switch_mode_and_persist(s, target_mode, norm)
        s.model = norm
    elif cid == "thought_level":
        if not config.model_supports_thought_level(s.mode, s.model):
            raise ValueError("thought_level is not available for the current mode/model")
        levels = config.cached_thinking_levels()
        allowed_levels = {lvl["value"] for lvl in levels}
        norm = re.sub(r"[^a-z0-9]+", "_", val.lower()).strip("_")
        if norm not in allowed_levels:
            raise ValueError(f"unknown thought_level {raw_value!r}")
        s.thought_level = norm
    else:
        raise ValueError(f"unknown configId {config_id!r}")
    opts = _build_config_options(s)
    _persist_session_config(s)
    return opts


def _detect_client_kind(mcp_servers: list | None = None) -> str:
    raw = str(_client_info.get("name") or _client_info.get("title") or "").strip().lower()
    return re.sub(r"[^a-z0-9]+", "-", raw).strip("-") or "generic"


def _sync_bridge(s: Session, *, refresh: bool = False) -> None:
    client_proxy.register_bridge(
        s.id, cwd=s.cwd, client_kind=s.client_kind, client_capabilities=_client_capabilities,
        mcp_servers=s.mcp_servers, rpc_url=_rpc_url, rpc_token=_rpc_token)
    if s.mcp_servers:
        snap = list(s.mcp_servers)
        ck = s.client_kind
        threading.Thread(target=lambda: client_proxy.discover_client_tools(bridge={"mcp_servers": snap, "client_kind": ck}, refresh=refresh), daemon=True).start()


async def send(msg: dict) -> None:
    async with out_lock:
        sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
        sys.stdout.flush()


async def notify(sid: str, update: dict) -> None:
    await send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": update}})


async def text_update(sid: str, kind: str, text: str) -> None:
    await notify(sid, {"sessionUpdate": kind, "content": {"type": "text", "text": text}})


def _client_supports_skills() -> bool:
    sess_caps = _client_capabilities.get("session")
    if not isinstance(sess_caps, dict):
        return False
    cmds_caps = sess_caps.get("commands")
    return isinstance(cmds_caps, dict) and cmds_caps.get("skill") is not None


async def _emit_available_commands(sid: str, cwd: str | None = None) -> None:
    is_sandbox = config.server_settings().get("ACCESS") != "full"
    await notify(sid, {
        "sessionUpdate": "available_commands_update",
        "availableCommands": commands.available_commands_payload(
            cwd=cwd,
            native_skills=_client_supports_skills(),
            sandbox=is_sandbox,
        ),
    })


async def call_client(method: str, params: dict | None = None, timeout: float = 60.0):
    global _next_client_id
    _next_client_id += 1
    cid = _next_client_id
    fut = asyncio.get_running_loop().create_future()
    _pending_client_calls[cid] = fut
    sid = str((params or {}).get("sessionId") or "")
    if sid:
        _pending_client_sids[cid] = sid
    try:
        await send({"jsonrpc": "2.0", "id": cid, "method": method, "params": params or {}})
        return await asyncio.wait_for(fut, timeout=timeout)
    finally:
        _pending_client_calls.pop(cid, None)
        _pending_client_sids.pop(cid, None)


def _cancel_pending_client_calls(sid: str) -> None:
    if not sid:
        return
    for cid, call_sid in list(_pending_client_sids.items()):
        if call_sid == sid:
            _pending_client_sids.pop(cid, None)
            fut = _pending_client_calls.pop(cid, None)
            if fut is not None and not fut.done():
                fut.set_exception(client_proxy.SessionCancelledError("session cancelled"))


def _resolve_client_response(msg: dict) -> bool:
    cid = msg.get("id")
    if cid is None or cid not in _pending_client_calls:
        return False
    _pending_client_sids.pop(cid, None)
    fut = _pending_client_calls.pop(cid)
    if not fut.done():
        if msg.get("error") is not None:
            err = msg["error"]
            fut.set_exception(RuntimeError(str(err.get("message") if isinstance(err, dict) else err)))
        else:
            fut.set_result(msg.get("result"))
    return True


async def _handle_rpc_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    def _reply_bytes(status: str, obj: dict) -> bytes:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        return f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {len(raw)}\r\nConnection: close\r\n\r\n".encode("ascii") + raw

    try:
        head = (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)).decode("utf-8", errors="replace").split("\r\n")
        req_line = head[0] if head else ""
        headers = {k.strip().lower(): v.strip() for h in head[1:] if ":" in h for k, v in [h.split(":", 1)]}
        length = int(headers.get("content-length") or "0")
        body = await asyncio.wait_for(reader.readexactly(length), timeout=10.0) if length > 0 else b"{}"
        if not req_line.startswith("POST /rpc "):
            writer.write(_reply_bytes("404 Not Found", {"error": "not found"}))
        elif _rpc_token and headers.get("authorization") != f"Bearer {_rpc_token}":
            writer.write(_reply_bytes("401 Unauthorized", {"error": "unauthorized"}))
        else:
            req = json.loads(body.decode("utf-8", errors="replace"))
            method = str(req.get("method") or "")
            if not method:
                writer.write(_reply_bytes("400 Bad Request", {"error": "method is required"}))
            else:
                try:
                    res = await call_client(method, req.get("params") if isinstance(req.get("params"), dict) else {}, float(req.get("timeout") or 60.0))
                    writer.write(_reply_bytes("200 OK", {"result": res}))
                except client_proxy.SessionCancelledError as e:
                    writer.write(_reply_bytes("200 OK", {"error": {"message": str(e), "cancelled": True}}))
                except Exception as e:
                    writer.write(_reply_bytes("200 OK", {"error": {"message": str(e)}}))
        await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


async def _start_rpc_server() -> asyncio.AbstractServer | None:
    global _rpc_url, _rpc_token
    _rpc_token = uuid.uuid4().hex
    try:
        srv = await asyncio.start_server(_handle_rpc_conn, "127.0.0.1", 0)
        if srv.sockets:
            _rpc_url = f"http://127.0.0.1:{srv.sockets[0].getsockname()[1]}"
        return srv
    except OSError:
        _rpc_url = ""
        return None


def _image_marker_from_uri(uri: str) -> str:
    if not uri or not uri.lower().startswith("file://"):
        return ""
    local_path = config.file_uri_to_path(uri)
    if os.path.splitext(local_path)[1].lower() not in _ACP_IMAGE_EXTS:
        return ""
    return f'[Attached image "{os.path.basename(local_path)}" is saved at: {local_path}]'


def _utc_iso(ts: float | None = None) -> str:
    dt = (
        datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
        if ts is not None
        else datetime.datetime.now(datetime.timezone.utc)
    )
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _is_abs_path(value: object) -> bool:
    if not isinstance(value, str):
        return False
    if not value or value != value.strip():
        return False
    return os.path.isabs(value) or bool(re.match(r"^[A-Za-z]:[\\/]", value)) or value.startswith("/")


def _session_not_found(sid: object) -> dict[str, object]:
    err: dict[str, object] = {"code": ACP_RESOURCE_NOT_FOUND, "message": "session not found"}
    if isinstance(sid, str) and sid:
        err["data"] = {"sessionId": sid}
    return err


def _parse_system_prompt_param(raw: object) -> str | None:
    """Validate ACP SystemPrompt ({mode: 'append', content: [{type: 'text', text: str}]})."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("systemPrompt must be an object")
    unknown = set(raw.keys()) - {"mode", "content", "_meta"}
    if unknown:
        raise ValueError(f"unsupported systemPrompt keys: {', '.join(sorted(unknown))}")
    mode = raw.get("mode")
    if mode != "append":
        raise ValueError(f"unsupported systemPrompt.mode: {mode!r} (only 'append' is advertised)")
    content = raw.get("content")
    if not isinstance(content, list) or not content:
        raise ValueError("systemPrompt.content must be a non-empty array of text content blocks")
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text" or not isinstance(block.get("text"), str):
            raise ValueError("systemPrompt.content only supports text content blocks")
        parts.append(block["text"])
    joined = "\n\n".join(parts)
    if len(joined) > 65536:
        raise ValueError("systemPrompt.content exceeds maximum length (65536)")
    return joined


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


def _save_media_blob(kind: str, data_b64: str, mime_type: str = "") -> str | None:
    default_mime = "audio/wav" if kind == "audio" else ("image/png" if kind == "image" else "application/octet-stream")
    mime = (mime_type or default_mime).lower()
    default_ext = ".wav" if kind == "audio" else (".png" if kind == "image" else ".bin")
    ext = config.EXT_FOR_MIME.get(mime, default_ext)
    try:
        img_dir = config.private_dir(config.TMP_DIR / "acp-images")
        now = time.time()
        for pat in ("image-*", "audio-*", "blob-*", "img-*"):
            for entry in img_dir.glob(pat):
                if now - entry.stat().st_mtime > 3600.0:
                    entry.unlink(missing_ok=True)
        out_path = img_dir / f"{kind}-{uuid.uuid4().hex[:12]}{ext}"
        out_path.write_bytes(base64.b64decode(data_b64))
        return f'[Attached {kind} "{out_path.name}" is saved at: {out_path}]'
    except (ValueError, OSError):
        return None


def prompt_text(blocks: list, *, cwd: str | None = None, sandbox: bool = False) -> str:
    parts = []
    skill_blocks_seen: set[str] = set()
    skills_by_name: dict[str, skills.Skill] | None = None

    def _get_skills_map() -> dict[str, skills.Skill]:
        nonlocal skills_by_name
        if skills_by_name is None:
            builtin_names = set(commands.REGISTRY.keys())
            skills_by_name = {
                sk.name.lower(): sk
                for sk in skills.discover_skills(cwd)
                if sk.name.lower() not in builtin_names
            }
        return skills_by_name

    for b in blocks or ():
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text":
            parts.append(str(b.get("text") or "").strip())
        elif t == "skill":
            raw_name = str(b.get("name") or "").strip()
            if not raw_name:
                continue
            sk = _get_skills_map().get(raw_name.lower())
            if sk is not None and sk.user_invocable:
                if sk.name.lower() not in skill_blocks_seen:
                    try:
                        block_txt = skills.format_invoked_skill(sk, sandbox=sandbox)
                    except (OSError, ValueError):
                        parts.append(f"(requested skill unavailable: {raw_name})")
                    else:
                        skill_blocks_seen.add(sk.name.lower())
                        parts.append(block_txt)
            else:
                parts.append(f"(requested skill not found: {raw_name})")
        elif t == "resource":
            r = b.get("resource", {})
            if not isinstance(r, dict):
                continue
            uri = str(r.get("uri") or "").strip()
            if isinstance(r.get("text"), str):
                parts.append(f'<file uri="{uri}">\n{r["text"]}\n</file>')
            elif isinstance(r.get("blob"), str) and (saved := _save_media_blob("blob", r["blob"], str(r.get("mimeType") or ""))):
                parts.append(saved)
            elif uri:
                parts.append(_image_marker_from_uri(uri) or f"(attached: {uri})")
        elif t == "resource_link":
            uri = str(b.get("uri") or "").strip()
            if uri:
                parts.append(_image_marker_from_uri(uri) or f"(see {uri})")
        elif t in ("image", "audio"):
            if isinstance(b.get("data"), str):
                mime = str(b.get("mimeType") or ("audio/wav" if t == "audio" else "image/png"))
                if (saved := _save_media_blob(t, b["data"], mime)):
                    parts.append(saved)
            elif (uri := str(b.get("uri") or "").strip()):
                parts.append(_image_marker_from_uri(uri) or f"(see {uri})")
    joined = "\n\n".join(p for p in parts if p).strip()
    if cwd is not None and joined:
        if commands.match_local_command(joined) is not None or runner._COMPACT_CMD_PREFIX_RE.match(joined):
            return joined
        new_match = runner._NEW_CMD_PREFIX_RE.match(joined)
        if new_match:
            prefix = joined[: new_match.end()]
            rest = joined[new_match.end() :]
            expanded_rest, _ = skills.expand_skill_mentions(
                rest,
                _get_skills_map(),
                sandbox=sandbox,
                already_injected=skill_blocks_seen,
            )
            return prefix + expanded_rest
        joined, _ = skills.expand_skill_mentions(
            joined,
            _get_skills_map(),
            sandbox=sandbox,
            already_injected=skill_blocks_seen,
        )
    return joined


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


def _client_supports_compaction() -> bool:
    sess_caps = _client_capabilities.get("session")
    return isinstance(sess_caps, dict) and isinstance(sess_caps.get("compaction"), dict)


def _client_supports_notices() -> bool:
    sess_caps = _client_capabilities.get("session")
    return isinstance(sess_caps, dict) and isinstance(sess_caps.get("notices"), dict)


async def emit_notice(sid: str, severity: str, title: str, description: str | None = None) -> None:
    if not _client_supports_notices() or not title.strip():
        return
    payload: dict[str, object] = {
        "sessionUpdate": "notice",
        "severity": severity,
        "title": title.strip(),
    }
    if description and description.strip():
        payload["description"] = description.strip()
    await notify(sid, payload)


async def _emit_usage_update(sid: str, pressure: compaction.ContextPressure) -> None:
    if pressure.max_tokens <= 0:
        return
    await notify(sid, {
        "sessionUpdate": "usage_update",
        "used": pressure.est_tokens,
        "size": pressure.max_tokens,
        "_meta": {
            "estimated": True,
            "pressurePercent": pressure.percent,
            "zone": pressure.zone,
            "dominant": pressure.dominant or None,
            "softRatio": pressure.soft_ratio,
            "toolCalls": pressure.tool_calls,
            "maxToolCalls": pressure.max_tool_calls,
            "domChars": pressure.dom_chars,
            "maxDomChars": pressure.max_dom_chars,
            "turns": pressure.turns,
            "maxTurns": pressure.max_turns,
        },
    })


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
    ref = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=datetime.timezone.utc)
    if dt <= ref:
        return None
    return dt.astimezone(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_quota_reset_from_message(message: str, *, now: datetime.datetime | None = None) -> str | None:
    """Fast path: parse a future UTC ISO-8601 reset timestamp directly from a Gemini limit message."""
    from agy_gemini.browser import usage

    ref_utc = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=datetime.timezone.utc)
    parsed = usage.parse_reset_time(message, now=ref_utc.astimezone())
    return _future_iso_utc(parsed, now=ref_utc)


def _resolve_quota_reset_at(message: str, *, now: datetime.datetime | None = None) -> str | None:
    """Resolve the future UTC ISO-8601 reset timestamp for a Gemini usage limit error."""
    from agy_gemini.browser import usage

    ref_utc = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=datetime.timezone.utc)

    # 1. Fast path: parse directly from the Gemini limit message/sublabel.
    if (iso := _parse_quota_reset_from_message(message, now=ref_utc)):
        return iso

    # 2. Fallback: force a fresh live read from gemini.google.com/usage so a 90s cache
    # from before the limit hit doesn't hide the newly spent window; fall back to cached
    # data only if the live read fails.
    try:
        snap = usage.fetch_usage(force_refresh=True, timeout=8.0, ensure_running=False, allow_stale=False)
    except Exception:
        try:
            snap = usage.fetch_usage(force_refresh=False, timeout=1.0, ensure_running=False, allow_stale=True)
        except Exception:
            return None
    candidates: list[tuple[datetime.datetime, str]] = []
    for win in snap.windows:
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


class ACPSink(Sink):
    def __init__(self, sid: str) -> None:
        self.sid = sid
        self.error_message: str | None = None
        self.error_code: int | None = None
        self.error_data: dict[str, object] | None = None
        self._plan_only_ids: set = set()
        self._terminal_ids: set = set()

    def supports_compaction_updates(self) -> bool:
        return _client_supports_compaction()

    async def usage_update(self, pressure: compaction.ContextPressure) -> None:
        await _emit_usage_update(self.sid, pressure)

    async def compaction_update(
        self,
        compaction_id: str,
        status: str,
        *,
        summary: str = "",
        error: str = "",
    ) -> None:
        if not _client_supports_compaction():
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
        await notify(self.sid, payload)

    async def progress(self, line: str) -> None:
        is_prog, body = runner.strip_progress(line)
        if not is_prog and _BRIDGE_LOG_RE.match(body) and not _BRIDGE_NOTICE_RE.search(body):
            return
        await text_update(self.sid, "agent_thought_chunk", body + ("\n\n" if is_prog else "\n"))

    async def update(self, text: str) -> None:
        if (cleaned := (text or "").strip()):
            await text_update(self.sid, "agent_message_chunk", cleaned + "\n\n")

    async def tool_start(self, rec: dict) -> None:
        if rec.get("tool") == "update_plan":
            entries = [
                {"content": str(item["content"]),
                 "status": s if (s := str(item.get("status") or "pending").lower()) in ("pending", "in_progress", "completed") else "pending",
                 "priority": pr if (pr := str(item.get("priority") or "medium").lower()) in ("high", "medium", "low") else "medium"}
                for item in ((rec.get("args") or {}).get("entries") or ())
                if isinstance(item, dict) and item.get("content")
            ]
            if entries:
                await notify(self.sid, {"sessionUpdate": "plan", "entries": entries})
            else:
                await notify(self.sid, {"sessionUpdate": "plan", "entries": []})
            self._plan_only_ids.add(rec.get("id"))
            return
        tool_name, raw_input, _ = _unwrap_tool(rec)
        title, locs = tool_title(rec)
        await notify(self.sid, {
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
        await notify(self.sid, {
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
        await notify(self.sid, {
            "sessionUpdate": "tool_call_update", "toolCallId": f"agyg-{rec.get('id')}",
            "status": "completed" if rec.get("ok") else "failed",
            **({"content": content} if (not rec.get("ok") or rec.get("tool") not in ("edit_file", "write_file")) and not had_terminal else {}),
            "rawOutput": raw_output if raw_output is not None else {"preview": preview},
        })

    async def answer(self, text: str, chat: str | None) -> None:
        del chat
        body = text.strip() or "(The model returned an empty answer.)"
        await text_update(self.sid, "agent_message_chunk", body)

    async def failed(self, code: int, hint: str, stderr_tail: list[str], partial: str) -> None:
        self.error_data = None
        if code == runner.USAGE_LIMIT_EXIT:
            messages = (_BRIDGE_LOG_RE.sub("", line, count=1) for line in reversed(stderr_tail))
            self.error_message = next((line.removeprefix("error: ") for line in messages if line.startswith("error: ")), hint)
            self.error_code = ACP_QUOTA_EXCEEDED
            # Fast-path message parsing only here so we never hold turn.lock during CDP fetches.
            resets_at = _parse_quota_reset_from_message(self.error_message)
            if resets_at:
                self.error_data = {"resetsAt": resets_at}
        elif code == runner.GOOGLE_VERIFICATION_EXIT:
            messages = (_BRIDGE_LOG_RE.sub("", line, count=1) for line in reversed(stderr_tail))
            self.error_message = next((line.removeprefix("error: ") for line in messages if line.startswith("error: ")), hint)
            self.error_code = ACP_AUTH_REQUIRED
            self.error_data = {"reason": "verification_required"}
            await emit_notice(self.sid, "warning", "Google verification required", self.error_message)
        else:
            self.error_code = ACP_INTERNAL_ERROR
            self.error_data = {"exitCode": code}
            self.error_message = (
                f"Bridge failed (exit {code}: {hint}). Run `agy-gemini doctor` in a terminal to check the setup.\n\n```\n"
                + "\n".join(stderr_tail) + "\n```"
            )
        if partial.strip():
            await text_update(self.sid, "agent_message_chunk", partial.strip())


async def _replay_session_history(s: Session, *, cwd: str | None = None) -> None:
    """Replay persisted Q&A turns (and compaction boundary if supported) on session/load."""
    hist_cwd = cwd if cwd is not None else s.cwd
    if not hist_cwd:
        return
    replay_summary = compaction.read_summary(hist_cwd, s.id) if (_client_supports_compaction() and s.id) else ""

    async def _emit_replay_compaction() -> None:
        if not replay_summary:
            return
        await notify(s.id, {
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
            await text_update(s.id, "user_message_chunk", q_text)
        if a_text:
            await text_update(s.id, "agent_message_chunk", a_text)
        if replay_summary and not compaction_emitted and qid == target_qid:
            await _emit_replay_compaction()
            compaction_emitted = True
    if replay_summary and not compaction_emitted:
        await _emit_replay_compaction()


def _ensure_server_running() -> bool:
    from agy_gemini.mcp import lifecycle
    return lifecycle.ensure_server_running()


def _close_session_tabs(sid: str | None, session: Session | None) -> None:
    """Close any idle Chrome tab(s) belonging to a closed, deleted, or settled ACP session."""
    chat_url = (session.chat if session else "") or ""
    if not chat_url and sid and valid_sid(str(sid)):
        saved = config.read_json(config.SESS_DIR / f"{sid}.json", None)
        if isinstance(saved, dict):
            chat_url = str(saved.get("chat") or "")
    if not chat_url:
        return
    try:
        chrome.close_chat_tabs(chat_url, skip_targets=config.active_tab_targets())
    except (OSError, ValueError):
        pass


async def handle(msg: dict) -> None:
    mid, method, p = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if not isinstance(p, dict):
        p = {}
    redacted = {k: (f"<{len(v)} servers>" if k == "mcpServers" and isinstance(v, list) else v) for k, v in p.items() if k != "prompt"}
    config.debug(f"<- {method} {json.dumps(redacted)[:300]}")

    async def reply(result=None, error=None) -> None:
        if mid is not None:
            await send({"jsonrpc": "2.0", "id": mid, **({"error": error} if error else {"result": result})})

    global _initialized
    try:
        if method == "initialize":
            _client_info.clear()
            if isinstance(p.get("clientInfo"), dict):
                _client_info.update(p["clientInfo"])
            _client_capabilities.clear()
            if isinstance(p.get("clientCapabilities"), dict):
                _client_capabilities.update(p["clientCapabilities"])
            req_ver = p.get("protocolVersion")
            chosen_ver = (
                req_ver
                if isinstance(req_ver, int) and not isinstance(req_ver, bool) and req_ver in _SUPPORTED_PROTOCOL_VERSIONS
                else max(_SUPPORTED_PROTOCOL_VERSIONS)
            )
            _initialized = True
            await reply({
                "protocolVersion": chosen_ver, "authMethods": [], "agentInfo": AGENT_INFO,
                "agentCapabilities": {
                    "loadSession": True,
                    "promptCapabilities": {"image": True, "audio": True, "embeddedContext": True},
                    "mcpCapabilities": {"http": True, "sse": False},
                    "sessionCapabilities": {
                        "list": {}, "resume": {}, "close": {}, "delete": {}, "title": {}, "systemPrompt": {},
                    },
                },
            })
            return None
        if not _initialized:
            if mid is not None:
                return await reply(error={"code": ACP_INVALID_REQUEST, "message": "connection not initialized; call initialize first"})
            return None
        if "sessionId" in p and not valid_sid(p["sessionId"]):
            return await reply(error={"code": ACP_INVALID_PARAMS, "message": "invalid sessionId"})
        if method == "authenticate":
            await reply({})
        elif method == "session/new":
            raw_cwd = p.get("cwd")
            if raw_cwd is not None and not _is_abs_path(raw_cwd):
                return await reply(error={"code": ACP_INVALID_PARAMS, "message": "cwd must be an absolute path"})
            try:
                sys_prompt = _parse_system_prompt_param(p.get("systemPrompt")) or ""
            except ValueError as e:
                return await reply(error={"code": ACP_INVALID_PARAMS, "message": str(e)})
            mode = config.current_default_mode()
            sid = "agyg-" + uuid.uuid4().hex[:12]
            model = config.current_default_model(mode=mode)
            thought_level = config.current_default_thought_level()
            mcp_servers = [m for m in (p.get("mcpServers") or ()) if isinstance(m, dict)]
            s = Session(id=sid, cwd=raw_cwd or os.getcwd(), mode=mode, model=model,
                        thought_level=thought_level, started=False, system_prompt=sys_prompt,
                        client_kind=_detect_client_kind(mcp_servers), mcp_servers=mcp_servers)
            sessions[sid] = s
            payload = _session_config_payload(s)
            s.save()
            _sync_bridge(s)
            await reply({"sessionId": sid, **payload})
            await _emit_available_commands(sid, cwd=s.cwd)
            await _emit_usage_update(sid, compaction.compute_pressure(s))
        elif method in ("session/load", "session/resume", "unstable_resumeSession"):
            sid = p.get("sessionId")
            raw_cwd = p.get("cwd")
            if raw_cwd is not None and not _is_abs_path(raw_cwd):
                return await reply(error={"code": ACP_INVALID_PARAMS, "message": "cwd must be an absolute path"})
            try:
                sys_prompt = _parse_system_prompt_param(p.get("systemPrompt"))
            except ValueError as e:
                return await reply(error={"code": ACP_INVALID_PARAMS, "message": str(e)})
            s = sessions.get(sid) if sid else None
            exists_on_disk = bool(sid) and Session.exists(sid)
            if not sid or (not exists_on_disk and (not s or not s.proc)):
                return await reply(error=_session_not_found(sid))
            saved_cwd: str | None = None
            if method == "session/load" and exists_on_disk:
                raw_saved = config.read_json(config.SESS_DIR / f"{sid}.json", None)
                if isinstance(raw_saved, dict) and isinstance(raw_saved.get("cwd"), str):
                    saved_cwd = raw_saved["cwd"]
            if (not s or not s.proc) and exists_on_disk:
                s = Session.load(sid, raw_cwd)
            assert s is not None
            if sys_prompt is not None:
                s.system_prompt = sys_prompt
                if exists_on_disk:
                    with config.file_lock(config.SESS_DIR / f"{s.id}.meta.lock", timeout=5):
                        disk = config.read_json(config.SESS_DIR / f"{s.id}.json", None)
                        if isinstance(disk, dict):
                            disk["system_prompt"] = sys_prompt
                            config.write_private(config.SESS_DIR / f"{s.id}.json", json.dumps(disk), fsync=False)
            if isinstance(p.get("mcpServers"), list):
                s.mcp_servers = [m for m in p["mcpServers"] if isinstance(m, dict)]
            s.client_kind = _detect_client_kind(s.mcp_servers)
            sessions[s.id] = s
            _sync_bridge(s)
            if method == "session/load" and not s.proc:
                await _replay_session_history(s, cwd=saved_cwd if saved_cwd is not None else s.cwd)
            before_cfg = (s.mode, s.model, s.thought_level)
            payload = _session_config_payload(s)
            if (s.mode, s.model, s.thought_level) != before_cfg and Session.exists(s.id):
                _persist_session_config(s)
            await reply(payload)
            await _emit_available_commands(s.id, cwd=s.cwd)
            await _emit_usage_update(s.id, compaction.compute_pressure(s))
        elif method == "session/list":
            raw_cwd = p.get("cwd")
            if raw_cwd is not None and raw_cwd != "" and not _is_abs_path(raw_cwd):
                return await reply(error={"code": ACP_INVALID_PARAMS, "message": "cwd must be an absolute path"})
            try:
                offset = _decode_list_cursor(p.get("cursor"))
            except ValueError as e:
                return await reply(error={"code": ACP_INVALID_PARAMS, "message": str(e)})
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
            await reply(res_list)
        elif method in ("session/close", "session/delete"):
            sid = p.get("sessionId")
            if sid:
                _cancel_pending_client_calls(str(sid))
            if (s := sessions.pop(sid, None)):
                runner.cancel(s)
            client_proxy.unregister_bridge(str(sid or ""))
            await asyncio.to_thread(_close_session_tabs, str(sid or ""), s)
            if method == "session/delete" and sid and valid_sid(sid):
                if config.auto_delete_chats_enabled():
                    try:
                        saved = config.read_json(config.SESS_DIR / f"{sid}.json", None)
                        payload = saved if isinstance(saved, dict) else (
                            {"chat": s.chat, "prior_chats": s.prior_chats, "chat_account": s.chat_account or s.account or ""} if s else None
                        )
                        if payload:
                            chats.enqueue_session_chats(payload, reason="session_delete")
                        if await asyncio.to_thread(chats.can_auto_drain):
                            await asyncio.to_thread(chats.spawn_drain_background)
                    except OSError:
                        pass
                try:
                    del_cwd = (s.cwd if s else None) or (saved.get("cwd") if isinstance(saved := config.read_json(config.SESS_DIR / f"{sid}.json", None), dict) else None)
                    if del_cwd:
                        compaction.checkpoint_path(del_cwd, sid).unlink(missing_ok=True)
                except OSError:
                    pass
                for suffix in (".json", ".lock", ".turn.lock", ".meta.lock"):
                    (config.SESS_DIR / f"{sid}{suffix}").unlink(missing_ok=True)
            await reply({})
        elif method == "session/set_title":
            sid = p.get("sessionId")
            s = sessions.get(sid) or (Session.load(sid, None) if Session.exists(sid) else None)
            if not s:
                return await reply(error=_session_not_found(sid))
            raw_title = p.get("title")
            if not isinstance(raw_title, str):
                return await reply(error={"code": ACP_INVALID_PARAMS, "message": "title must be a non-empty string"})
            title = _CTRL_CHARS_RE.sub(" ", raw_title).strip()[:200].strip()
            if not title:
                return await reply(error={"code": ACP_INVALID_PARAMS, "message": "title must be a non-empty string"})
            with config.file_lock(config.SESS_DIR / f"{s.id}.meta.lock", timeout=5):
                disk = config.read_json(config.SESS_DIR / f"{s.id}.json", None)
                if isinstance(disk, dict):
                    disk["title"] = title
                    config.write_private(config.SESS_DIR / f"{s.id}.json", json.dumps(disk), fsync=False)
                    s.title = title
                else:
                    s.title = title
                    s.save()
            await reply({})
            await notify(s.id, {"sessionUpdate": "session_info_update", "title": title, "updatedAt": _utc_iso()})
        elif method == "session/set_config_option":
            sid = p.get("sessionId")
            s = sessions.get(sid)
            if not s:
                return await reply(error=_session_not_found(sid))
            try:
                opts = _apply_config_option(s, str(p.get("configId") or ""), p.get("value"))
            except ValueError as e:
                return await reply(error={"code": ACP_INVALID_PARAMS, "message": str(e)})
            await reply({"configOptions": opts})
        elif method == "session/set_mode":
            sid = p.get("sessionId")
            s = sessions.get(sid)
            if not s:
                return await reply(error=_session_not_found(sid))
            try:
                opts = _apply_config_option(s, "mode", p.get("modeId"))
            except ValueError as e:
                return await reply(error={"code": ACP_INVALID_PARAMS, "message": str(e)})
            await reply({})
            await notify(s.id, {"sessionUpdate": "current_mode_update", "currentModeId": s.mode})
            await notify(s.id, {"sessionUpdate": "config_option_update", "configOptions": opts})
        elif method == "session/set_model":
            sid = p.get("sessionId")
            s = sessions.get(sid)
            if not s:
                return await reply(error=_session_not_found(sid))
            try:
                opts = _apply_config_option(s, "model", p.get("modelId"))
            except ValueError as e:
                return await reply(error={"code": ACP_INVALID_PARAMS, "message": str(e)})
            await reply({})
            await notify(s.id, {"sessionUpdate": "config_option_update", "configOptions": opts})
        elif method == "session/prompt":
            sid = p.get("sessionId")
            s = sessions.get(sid) or (Session.load(sid, None) if Session.exists(sid) else None)
            if not s:
                return await reply(error=_session_not_found(sid))
            sessions[sid] = s
            if s.proc:
                return await reply(error={"code": ACP_SESSION_BUSY, "message": "a task is already running in this session"})
            raw_prompt = p.get("prompt")
            if not isinstance(raw_prompt, list):
                return await reply(error={"code": ACP_INVALID_PARAMS, "message": "prompt must be an array of content blocks"})
            is_sandbox = config.server_settings().get("ACCESS") != "full"
            text = prompt_text(raw_prompt, cwd=s.cwd, sandbox=is_sandbox)
            if not text.strip():
                return await reply({"stopReason": "end_turn"})
            if (local_cmd := commands.match_local_command(text)) is not None:
                cmd, cmd_args = local_cmd
                assert cmd.handler is not None
                output = await cmd.handler(s, cmd_args)
                await text_update(sid, "agent_message_chunk", output)
                return await reply({"stopReason": "end_turn"})
            with config.file_lock(config.SESS_DIR / f"{sid}.turn.lock", blocking=False):
                with config.file_lock(config.SESS_DIR / f"{sid}.meta.lock", timeout=5):
                    if Session.exists(sid):
                        prev_mcp, prev_kind = s.mcp_servers, s.client_kind
                        s = sessions[sid] = Session.load(sid, s.cwd)
                        s.mcp_servers, s.client_kind = prev_mcp, prev_kind or _detect_client_kind(prev_mcp)
                    else:
                        s.client_kind = s.client_kind or _detect_client_kind(s.mcp_servers)
                _sync_bridge(s)
                if not await asyncio.to_thread(_ensure_server_running):
                    return await reply(error={"code": ACP_INTERNAL_ERROR, "message": "AGY-Gemini MCP server did not start. Run agy-gemini doctor for details."})
                sink = ACPSink(sid)
                stop_reason = await runner.run_turn(s, text, sink, persistent_chat=True, defer_housekeeping=True, skip_local_health=True)
            if sink.error_message:
                err_data = dict(sink.error_data) if sink.error_data else {}
                # Run the live usage fallback outside turn.lock so we don't block other turns or hold the lock.
                if sink.error_code == ACP_QUOTA_EXCEEDED and "resetsAt" not in err_data:
                    try:
                        resets_at = await asyncio.wait_for(
                            asyncio.to_thread(_resolve_quota_reset_at, sink.error_message),
                            timeout=10.0,
                        )
                    except asyncio.TimeoutError:
                        resets_at = None
                    if resets_at:
                        err_data["resetsAt"] = resets_at
                err_obj: dict[str, object] = {
                    "code": sink.error_code if sink.error_code is not None else ACP_INTERNAL_ERROR,
                    "message": sink.error_message,
                }
                if err_data:
                    err_obj["data"] = err_data
                return await reply(error=err_obj)
            await reply({"stopReason": stop_reason})
        elif method == "session/cancel":
            sid = str(p.get("sessionId") or "")
            if sid:
                config.mark_session_cancelled(sid)
                _cancel_pending_client_calls(sid)
            if (s := sessions.get(sid)):
                runner.cancel(s)
        elif mid is not None:
            await reply(error={"code": -32601, "message": f"method not found: {method}"})
    except BlockingIOError:
        await reply(error={"code": ACP_SESSION_BUSY, "message": "a task is already running in this session"})
    except Exception as e:
        await reply(error={"code": -32603, "message": f"{type(e).__name__}: {e}"})


async def _serve() -> None:
    global _initialized
    _initialized = False
    rpc_srv, pending = await _start_rpc_server(), set()
    try:
        while (line := await asyncio.to_thread(sys.stdin.readline)):
            if not (line := line.strip()):
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if "method" not in msg:
                _resolve_client_response(msg)
                continue
            t = asyncio.create_task(handle(msg))
            pending.add(t)
            t.add_done_callback(pending.discard)
    finally:
        for s in list(sessions.values()):
            runner.cancel(s)
            client_proxy.unregister_bridge(s.id)
            _close_session_tabs(s.id, s)
        for fut in list(_pending_client_calls.values()):
            if not fut.done():
                fut.cancel()
        _pending_client_calls.clear()
        _pending_client_sids.clear()
        if pending:
            _, not_done = await asyncio.wait(pending, timeout=5)
            for t in not_done:
                t.cancel()
        if rpc_srv is not None:
            rpc_srv.close()
            try:
                await rpc_srv.wait_closed()
            except Exception:
                pass


def serve() -> None:
    utf8_stdio()
    try:
        asyncio.run(_serve())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    serve()
