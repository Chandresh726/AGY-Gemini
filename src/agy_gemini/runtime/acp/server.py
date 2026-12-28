"""ACP (Agent Client Protocol) stdio server built on top of the shared runner."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Awaitable, Callable

from agy_gemini import VERSION
from agy_gemini.browser import chrome
from agy_gemini.core import config
from agy_gemini.core.winplat import utf8_stdio
from agy_gemini.mcp import client_proxy
from agy_gemini.runtime import chats, commands, compaction, runner, skills
from agy_gemini.runtime.acp import config_sync, history, sink
from agy_gemini.runtime.acp.sink import (
    ACP_INTERNAL_ERROR,
    ACP_INVALID_PARAMS,
    ACP_INVALID_REQUEST,
    ACP_QUOTA_EXCEEDED,
    ACP_RESOURCE_NOT_FOUND,
    ACP_SESSION_BUSY,
    ACPSink,
)
from agy_gemini.runtime.runner import Session, valid_sid

AGENT_INFO = {"name": "agy-gemini", "title": "AGY-Gemini", "version": VERSION}
_ACP_IMAGE_EXTS = set(config.MEDIA_EXTS)
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_SUPPORTED_PROTOCOL_VERSIONS = (1,)

_ReplyFn = Callable[..., Awaitable[None]]


def _image_marker_from_uri(uri: str) -> str:
    if not uri or not uri.lower().startswith("file://"):
        return ""
    local_path = config.file_uri_to_path(uri)
    if os.path.splitext(local_path)[1].lower() not in _ACP_IMAGE_EXTS:
        return ""
    return f'[Attached image "{os.path.basename(local_path)}" is saved at: {local_path}]'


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


def _ensure_server_running() -> bool:
    from agy_gemini.mcp import lifecycle
    return lifecycle.ensure_server_running()


def _close_session_tabs(sid: str | None, session: Session | None) -> None:
    """Close any idle Chrome tab(s) belonging to a closed, deleted, or settled ACP session."""
    chat_url = (session.chat if session else "") or ""
    acct_id = (session.chat_account_id if session else "") or ""
    acct_email = (session.chat_account if session else "") or ""
    if (not chat_url or (not acct_id and not acct_email)) and sid and valid_sid(str(sid)):
        saved = config.read_json(config.SESS_DIR / f"{sid}.json", None)
        if isinstance(saved, dict):
            if not chat_url:
                chat_url = str(saved.get("chat") or "")
            if not acct_id:
                acct_id = str(saved.get("chat_account_id") or "")
            if not acct_email:
                acct_email = str(saved.get("chat_account") or "")
    if not chat_url:
        return
    acct_ctx = None
    acct_lookup = acct_id or acct_email
    if acct_lookup:
        from agy_gemini.core import accounts as _accounts

        acct_ctx = _accounts.find_account(acct_lookup)
    try:
        if acct_ctx is not None:
            chrome.close_chat_tabs(chat_url, skip_targets=config.active_tab_targets(account_id=acct_ctx.id), acct=acct_ctx)
        else:
            chrome.close_chat_tabs(chat_url, skip_targets=config.active_tab_targets())
    except (OSError, ValueError):
        pass


def _persist_system_prompt(sid: str, sys_prompt: str) -> None:
    """Persist updated system_prompt on disk under meta.lock without replacing live Session."""
    with config.file_lock(config.SESS_DIR / f"{sid}.meta.lock", timeout=5):
        disk = config.read_json(config.SESS_DIR / f"{sid}.json", None)
        if isinstance(disk, dict):
            disk["system_prompt"] = sys_prompt
            config.write_private(config.SESS_DIR / f"{sid}.json", json.dumps(disk), fsync=False)


def _persist_session_title(s: Session, title: str) -> None:
    """Persist title under meta.lock and update live Session.title in-place (never replace sessions[s.id])."""
    with config.file_lock(config.SESS_DIR / f"{s.id}.meta.lock", timeout=5):
        disk = config.read_json(config.SESS_DIR / f"{s.id}.json", None)
        if isinstance(disk, dict):
            disk["title"] = title
            config.write_private(config.SESS_DIR / f"{s.id}.json", json.dumps(disk), fsync=False)
            s.title = title
        else:
            s.title = title
            s.save()


class ACPServer:
    """Stateful ACP JSON-RPC server encapsulating sessions, client RPC state, and method handlers."""

    # Class defaults mirror initial values so delattr() cleanly restores defaults if patched.
    _initialized: bool = True
    _next_client_id: int = 1000
    _rpc_url: str = ""
    _rpc_token: str = ""

    def __init__(self) -> None:
        self.out_lock = asyncio.Lock()
        self.sessions: dict[str, Session] = {}
        self._client_info: dict = {}
        self._client_capabilities: dict = {}
        # True by default for direct unit-test calls to handle(); _serve() resets to False per connection.
        self._initialized: bool = True
        self._pending_client_calls: dict[int, asyncio.Future] = {}
        self._pending_client_sids: dict[int, str] = {}
        self._next_client_id: int = 1000
        self._rpc_url: str = ""
        self._rpc_token: str = ""

    def _detect_client_kind(self, mcp_servers: list | None = None) -> str:
        del mcp_servers
        raw = str(self._client_info.get("name") or self._client_info.get("title") or "").strip().lower()
        return re.sub(r"[^a-z0-9]+", "-", raw).strip("-") or "generic"

    def _sync_bridge(self, s: Session, *, refresh: bool = False) -> None:
        client_proxy.register_bridge(
            s.id, cwd=s.cwd, client_kind=s.client_kind, client_capabilities=self._client_capabilities,
            mcp_servers=s.mcp_servers, rpc_url=self._rpc_url, rpc_token=self._rpc_token)
        if s.mcp_servers:
            snap = list(s.mcp_servers)
            ck = s.client_kind
            threading.Thread(
                target=lambda: client_proxy.discover_client_tools(
                    bridge={"mcp_servers": snap, "client_kind": ck}, refresh=refresh,
                ),
                daemon=True,
            ).start()

    async def send(self, msg: dict) -> None:
        async with self.out_lock:
            sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    async def notify(self, sid: str, update: dict) -> None:
        await self.send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": update}})

    async def text_update(self, sid: str, kind: str, text: str) -> None:
        await self.notify(sid, {"sessionUpdate": kind, "content": {"type": "text", "text": text}})

    def _client_supports_skills(self) -> bool:
        sess_caps = self._client_capabilities.get("session")
        if not isinstance(sess_caps, dict):
            return False
        cmds_caps = sess_caps.get("commands")
        return isinstance(cmds_caps, dict) and cmds_caps.get("skill") is not None

    def _client_supports_compaction(self) -> bool:
        sess_caps = self._client_capabilities.get("session")
        return isinstance(sess_caps, dict) and isinstance(sess_caps.get("compaction"), dict)

    def _client_supports_notices(self) -> bool:
        sess_caps = self._client_capabilities.get("session")
        return isinstance(sess_caps, dict) and isinstance(sess_caps.get("notices"), dict)

    async def emit_notice(self, sid: str, severity: str, title: str, description: str | None = None) -> None:
        if not self._client_supports_notices() or not title.strip():
            return
        payload: dict[str, object] = {
            "sessionUpdate": "notice",
            "severity": severity,
            "title": title.strip(),
        }
        if description and description.strip():
            payload["description"] = description.strip()
        await self.notify(sid, payload)

    async def _emit_available_commands(self, sid: str, cwd: str | None = None) -> None:
        is_sandbox = config.server_settings().get("ACCESS") != "full"
        await self.notify(sid, {
            "sessionUpdate": "available_commands_update",
            "availableCommands": commands.available_commands_payload(
                cwd=cwd,
                native_skills=self._client_supports_skills(),
                sandbox=is_sandbox,
            ),
        })

    async def _emit_usage_update(self, sid: str, pressure: compaction.ContextPressure) -> None:
        if pressure.max_tokens <= 0:
            return
        await self.notify(sid, {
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
            },
        })

    async def call_client(self, method: str, params: dict | None = None, timeout: float = 60.0):
        self._next_client_id += 1
        cid = self._next_client_id
        fut = asyncio.get_running_loop().create_future()
        self._pending_client_calls[cid] = fut
        sid = str((params or {}).get("sessionId") or "")
        if sid:
            self._pending_client_sids[cid] = sid
        try:
            await self.send({"jsonrpc": "2.0", "id": cid, "method": method, "params": params or {}})
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending_client_calls.pop(cid, None)
            self._pending_client_sids.pop(cid, None)

    def _cancel_pending_client_calls(self, sid: str) -> None:
        if not sid:
            return
        for cid, call_sid in list(self._pending_client_sids.items()):
            if call_sid == sid:
                self._pending_client_sids.pop(cid, None)
                fut = self._pending_client_calls.pop(cid, None)
                if fut is not None and not fut.done():
                    fut.set_exception(client_proxy.SessionCancelledError("session cancelled"))

    def _resolve_client_response(self, msg: dict) -> bool:
        cid = msg.get("id")
        if cid is None or cid not in self._pending_client_calls:
            return False
        self._pending_client_sids.pop(cid, None)
        fut = self._pending_client_calls.pop(cid)
        if not fut.done():
            if msg.get("error") is not None:
                err = msg["error"]
                fut.set_exception(RuntimeError(str(err.get("message") if isinstance(err, dict) else err)))
            else:
                fut.set_result(msg.get("result"))
        return True

    async def _handle_rpc_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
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
            elif self._rpc_token and headers.get("authorization") != f"Bearer {self._rpc_token}":
                writer.write(_reply_bytes("401 Unauthorized", {"error": "unauthorized"}))
            else:
                req = json.loads(body.decode("utf-8", errors="replace"))
                method = str(req.get("method") or "")
                if not method:
                    writer.write(_reply_bytes("400 Bad Request", {"error": "method is required"}))
                else:
                    try:
                        res = await self.call_client(
                            method,
                            req.get("params") if isinstance(req.get("params"), dict) else {},
                            float(req.get("timeout") or 60.0),
                        )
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

    async def _start_rpc_server(self) -> asyncio.AbstractServer | None:
        self._rpc_token = uuid.uuid4().hex
        try:
            srv = await asyncio.start_server(self._handle_rpc_conn, "127.0.0.1", 0)
            if srv.sockets:
                self._rpc_url = f"http://127.0.0.1:{srv.sockets[0].getsockname()[1]}"
            return srv
        except OSError:
            self._rpc_url = ""
            return None

    # --- Per-method JSON-RPC handlers ---

    async def _handle_initialize(self, p: dict, reply: _ReplyFn) -> None:
        self._client_info.clear()
        if isinstance(p.get("clientInfo"), dict):
            self._client_info.update(p["clientInfo"])
        self._client_capabilities.clear()
        if isinstance(p.get("clientCapabilities"), dict):
            self._client_capabilities.update(p["clientCapabilities"])
        req_ver = p.get("protocolVersion")
        chosen_ver = (
            req_ver
            if isinstance(req_ver, int) and not isinstance(req_ver, bool) and req_ver in _SUPPORTED_PROTOCOL_VERSIONS
            else max(_SUPPORTED_PROTOCOL_VERSIONS)
        )
        self._initialized = True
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

    async def _handle_authenticate(self, p: dict, reply: _ReplyFn) -> None:
        del p
        await reply({})

    async def _handle_session_new(self, p: dict, reply: _ReplyFn) -> None:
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
        s = Session(
            id=sid, cwd=raw_cwd or os.getcwd(), mode=mode, model=model,
            thought_level=thought_level, started=False, system_prompt=sys_prompt,
            client_kind=self._detect_client_kind(mcp_servers), mcp_servers=mcp_servers,
        )
        self.sessions[sid] = s
        payload = config_sync._session_config_payload(s)
        s.save()
        self._sync_bridge(s)
        await reply({"sessionId": sid, **payload})
        await self._emit_available_commands(sid, cwd=s.cwd)
        await self._emit_usage_update(sid, compaction.compute_pressure(s))

    async def _handle_session_load_or_resume(self, method: str, p: dict, reply: _ReplyFn) -> None:
        sid = p.get("sessionId")
        raw_cwd = p.get("cwd")
        if raw_cwd is not None and not _is_abs_path(raw_cwd):
            return await reply(error={"code": ACP_INVALID_PARAMS, "message": "cwd must be an absolute path"})
        try:
            sys_prompt = _parse_system_prompt_param(p.get("systemPrompt"))
        except ValueError as e:
            return await reply(error={"code": ACP_INVALID_PARAMS, "message": str(e)})
        s = self.sessions.get(sid) if sid else None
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
                await asyncio.to_thread(_persist_system_prompt, s.id, sys_prompt)
        if isinstance(p.get("mcpServers"), list):
            s.mcp_servers = [m for m in p["mcpServers"] if isinstance(m, dict)]
        s.client_kind = self._detect_client_kind(s.mcp_servers)
        self.sessions[s.id] = s
        self._sync_bridge(s)
        if method == "session/load" and not s.proc:
            await history._replay_session_history(s, cwd=saved_cwd if saved_cwd is not None else s.cwd, server=self)
        before_cfg = (s.mode, s.model, s.thought_level)
        payload = config_sync._session_config_payload(s)
        if (s.mode, s.model, s.thought_level) != before_cfg and Session.exists(s.id):
            await asyncio.to_thread(config_sync._persist_session_config, s)
        await reply(payload)
        await self._emit_available_commands(s.id, cwd=s.cwd)
        await self._emit_usage_update(s.id, compaction.compute_pressure(s))

    async def _handle_session_list(self, p: dict, reply: _ReplyFn) -> None:
        raw_cwd = p.get("cwd")
        if raw_cwd is not None and raw_cwd != "" and not _is_abs_path(raw_cwd):
            return await reply(error={"code": ACP_INVALID_PARAMS, "message": "cwd must be an absolute path"})
        try:
            offset = history._decode_list_cursor(p.get("cursor"))
        except ValueError as e:
            return await reply(error={"code": ACP_INVALID_PARAMS, "message": str(e)})
        res_list = await asyncio.to_thread(history.list_sessions, raw_cwd, offset)
        await reply(res_list)

    async def _handle_session_close_or_delete(self, method: str, p: dict, reply: _ReplyFn) -> None:
        sid = p.get("sessionId")
        if sid:
            self._cancel_pending_client_calls(str(sid))
        if (s := self.sessions.pop(sid, None)):
            runner.cancel(s)
        client_proxy.unregister_bridge(str(sid or ""))
        await asyncio.to_thread(_close_session_tabs, str(sid or ""), s)
        if method == "session/delete" and sid and valid_sid(sid):
            if config.auto_delete_chats_enabled():
                try:
                    saved = config.read_json(config.SESS_DIR / f"{sid}.json", None)
                    payload = saved if isinstance(saved, dict) else (
                        {
                            "chat": s.chat,
                            "prior_chats": s.prior_chats,
                            "chat_account": s.chat_account or s.account or "",
                            "chat_account_id": s.chat_account_id,
                        }
                        if s
                        else None
                    )
                    if payload:
                        chats.enqueue_session_chats(payload, reason="session_delete")
                    acct_for_drain = None
                    if isinstance(payload, dict):
                        acct_lookup = str(payload.get("chat_account_id") or payload.get("chat_account") or "").strip()
                        if acct_lookup:
                            from agy_gemini.core import accounts as _accounts

                            acct_for_drain = _accounts.find_account(acct_lookup)
                    can_drain = (
                        await asyncio.to_thread(chats.can_auto_drain, acct=acct_for_drain)
                        if acct_for_drain is not None
                        else await asyncio.to_thread(chats.can_auto_drain)
                    )
                    if can_drain:
                        await asyncio.to_thread(chats.spawn_drain_background)
                except OSError:
                    pass
            try:
                del_cwd = (s.cwd if s else None) or (
                    saved.get("cwd") if isinstance(saved := config.read_json(config.SESS_DIR / f"{sid}.json", None), dict) else None
                )
                if del_cwd:
                    compaction.checkpoint_path(del_cwd, sid).unlink(missing_ok=True)
            except OSError:
                pass
            for suffix in (".json", ".lock", ".turn.lock", ".meta.lock"):
                (config.SESS_DIR / f"{sid}{suffix}").unlink(missing_ok=True)
        await reply({})

    async def _handle_session_set_title(self, p: dict, reply: _ReplyFn) -> None:
        sid = p.get("sessionId")
        s = self.sessions.get(sid) or (Session.load(sid, None) if Session.exists(sid) else None)
        if not s:
            return await reply(error=_session_not_found(sid))
        raw_title = p.get("title")
        if not isinstance(raw_title, str):
            return await reply(error={"code": ACP_INVALID_PARAMS, "message": "title must be a non-empty string"})
        title = _CTRL_CHARS_RE.sub(" ", raw_title).strip()[:200].strip()
        if not title:
            return await reply(error={"code": ACP_INVALID_PARAMS, "message": "title must be a non-empty string"})
        await asyncio.to_thread(_persist_session_title, s, title)
        await reply({})
        await self.notify(s.id, {"sessionUpdate": "session_info_update", "title": title, "updatedAt": history._utc_iso()})

    async def _handle_session_set_config_option(self, p: dict, reply: _ReplyFn) -> None:
        sid = p.get("sessionId")
        s = self.sessions.get(sid)
        if not s:
            return await reply(error=_session_not_found(sid))
        try:
            opts = await asyncio.to_thread(config_sync._apply_config_option, s, str(p.get("configId") or ""), p.get("value"))
        except ValueError as e:
            return await reply(error={"code": ACP_INVALID_PARAMS, "message": str(e)})
        await reply({"configOptions": opts})

    async def _handle_session_set_mode(self, p: dict, reply: _ReplyFn) -> None:
        sid = p.get("sessionId")
        s = self.sessions.get(sid)
        if not s:
            return await reply(error=_session_not_found(sid))
        try:
            opts = await asyncio.to_thread(config_sync._apply_config_option, s, "mode", p.get("modeId"))
        except ValueError as e:
            return await reply(error={"code": ACP_INVALID_PARAMS, "message": str(e)})
        await reply({})
        await self.notify(s.id, {"sessionUpdate": "current_mode_update", "currentModeId": s.mode})
        await self.notify(s.id, {"sessionUpdate": "config_option_update", "configOptions": opts})

    async def _handle_session_set_model(self, p: dict, reply: _ReplyFn) -> None:
        sid = p.get("sessionId")
        s = self.sessions.get(sid)
        if not s:
            return await reply(error=_session_not_found(sid))
        try:
            opts = await asyncio.to_thread(config_sync._apply_config_option, s, "model", p.get("modelId"))
        except ValueError as e:
            return await reply(error={"code": ACP_INVALID_PARAMS, "message": str(e)})
        await reply({})
        await self.notify(s.id, {"sessionUpdate": "config_option_update", "configOptions": opts})

    def _reload_session_under_meta_lock(self, sid: str, s: Session) -> Session:
        with config.file_lock(config.SESS_DIR / f"{sid}.meta.lock", timeout=5):
            if Session.exists(sid):
                prev_mcp, prev_kind = s.mcp_servers, s.client_kind
                s = Session.load(sid, s.cwd)
                s.mcp_servers, s.client_kind = prev_mcp, prev_kind or self._detect_client_kind(prev_mcp)
            else:
                s.client_kind = s.client_kind or self._detect_client_kind(s.mcp_servers)
        return s

    async def _handle_session_prompt(self, p: dict, reply: _ReplyFn) -> None:
        sid = p.get("sessionId")
        s = self.sessions.get(sid) or (Session.load(sid, None) if Session.exists(sid) else None)
        if not s:
            return await reply(error=_session_not_found(sid))
        self.sessions[sid] = s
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
            await self.text_update(sid, "agent_message_chunk", output)
            return await reply({"stopReason": "end_turn"})
        with config.file_lock(config.SESS_DIR / f"{sid}.turn.lock", blocking=False):
            s = self.sessions[sid] = await asyncio.to_thread(self._reload_session_under_meta_lock, sid, s)
            self._sync_bridge(s)
            if not await asyncio.to_thread(_ensure_server_running):
                return await reply(error={
                    "code": ACP_INTERNAL_ERROR,
                    "message": "AGY-Gemini MCP server did not start. Run agy-gemini doctor for details.",
                })
            turn_sink = ACPSink(sid, server=self)
            stop_reason = await runner.run_turn(
                s, text, turn_sink, persistent_chat=True, defer_housekeeping=True, skip_local_health=True,
            )
        if turn_sink.error_message:
            err_data = dict(turn_sink.error_data) if turn_sink.error_data else {}
            # Run the live usage fallback outside turn.lock so we don't block other turns or hold the lock.
            if turn_sink.error_code == ACP_QUOTA_EXCEEDED and "resetsAt" not in err_data:
                try:
                    pinned_acct = (s.account or "").strip() or None
                    resets_at = await asyncio.wait_for(
                        asyncio.to_thread(sink._resolve_quota_reset_at, turn_sink.error_message, acct=pinned_acct),
                        timeout=10.0,
                    )
                except TimeoutError:
                    resets_at = None
                if resets_at:
                    err_data["resetsAt"] = resets_at
            err_obj: dict[str, object] = {
                "code": turn_sink.error_code if turn_sink.error_code is not None else ACP_INTERNAL_ERROR,
                "message": turn_sink.error_message,
            }
            if err_data:
                err_obj["data"] = err_data
            return await reply(error=err_obj)
        await reply({"stopReason": stop_reason})

    async def _handle_session_cancel(self, p: dict, reply: _ReplyFn) -> None:
        del reply
        sid = str(p.get("sessionId") or "")
        if sid:
            config.mark_session_cancelled(sid)
            self._cancel_pending_client_calls(sid)
        if (s := self.sessions.get(sid)):
            runner.cancel(s)

    async def handle(self, msg: dict) -> None:
        mid, method, p = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if not isinstance(p, dict):
            p = {}
        redacted = {k: (f"<{len(v)} servers>" if k == "mcpServers" and isinstance(v, list) else v) for k, v in p.items() if k != "prompt"}
        config.debug(f"<- {method} {json.dumps(redacted)[:300]}")

        async def reply(result=None, error=None) -> None:
            if mid is not None:
                await self.send({"jsonrpc": "2.0", "id": mid, **({"error": error} if error else {"result": result})})

        try:
            if method == "initialize":
                await self._handle_initialize(p, reply)
                return None
            if not self._initialized:
                if mid is not None:
                    return await reply(error={"code": ACP_INVALID_REQUEST, "message": "connection not initialized; call initialize first"})
                return None
            if "sessionId" in p and not valid_sid(p["sessionId"]):
                return await reply(error={"code": ACP_INVALID_PARAMS, "message": "invalid sessionId"})
            if method == "authenticate":
                await self._handle_authenticate(p, reply)
            elif method == "session/new":
                await self._handle_session_new(p, reply)
            elif method in ("session/load", "session/resume", "unstable_resumeSession"):
                await self._handle_session_load_or_resume(method, p, reply)
            elif method == "session/list":
                await self._handle_session_list(p, reply)
            elif method in ("session/close", "session/delete"):
                await self._handle_session_close_or_delete(method, p, reply)
            elif method == "session/set_title":
                await self._handle_session_set_title(p, reply)
            elif method == "session/set_config_option":
                await self._handle_session_set_config_option(p, reply)
            elif method == "session/set_mode":
                await self._handle_session_set_mode(p, reply)
            elif method == "session/set_model":
                await self._handle_session_set_model(p, reply)
            elif method == "session/prompt":
                await self._handle_session_prompt(p, reply)
            elif method == "session/cancel":
                await self._handle_session_cancel(p, reply)
            elif mid is not None:
                await reply(error={"code": -32601, "message": f"method not found: {method}"})
        except BlockingIOError:
            await reply(error={"code": ACP_SESSION_BUSY, "message": "a task is already running in this session"})
        except Exception as e:
            await reply(error={"code": -32603, "message": f"{type(e).__name__}: {e}"})

    async def _serve(self) -> None:
        self._initialized = False
        rpc_srv, pending = await self._start_rpc_server(), set()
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
                    self._resolve_client_response(msg)
                    continue
                t = asyncio.create_task(self.handle(msg))
                pending.add(t)
                t.add_done_callback(pending.discard)
        finally:
            for s in list(self.sessions.values()):
                runner.cancel(s)
                client_proxy.unregister_bridge(s.id)
                await asyncio.to_thread(_close_session_tabs, s.id, s)
            for fut in list(self._pending_client_calls.values()):
                if not fut.done():
                    fut.cancel()
            self._pending_client_calls.clear()
            self._pending_client_sids.clear()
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

    def serve(self) -> None:
        utf8_stdio()
        try:
            asyncio.run(self._serve())
        except KeyboardInterrupt:
            pass


_default_server = ACPServer()

if __name__ == "__main__":
    _default_server.serve()
