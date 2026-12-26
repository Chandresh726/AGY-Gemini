"""ProxyMCPServer: native ACP client tool flattening and thread-safe proxied route dispatch."""

from __future__ import annotations

import asyncio
import copy
import json
import re
import sys
import threading
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import (
    AudioContent,
    CallToolResult,
    ImageContent,
    TextContent,
    ToolAnnotations,
)
from mcp.types import Tool as MCPTool

from agy_gemini.core import config
from agy_gemini.mcp import activity as act
from agy_gemini.mcp import client_proxy, confinement

_RAW_OUTPUT_MAX = 16_000
_UI_METADATA_KEYS = ("htmlRender", "toolIcon", "message", "value")


def _srv():
    return sys.modules.get("agy_gemini.mcp.server")


def _cfg(name: str, default: Any = None) -> Any:
    srv = _srv()
    return getattr(srv, name, default) if srv is not None else default


def _extract_raw_output(res: dict, text_parts: list[str]):
    candidate = res.get("structuredContent")
    if candidate is None:
        for chunk in reversed(text_parts):
            s = chunk.strip()
            if not s or s[0] not in "{[":
                continue
            try:
                parsed = json.loads(s)
            except (ValueError, TypeError):
                continue
            if isinstance(parsed, (dict, list)):
                candidate = parsed
                break
    if not isinstance(candidate, (dict, list)):
        return None
    try:
        encoded = json.dumps(candidate, ensure_ascii=False)
    except (TypeError, ValueError):
        return None
    if len(encoded) <= _RAW_OUTPUT_MAX:
        return candidate
    if isinstance(candidate, dict):
        slim = {k: candidate[k] for k in _UI_METADATA_KEYS if k in candidate}
        if slim and len(json.dumps(slim, ensure_ascii=False)) <= _RAW_OUTPUT_MAX:
            return slim
    return None


def _build_client_tool_result(res: dict) -> tuple[list, str, object]:
    contents: list = []
    text_parts: list[str] = []
    preview_parts: list[str] = []
    for item in (res.get("content") if isinstance(res.get("content"), list) else ()):
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "text" and isinstance(item.get("text"), str):
            text_parts.append(item["text"])
            preview_parts.append(item["text"])
            contents.append(TextContent(type="text", text=act._truncate(item["text"])))
        elif itype == "image" and isinstance(item.get("data"), str) and isinstance(item.get("mimeType"), str):
            contents.append(ImageContent(type="image", data=item["data"], mimeType=item["mimeType"]))
            preview_parts.append(f"[image: {item['mimeType']}]")
        elif itype == "audio" and isinstance(item.get("data"), str) and isinstance(item.get("mimeType"), str):
            contents.append(AudioContent(type="audio", data=item["data"], mimeType=item["mimeType"]))
            preview_parts.append(f"[audio: {item['mimeType']}]")
        else:
            dumped = json.dumps(item, ensure_ascii=False)
            preview_parts.append(dumped)
            contents.append(TextContent(type="text", text=act._truncate(dumped)))
    if res.get("structuredContent") is not None and not contents:
        dumped = json.dumps(res["structuredContent"], ensure_ascii=False, indent=2)
        preview_parts.append(dumped)
        contents.append(TextContent(type="text", text=act._truncate(dumped)))
    if not contents:
        dumped = json.dumps(res, ensure_ascii=False, indent=2)
        preview_parts.append(dumped)
        contents.append(TextContent(type="text", text=act._truncate(dumped)))
    preview = act._truncate("\n".join(preview_parts))
    return contents, preview, _extract_raw_output(res, text_parts)


def _inject_session_id_schema(schema: dict | None, key: str = "session_id") -> dict:
    base = copy.deepcopy(schema) if isinstance(schema, dict) else {"type": "object", "properties": {}}
    base.setdefault("type", "object")
    props = base.get("properties")
    if not isinstance(props, dict):
        props = base["properties"] = {}
    props.setdefault(key, {"type": "string", "description": "AGY-Gemini session ID from the prompt header ([qN | sid: <sid> | ...])."})
    return base


def _with_session_id_param(tool: MCPTool) -> MCPTool:
    field = "input_schema" if "input_schema" in getattr(type(tool), "model_fields", {}) else "inputSchema"
    return tool.model_copy(update={field: _inject_session_id_schema(getattr(tool, field, None), key="session_id")})


def _should_expose_direct(item: dict, *, client_kinds: set[str]) -> bool:
    native = item.get("native")
    return client_proxy.is_direct_server(
        str(item.get("server") or ""),
        mode=str(_cfg("PROXY_DIRECT_MODE", "auto")),
        direct_names=set(_cfg("PROXY_DIRECT_SERVERS", set())),
        client_kinds=client_kinds,
        native=native if isinstance(native, bool) else None,
    )


def _resolve_client_bridge(project: str = ".", *, sid: str = "", allow_ambiguous: bool = True) -> dict | None:
    target = ""
    if project and project.strip() not in (".", ""):
        resolve_fn = _cfg("resolve", confinement.resolve)
        try:
            target = resolve_fn(project)
        except Exception:
            target = project
    return client_proxy.resolve_bridge(
        target,
        sid=(sid or act._current_turn_sid.get() or "").strip(),
        allow_ambiguous=allow_ambiguous,
    )


def _require_bridge(
    project: str,
    *,
    sid: str = "",
    sid_key: str = "session_id",
    tool_label: str,
    missing_detail: str = "",
    require_mcp: bool = False,
) -> dict | None:
    eff_sid = (sid or act._current_turn_sid.get() or "").strip()
    br = _resolve_client_bridge(project, sid=eff_sid, allow_ambiguous=False)
    if not br and not eff_sid and require_mcp:
        br = client_proxy.resolve_bridge("", allow_ambiguous=False)
    if br and (not require_mcp or br.get("mcp_servers")):
        return br
    if eff_sid:
        if require_mcp:
            raise RuntimeError(f"No active ACP client session found for {sid_key}={eff_sid!r} {missing_detail}.".strip())
        return None
    if _resolve_client_bridge(project, allow_ambiguous=True) or (
        require_mcp and client_proxy.resolve_bridge("", allow_ambiguous=True)
    ):
        raise RuntimeError(
            f"Multiple active ACP client sessions share this workspace; pass {sid_key} from the prompt header "
            f"([qN | sid: <sid> | ...]) when calling {tool_label!r}."
        )
    if require_mcp:
        raise RuntimeError(f"No active ACP client session {missing_detail}.".strip())
    return None


class ProxyMCPServer(MCPServer):
    """MCPServer that flattens native ACP client tools directly and routes external MCP servers via mcp_search/mcp_call."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._proxied_routes: dict[str, tuple[str, str, str]] = {}
        self._routes_lock = threading.Lock()

    def _build_proxied_tools(self, native_names: set[str]) -> list[MCPTool]:
        bridges = client_proxy.active_bridges()
        client_kinds = {
            str(br.get("client_kind") or "").strip()
            for br in bridges.values()
            if isinstance(br, dict) and str(br.get("client_kind") or "").strip()
        }
        proxied, routes, used = [], {}, set(native_names)
        for item in client_proxy.discover_client_tools():
            if not _should_expose_direct(item, client_kinds=client_kinds):
                continue
            orig = str(item.get("name") or "").strip()
            srv = str(item.get("server") or "mcp").strip() or "mcp"
            if not orig:
                continue
            exposed = orig if orig not in used else f"{re.sub(r'[^A-Za-z0-9_]+', '_', srv).strip('_') or 'client'}__{orig}"
            if exposed in used:
                continue
            used.add(exposed)
            raw_schema = item.get("inputSchema")
            raw_props = (raw_schema.get("properties") or {}) if isinstance(raw_schema, dict) else {}
            sid_key = "agy_session_id" if isinstance(raw_props, dict) and "session_id" in raw_props else "session_id"
            routes[exposed] = (srv, orig, sid_key)
            desc = str(item.get("description") or "").strip()
            proxied.append(
                MCPTool(
                    name=exposed,
                    description=f"[{srv}] {desc or orig}",
                    input_schema=_inject_session_id_schema(raw_schema if isinstance(raw_schema, dict) else None, key=sid_key),
                    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True),
                )
            )
        with self._routes_lock:
            if routes or not bridges:
                self._proxied_routes = routes
        return proxied

    async def list_tools(self) -> list[MCPTool]:
        native = [_with_session_id_param(t) for t in await super().list_tools()]
        proxied = await asyncio.to_thread(self._build_proxied_tools, {t.name for t in native})
        return [*native, *proxied]

    @staticmethod
    def _pop_turn_sid(arguments: dict, key: str) -> tuple[dict, str]:
        args = dict(arguments) if isinstance(arguments, dict) else {}
        sid = str(args.pop(key, "") or "").strip()
        if sid and config.is_session_cancelled(sid):
            raise ToolError("This turn was cancelled by the user. Stop immediately and do not invoke further tools.")
        return args, sid

    async def _dispatch_client_tool(
        self,
        *,
        activity_tool: str,
        activity_args: dict,
        srv_name: str,
        orig_name: str,
        tool_args: dict,
        sid: str,
        sid_key: str,
    ) -> CallToolResult:
        call_id = await asyncio.to_thread(act._tool_begin, activity_tool, activity_args)
        try:
            hint = next(
                (
                    str(tool_args[k]).strip()
                    for k in ("project", "cwd", "workdir", "path")
                    if isinstance(tool_args.get(k), str) and tool_args[k].strip()
                ),
                "",
            )
            br = await asyncio.to_thread(
                _require_bridge,
                hint,
                sid=sid,
                sid_key=sid_key,
                tool_label=activity_tool,
                missing_detail=f"providing {orig_name!r}" + (f" (server {srv_name!r})" if srv_name else ""),
                require_mcp=True,
            )
            resolved_srv = srv_name
            if not resolved_srv:
                _, inv_tools = await asyncio.to_thread(client_proxy.discover_client_inventory, bridge=br)
                matches = list(
                    dict.fromkeys(
                        str(t.get("server") or "").strip()
                        for t in inv_tools
                        if str(t.get("name") or "").strip() == orig_name and str(t.get("server") or "").strip()
                    )
                )
                if not matches:
                    raise ToolError(f"Tool {orig_name!r} was not found on any attached client MCP server. Call mcp_search first.")
                if len(matches) > 1:
                    raise ToolError(
                        f"Tool {orig_name!r} exists on multiple MCP servers ({', '.join(matches)}). "
                        f"Pass server=<name> to disambiguate."
                    )
                resolved_srv = matches[0]
            res = await asyncio.to_thread(client_proxy.call_tool, br, orig_name, tool_args, server=resolved_srv)
            contents, preview_text, raw_output = _build_client_tool_result(res)
            is_err = bool(res.get("isError"))
            extra = {"raw_output": raw_output} if raw_output is not None else {}
            await asyncio.to_thread(
                act._emit_activity,
                id=call_id,
                tool=activity_tool,
                phase="end",
                ok=not is_err,
                preview=preview_text[:2000],
                result_chars=len(preview_text),
                **extra,
            )
            return CallToolResult(content=contents, is_error=is_err)
        except BaseException as exc:
            wrapped = await asyncio.to_thread(act._log_tool_fail, call_id, activity_tool, exc)
            if wrapped is not None:
                raise wrapped from exc
            raise

    async def call_tool(self, name: str, arguments: dict, context=None):
        if name == "mcp_call":
            args, sid = self._pop_turn_sid(arguments, "session_id")
            tok = act._current_turn_sid.set(sid)
            try:
                orig_name = str(args.get("name") or "").strip()
                if not orig_name:
                    raise ToolError("name is required (exact MCP tool name from mcp_search).")
                srv_name = str(args.get("server") or "").strip()
                raw_inner = args.get("arguments")
                if raw_inner is None:
                    tool_args: dict = {}
                elif isinstance(raw_inner, dict):
                    tool_args = dict(raw_inner)
                else:
                    raise ToolError("arguments must be a JSON object.")
                act_args = {"name": orig_name, "arguments": tool_args, **({"server": srv_name} if srv_name else {})}
                return await self._dispatch_client_tool(
                    activity_tool="mcp_call",
                    activity_args=act_args,
                    srv_name=srv_name,
                    orig_name=orig_name,
                    tool_args=tool_args,
                    sid=sid,
                    sid_key="session_id",
                )
            finally:
                act._current_turn_sid.reset(tok)
        if self._tool_manager.get_tool(name) is not None:
            args, sid = self._pop_turn_sid(arguments, "session_id")
            tok = act._current_turn_sid.set(sid)
            try:
                return await super().call_tool(name, args, context)
            finally:
                act._current_turn_sid.reset(tok)
        with self._routes_lock:
            route = self._proxied_routes.get(name)
        if route is None:
            await asyncio.to_thread(self._build_proxied_tools, {t.name for t in self._tool_manager.list_tools()})
            with self._routes_lock:
                route = self._proxied_routes.get(name)
        if route is None:
            return await super().call_tool(name, arguments, context)

        srv_name, orig_name, sid_key = route
        args, sid = self._pop_turn_sid(arguments, sid_key)
        tok = act._current_turn_sid.set(sid)
        try:
            return await self._dispatch_client_tool(
                activity_tool=name,
                activity_args=args,
                srv_name=srv_name,
                orig_name=orig_name,
                tool_args=args,
                sid=sid,
                sid_key=sid_key,
            )
        finally:
            act._current_turn_sid.reset(tok)
