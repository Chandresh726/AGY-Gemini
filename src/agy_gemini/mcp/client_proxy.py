"""Client-aware MCP proxy and bidirectional ACP local RPC client."""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from agy_gemini.core import config, winplat
from agy_gemini.mcp import bridge_registry, transport
from agy_gemini.mcp.bridge_registry import (
    _BRIDGES_CACHE,
    _BRIDGES_CACHE_LOCK,
    BRIDGES_FILE,
    BRIDGES_LOCK,
    _disambiguate_by_active_turn,
    _prune_dead,
    _read_raw_bridges,
    active_bridges,
    register_bridge,
    resolve_bridge,
    unregister_bridge,
)
from agy_gemini.mcp.transport import (
    _HTTP_SESSIONS,
    _HTTP_SESSIONS_LOCK,
    _STDIO_POOL,
    _STDIO_POOL_LOCK,
    _cleanup_stdio_pool,
    _http_init_session,
    _http_mcp_request,
    _http_post_jsonrpc,
    _http_post_raw,
    _http_session_key,
    _mcp_request,
    _normalize_kv,
    _parse_mcp_http_body,
    _server_cache_key,
    _server_transport,
    _stdio_mcp_request,
    _StdioSession,
)

TOOLS_CACHE_FILE = config.STATE_DIR / "client-tools-cache.json"
_TOOLS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_TOOLS_ERROR_CACHE: dict[str, tuple[float, str]] = {}
_TOOLS_CACHE_TTL_S = 60.0
_TOOLS_CACHE_LOCK = threading.Lock()
_DISCOVERY_MAX_WORKERS = 8


def configure_paths(state_dir: Path) -> None:
    """Configure bridge registry and tool cache paths for ``state_dir``."""
    global BRIDGES_FILE, BRIDGES_LOCK, TOOLS_CACHE_FILE
    bridge_registry.configure_paths(state_dir)
    BRIDGES_FILE = bridge_registry.BRIDGES_FILE
    BRIDGES_LOCK = bridge_registry.BRIDGES_LOCK
    TOOLS_CACHE_FILE = state_dir / "client-tools-cache.json"


def _norm_id(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower()).strip("-")


def is_native_client_server(server_name: str, client_kind: str) -> bool:
    """Return True when an MCP server belongs to the ACP client itself (e.g. t3-code for t3-code, zed for zed-editor)."""
    srv, ck = _norm_id(server_name), _norm_id(client_kind)
    if not srv or not ck or ck == "generic":
        return False
    return srv == ck or srv.startswith(ck + "-") or ck.startswith(srv + "-")


def parse_direct_servers(raw: str | None) -> tuple[str, set[str]]:
    """Parse ``PROXY_DIRECT_SERVERS`` into ``(mode, normalized_names)``."""
    val = str(raw or "").strip()
    if not val or val.lower() == "auto":
        return "auto", set()
    low = val.lower()
    if low in ("*", "all"):
        return "all", set()
    if low in ("none", "0", "false"):
        return "none", set()
    names = {_norm_id(part) for part in val.split(",") if part.strip()}
    return ("list", names) if names else ("auto", set())


def is_direct_server(
    server_name: str,
    *,
    mode: str,
    direct_names: set[str],
    client_kinds: set[str] | None = None,
    native: bool | None = None,
) -> bool:
    """Return True when ``server_name`` should be flattened onto top-level tools instead of deferred."""
    if mode == "all":
        return True
    if mode == "none":
        return False
    srv = str(server_name or "").strip()
    if mode == "list":
        return _norm_id(srv) in direct_names
    if isinstance(native, bool):
        return native
    if client_kinds:
        return any(is_native_client_server(srv, ck) for ck in client_kinds)
    return True


def list_tools(bridge: dict[str, Any], *, query: str = "", refresh: bool = False) -> list[dict[str, Any]]:
    now, found, q = time.monotonic(), [], (query or "").strip().lower()
    for srv in bridge.get("mcp_servers") or ():
        if not isinstance(srv, dict):
            continue
        sname = str(srv.get("name") or srv.get("url") or srv.get("command") or "mcp")
        ckey = _server_cache_key(srv)
        with _TOOLS_CACHE_LOCK:
            cached = _TOOLS_CACHE.get(ckey)
            cached_err = _TOOLS_ERROR_CACHE.get(ckey)
        if not refresh and cached and now - cached[0] < _TOOLS_CACHE_TTL_S:
            raw_tools = cached[1]
        elif not refresh and cached_err and now - cached_err[0] < _TOOLS_CACHE_TTL_S:
            raise RuntimeError(cached_err[1])
        else:
            try:
                res = _mcp_request(srv, "tools/list", {}, timeout=30.0)
            except RuntimeError as exc:
                with _TOOLS_CACHE_LOCK:
                    _TOOLS_ERROR_CACHE[ckey] = (now, str(exc))
                raise
            raw_tools = res.get("tools") if isinstance(res.get("tools"), list) else []
            with _TOOLS_CACHE_LOCK:
                _TOOLS_CACHE[ckey] = (now, raw_tools)
                _TOOLS_ERROR_CACHE.pop(ckey, None)
        for t in raw_tools:
            if isinstance(t, dict) and t.get("name"):
                item = {
                    "server": sname,
                    "name": str(t["name"]),
                    "description": str(t.get("description") or "").strip(),
                    "inputSchema": t.get("inputSchema") or {},
                }
                if not q or q in item["name"].lower() or q in item["description"].lower() or q in sname.lower():
                    found.append(item)
    return found


def load_cached_client_tools() -> list[dict[str, Any]]:
    data = config.read_json(TOOLS_CACHE_FILE, {})
    tools = data.get("tools") if isinstance(data, dict) else None
    return [t for t in tools if isinstance(t, dict) and t.get("name")] if isinstance(tools, list) else []


def save_cached_client_tools(tools: list[dict[str, Any]]) -> None:
    clean = []
    for t in tools:
        if not (isinstance(t, dict) and t.get("name")):
            continue
        entry: dict[str, Any] = {
            "server": str(t.get("server") or "mcp"),
            "name": str(t["name"]),
            "description": str(t.get("description") or "").strip(),
            "inputSchema": t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else {"type": "object", "properties": {}},
        }
        if isinstance(t.get("native"), bool):
            entry["native"] = t["native"]
        clean.append(entry)
    if clean:
        try:
            config.write_json(TOOLS_CACHE_FILE, {"updated_at": round(time.time(), 1), "tools": clean})
        except OSError:
            pass


def _collect_bridge_servers(bridge: dict[str, Any] | None) -> list[tuple[dict[str, Any], set[str]]] | None:
    """Return deduplicated (server_dict, client_kinds) pairs, or None when no active bridges exist."""
    if bridge is not None:
        ck = str(bridge.get("client_kind") or "").strip()
        kinds = {ck} if ck else set()
        return [(s, kinds) for s in (bridge.get("mcp_servers") or ()) if isinstance(s, dict)]
    bridges = active_bridges()
    if not bridges:
        return None
    seen: dict[str, tuple[dict[str, Any], set[str]]] = {}
    for br in sorted(bridges.values(), key=lambda e: float(e.get("updated") or 0), reverse=True):
        ck = str(br.get("client_kind") or "").strip()
        for s in br.get("mcp_servers") or ():
            if not isinstance(s, dict):
                continue
            key = str(s.get("name") or s.get("url") or s.get("command") or "").strip().lower() or _server_cache_key(s)
            if key not in seen:
                seen[key] = (s, {ck} if ck else set())
            elif ck:
                seen[key][1].add(ck)
    return list(seen.values())


def _probe_single_server(
    srv: dict[str, Any], kinds: set[str], *, refresh: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    sname = str(srv.get("name") or srv.get("url") or srv.get("command") or "mcp")
    is_native = any(is_native_client_server(sname, ck) for ck in kinds)
    info: dict[str, Any] = {
        "name": sname,
        "transport": _server_transport(srv),
        "native": is_native,
        "status": "ok",
        "tool_count": 0,
    }
    try:
        srv_tools = list_tools({"mcp_servers": [srv]}, refresh=refresh)
    except RuntimeError as exc:
        info["status"] = "error"
        info["error"] = str(exc)
        return info, []
    tagged = [{**t, "native": is_native} for t in srv_tools]
    info["tool_count"] = len(tagged)
    return info, tagged


def discover_client_inventory(
    *, bridge: dict[str, Any] | None = None, refresh: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (servers_info, tools) across the given bridge, active bridges, or disk cache."""
    collected = _collect_bridge_servers(bridge)
    if collected is None:
        cached = load_cached_client_tools()
        by_srv: dict[str, dict[str, Any]] = {}
        for item in cached:
            sname = str(item.get("server") or "mcp")
            info = by_srv.setdefault(
                sname,
                {
                    "name": sname,
                    "transport": "cached",
                    "native": item.get("native") if isinstance(item.get("native"), bool) else True,
                    "status": "ok",
                    "tool_count": 0,
                },
            )
            info["tool_count"] += 1
        return list(by_srv.values()), cached
    if not collected:
        return [], []
    if len(collected) == 1:
        results = [_probe_single_server(collected[0][0], collected[0][1], refresh=refresh)]
    else:
        max_workers = min(len(collected), _DISCOVERY_MAX_WORKERS)
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="agyg-mcp-disc") as pool:
            futures = [pool.submit(_probe_single_server, srv, kinds, refresh=refresh) for srv, kinds in collected]
            results = [fut.result() for fut in futures]
    servers_info: list[dict[str, Any]] = []
    live: list[dict[str, Any]] = []
    for info, tagged in results:
        servers_info.append(info)
        if tagged:
            live.extend(tagged)
    if live:
        save_cached_client_tools(live)
    return servers_info, live


def discover_client_tools(*, bridge: dict[str, Any] | None = None, refresh: bool = False) -> list[dict[str, Any]]:
    _, tools = discover_client_inventory(bridge=bridge, refresh=refresh)
    return tools


def search_client_tools(
    tools: list[dict[str, Any]], *, query: str = "", server: str = "", limit: int = 10,
) -> tuple[list[dict[str, Any]], int]:
    """Rank and return up to `limit` matching tools along with the total match count."""
    q = (query or "").strip().lower()
    srv_q = (server or "").strip().lower()
    srv_norm = _norm_id(srv_q)
    tokens = re.findall(r"[a-z0-9]+", q)
    max_items = max(1, min(int(limit or 10), 25))

    candidates = tools
    if srv_q:
        exact = [
            t
            for t in tools
            if str(t.get("server") or "").strip().lower() == srv_q or _norm_id(str(t.get("server") or "")) == srv_norm
        ]
        candidates = (
            exact
            if exact
            else [
                t
                for t in tools
                if srv_q in str(t.get("server") or "").lower()
                or (srv_norm and srv_norm in _norm_id(str(t.get("server") or "")))
            ]
        )

    scored: list[tuple[int, str, str, dict[str, Any]]] = []
    for t in candidates:
        sname = str(t.get("server") or "")
        tname = str(t.get("name") or "")
        desc = str(t.get("description") or "")
        sl, nl, dl = sname.lower(), tname.lower(), desc.lower()
        if not q:
            scored.append((1, sl, nl, t))
            continue
        score = 0
        if nl == q or f"{sl}/{nl}" == q or f"{sl}:{nl}" == q or f"{sl}__{nl}" == q:
            score += 100
        elif nl.startswith(q):
            score += 60
        elif q in nl:
            score += 40
        if q in sl:
            score += 30
        if q in dl:
            score += 20
        if tokens and all(tok in nl or tok in sl or tok in dl for tok in tokens):
            score += sum(15 if tok in nl else (10 if tok in sl else 5) for tok in tokens)
        if score > 0:
            scored.append((score, sl, nl, t))

    scored.sort(key=lambda r: (-r[0], r[1], r[2]))
    return [r[3] for r in scored[:max_items]], len(scored)


def call_tool(
    bridge: dict[str, Any],
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    server: str = "",
    timeout: float = 90.0,
) -> dict[str, Any]:
    servers = [s for s in (bridge.get("mcp_servers") or ()) if isinstance(s, dict)]
    if not servers:
        raise RuntimeError("No client MCP servers are attached to this session.")
    target_srv: dict[str, Any] | None = None
    if (want := (server or "").strip().lower()):
        target_srv = next((s for s in servers if str(s.get("name") or "").lower() == want), None)
        if target_srv is None:
            raise RuntimeError(
                f"Client MCP server {server!r} not found (available: {', '.join(str(s.get('name') or '?') for s in servers)})"
            )
    elif len(servers) == 1:
        target_srv = servers[0]
    else:
        for s in servers:
            try:
                if any(t["name"] == tool_name for t in list_tools({"mcp_servers": [s]})):
                    target_srv = s
                    break
            except RuntimeError:
                continue
        if target_srv is None:
            ck = str(bridge.get("client_kind") or "").lower()
            target_srv = next((s for s in servers if ck and str(s.get("name") or "").lower().startswith(ck)), servers[0])
    return _mcp_request(
        target_srv,
        "tools/call",
        {"name": tool_name, "arguments": arguments if isinstance(arguments, dict) else {}},
        timeout=timeout,
    )


class SessionCancelledError(RuntimeError):
    """Raised when an ACP client RPC is aborted because its session was cancelled or closed."""


def call_acp_client(bridge: dict[str, Any], method: str, params: dict[str, Any], *, timeout: float = 60.0) -> Any:
    rpc_url = str(bridge.get("rpc_url") or "").strip()
    if not rpc_url:
        raise RuntimeError("Active ACP session does not expose a local RPC callback URL.")
    hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {str(bridge.get('rpc_token') or '').strip()}"}
    body, _, _ = _http_post_raw(
        rpc_url.rstrip("/") + "/rpc",
        hdrs,
        {"method": method, "params": params, "timeout": timeout},
        timeout + 5.0,
        "ACP RPC bridge",
    )
    try:
        data = json.loads(body)
    except ValueError as e:
        raise RuntimeError(f"ACP RPC bridge error: {e}") from e
    if isinstance(data, dict) and data.get("error"):
        err = data["error"]
        msg = err.get("message") if isinstance(err, dict) else err
        if isinstance(err, dict) and err.get("cancelled"):
            raise SessionCancelledError(f"ACP client RPC {method} cancelled: {msg}")
        raise RuntimeError(f"ACP client RPC {method} failed: {msg}")
    return data.get("result") if isinstance(data, dict) else data


def confirm_with_client(
    project_or_cwd: str = "",
    *,
    sid: str = "",
    title: str,
    message: str,
    confirm_label: str = "Yes, continue",
    cancel_label: str = "No, stop",
    timeout: float = 300.0,
) -> bool | None:
    """Prompt the connected ACP client with a yes/no confirmation modal."""
    br = resolve_bridge(project_or_cwd, sid=sid, allow_ambiguous=False)
    if not br or not br.get("rpc_url"):
        return None
    bridge_sid = str(br.get("sid") or sid or "").strip()
    if not bridge_sid:
        return None

    clean_msg = message.strip()
    elicit = (br.get("client_capabilities") or {}).get("elicitation")
    if isinstance(elicit, dict) and elicit.get("form") is not None:
        t0 = time.monotonic()
        try:
            res = call_acp_client(
                br,
                "elicitation/create",
                {
                    "sessionId": bridge_sid,
                    "mode": "form",
                    "message": clean_msg,
                    "requestedSchema": {
                        "type": "object",
                        "properties": {
                            "answer": {"type": "string", "enum": [confirm_label, cancel_label]},
                        },
                        "required": ["answer"],
                    },
                },
                timeout=timeout,
            )
        except SessionCancelledError:
            raise
        except RuntimeError:
            if (time.monotonic() - t0) >= max(0.0, timeout - 1.0):
                return None
        else:
            if isinstance(res, dict):
                action = str(res.get("action") or "").strip().lower()
                if action in ("decline", "cancel"):
                    return False
                content = res.get("content")
                if action == "accept" and isinstance(content, dict):
                    return str(content.get("answer") or "").strip() == confirm_label
            return False

    try:
        res = call_acp_client(
            br,
            "session/request_permission",
            {
                "sessionId": bridge_sid,
                "toolCall": {
                    "toolCallId": f"agyg-confirm-{secrets.token_hex(4)}",
                    "title": title[:200],
                    "kind": "other",
                    "status": "pending",
                    "content": [{"type": "content", "content": {"type": "text", "text": clean_msg}}],
                },
                "options": [
                    {"optionId": "confirm", "name": confirm_label, "kind": "allow_once"},
                    {"optionId": "cancel", "name": cancel_label, "kind": "reject_once"},
                ],
            },
            timeout=timeout,
        )
    except SessionCancelledError:
        raise
    except RuntimeError:
        return None
    outcome = (res or {}).get("outcome") if isinstance(res, dict) else None
    if isinstance(outcome, dict) and outcome.get("outcome") == "selected":
        return str(outcome.get("optionId") or "") == "confirm"
    return False


__all__ = [
    "BRIDGES_FILE",
    "BRIDGES_LOCK",
    "TOOLS_CACHE_FILE",
    "SessionCancelledError",
    "_BRIDGES_CACHE",
    "_BRIDGES_CACHE_LOCK",
    "_HTTP_SESSIONS",
    "_HTTP_SESSIONS_LOCK",
    "_STDIO_POOL",
    "_STDIO_POOL_LOCK",
    "_StdioSession",
    "_TOOLS_CACHE",
    "_TOOLS_CACHE_LOCK",
    "_TOOLS_CACHE_TTL_S",
    "_TOOLS_ERROR_CACHE",
    "_cleanup_stdio_pool",
    "_disambiguate_by_active_turn",
    "_http_init_session",
    "_http_mcp_request",
    "_http_post_jsonrpc",
    "_http_post_raw",
    "_http_session_key",
    "_mcp_request",
    "_norm_id",
    "_normalize_kv",
    "_parse_mcp_http_body",
    "_prune_dead",
    "_read_raw_bridges",
    "_server_cache_key",
    "_server_transport",
    "_stdio_mcp_request",
    "active_bridges",
    "bridge_registry",
    "call_acp_client",
    "call_tool",
    "configure_paths",
    "confirm_with_client",
    "discover_client_inventory",
    "discover_client_tools",
    "is_direct_server",
    "is_native_client_server",
    "list_tools",
    "load_cached_client_tools",
    "parse_direct_servers",
    "register_bridge",
    "resolve_bridge",
    "save_cached_client_tools",
    "search_client_tools",
    "transport",
    "unregister_bridge",
    "winplat",
]
