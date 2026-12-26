"""AGY-Gemini MCP server: expose Windows workspace files, shell, and project Q&A over Streamable HTTP + OAuth 2.1."""

from __future__ import annotations

import asyncio
import atexit
import contextvars
import copy
import functools
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from agy_gemini.core import config, winplat
from agy_gemini.mcp import client_proxy, fs_tools, oauth, sandbox
from agy_gemini.runtime import inbox, skills

if sys.stdout is None or sys.stderr is None:
    _log_f = os.fdopen(config.open_log_file(config.SERVER_LOG, 5 * 1024 * 1024), "a", encoding="utf-8", errors="replace", buffering=1)
    atexit.register(_log_f.flush)
    if sys.stdout is None:
        sys.stdout = sys.__stdout__ = _log_f
    if sys.stderr is None:
        sys.stderr = sys.__stderr__ = _log_f

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import AudioContent, CallToolResult, ImageContent, TextContent, Tool as MCPTool, ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

HERE = Path(__file__).resolve().parent.parent
_EFFECTIVE_ENV = {**config.read_env_file(config.SERVER_ENV), **{k: v for k, v in os.environ.items() if v != ""}}
_SETTINGS = config.server_settings(_EFFECTIVE_ENV)

FULL = _SETTINGS["ACCESS"] == "full"
HOME = str(Path.home())
PORT = int(_SETTINGS["PORT"])
PUBLIC_URL = _SETTINGS["PUBLIC_URL"]
STATE_DIR = Path(_SETTINGS["STATE_DIR"]).expanduser()
ROOT = "/" if FULL else _SETTINGS["WORKSPACE"]
CLIENT_PROFILE = _SETTINGS["CLIENT_PROFILE"]
EXTRA_ROOTS: tuple[tuple[str, str], ...] = () if FULL else tuple(_SETTINGS["SANDBOX_EXTRA_ROOTS"])
ALLOW_NETWORK = FULL or _SETTINGS["ALLOW_NETWORK"] == "1"
EXTRA_RX = _SETTINGS["SANDBOX_EXTRA_RX"]
SANDBOX_PATH = config.SANDBOX_PATH
SCOPE = "workspace"
ACCESS_TTL, REFRESH_TTL, MAX_OUTPUT = 7 * 24 * 3600, 30 * 24 * 3600, 30_000


PROXY_DIRECT_MODE, PROXY_DIRECT_SERVERS = client_proxy.parse_direct_servers(_EFFECTIVE_ENV.get("PROXY_DIRECT_SERVERS"))

client_proxy.BRIDGES_FILE = STATE_DIR / "client-bridges.json"
client_proxy.BRIDGES_LOCK = STATE_DIR / "client-bridges.lock"
client_proxy.TOOLS_CACHE_FILE = STATE_DIR / "client-tools-cache.json"

SKIP_DIRS = fs_tools.SKIP_DIRS
SKIP_FILE_GLOBS = fs_tools.SKIP_FILE_GLOBS

STATE_DIR.mkdir(parents=True, exist_ok=True)
if not FULL:
    os.makedirs(ROOT, exist_ok=True)

PASSPHRASE_FILE = STATE_DIR / "passphrase"
if not PASSPHRASE_FILE.exists():
    config.write_private(PASSPHRASE_FILE, secrets.token_urlsafe(18) + "\n")
PASSPHRASE = PASSPHRASE_FILE.read_text(encoding="utf-8").strip()

# ---------------------------------------------------------------- protected paths
_U = lambda p: os.path.normcase(os.path.realpath(str(p)))  # noqa: E731


def _under(path: str, roots: list[str]) -> bool:
    return any(config.is_under(path, r) for r in roots)


@functools.lru_cache(maxsize=4)
def _sandbox_roots_cached(full: bool, root: str, extra_roots: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    if full:
        return ()
    roots, seen = [(SANDBOX_PATH, root)], {_U(root)}
    for prefix, host_dir in extra_roots:
        if host_dir and os.path.isdir(host_dir) and _U(host_dir) not in seen:
            seen.add(_U(host_dir))
            roots.append((prefix, host_dir))
    return tuple(roots)


def _sandbox_roots() -> tuple[tuple[str, str], ...]:
    return _sandbox_roots_cached(FULL, ROOT, EXTRA_ROOTS)


def _split_paths(raw: str) -> list[str]:
    return [x.strip().strip('"') for x in re.split(r"[;\n]", raw or "") if x.strip()]


_SELF_EDIT_ENV = (os.environ.get("AGY_GEMINI_ALLOW_SELF_EDIT") or "").strip()
_ALLOW_SELF_EDIT = (_SELF_EDIT_ENV == "1") or (FULL and _SELF_EDIT_ENV != "0")

HIDDEN = [
    *([] if _ALLOW_SELF_EDIT else [str(HERE)]),
    str(config.HOME), str(config.CONFIG), str(config.SERVER_ENV), str(config.CACHE_DIR),
    str(config.STATE_DIR), str(STATE_DIR), str(config.LOGS_DIR), str(config.TMP_DIR), str(config.BROWSER_PROFILE),
    *(os.path.expanduser(p) for p in _split_paths(os.environ.get("AGY_GEMINI_HIDDEN", ""))),
]
UNHIDE = [
    _U(config.HOME / "skills"),
    *(_U(os.path.expanduser(p)) for p in _split_paths(os.environ.get("AGY_GEMINI_ALLOW", ""))),
]
READONLY = [_U(p) for p in (
    Path.home() / ".gitconfig", Path.home() / ".ssh",
    Path.home() / "Documents" / "PowerShell", Path.home() / "Documents" / "WindowsPowerShell",
)]
if CLIENT_PROFILE == "t3":
    _t3_root = Path.home() / ".t3"
    HIDDEN.append(str(_t3_root))
    UNHIDE.append(_U(_t3_root / "worktrees"))
    if FULL:
        _t3_att = _U(_t3_root / "userdata" / "attachments")
        UNHIDE.append(_t3_att)
        READONLY.append(_t3_att)

HIDDEN = sorted({_U(p) for p in HIDDEN})
UNHIDE = sorted(set(UNHIDE))
READONLY += [_U(os.path.expanduser(p)) for p in _split_paths(os.environ.get("AGY_GEMINI_READONLY", ""))]
WRITABLE = {_U(os.path.expanduser(p)) for p in _split_paths(os.environ.get("AGY_GEMINI_WRITABLE", ""))}
READONLY = [p for p in dict.fromkeys(READONLY) if p not in WRITABLE and (not _under(p, HIDDEN) or _under(p, UNHIDE))]


def _is_hidden(full: str) -> bool:
    p = _U(full)
    return _under(p, HIDDEN) and not (UNHIDE and _under(p, UNHIDE))


# ---------------------------------------------------------------- OAuth & MCP server
Provider = oauth.Provider
provider = oauth.Provider(STATE_DIR / "oauth.json", public_url=PUBLIC_URL, access_ttl=ACCESS_TTL, refresh_ttl=REFRESH_TTL)


def _instructions() -> str:
    if FULL:
        lead = "Coding agent connected to a full-access Windows workspace via AGY-Gemini."
    else:
        extra_roots = [p for p, _ in _sandbox_roots()[1:]]
        roots_note = f"{SANDBOX_PATH} (plus {', '.join(extra_roots)})" if extra_roots else SANDBOX_PATH
        lead = f"Coding agent connected to a sandboxed Windows workspace at {roots_note} ({'network on' if ALLOW_NETWORK else 'no network'}) via AGY-Gemini."
    return (
        f"{lead} "
        "Pass cwd=<project> or absolute paths (relative paths without cwd resolve against the user's home directory), "
        "and pass session_id=<id> (or agy_session_id when a tool already defines session_id) whenever sid: <id> appears in the prompt header. "
        f"Leave {config.STATE_FOLDER} untouched.\n\n"
        "Use workspace tools (read_file, edit_file, write_file, search, glob, run_command) to inspect, edit, and verify changes. "
        "For multi-step work, call report_progress at key milestones, use update_plan to track steps, and use ask_user only when blocked on a user decision. "
        "When a task involves an attached external MCP server listed in session context, use mcp_search and mcp_call. "
        "When a task matches a skill in [Available Skills], read its SKILL.md with read_file before proceeding.\n\n"
        'Deliver final answers for [qN | ...] prompts with submit_answer(project="<project>", question_id="<qN>", answer="<Markdown>").'
    )


_RAW_OUTPUT_MAX = 16_000
_UI_METADATA_KEYS = ("htmlRender", "toolIcon", "message", "value")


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
            contents.append(TextContent(type="text", text=_truncate(item["text"])))
        elif itype == "image" and isinstance(item.get("data"), str) and isinstance(item.get("mimeType"), str):
            contents.append(ImageContent(type="image", data=item["data"], mimeType=item["mimeType"]))
            preview_parts.append(f"[image: {item['mimeType']}]")
        elif itype == "audio" and isinstance(item.get("data"), str) and isinstance(item.get("mimeType"), str):
            contents.append(AudioContent(type="audio", data=item["data"], mimeType=item["mimeType"]))
            preview_parts.append(f"[audio: {item['mimeType']}]")
        else:
            dumped = json.dumps(item, ensure_ascii=False)
            preview_parts.append(dumped)
            contents.append(TextContent(type="text", text=_truncate(dumped)))
    if res.get("structuredContent") is not None and not contents:
        dumped = json.dumps(res["structuredContent"], ensure_ascii=False, indent=2)
        preview_parts.append(dumped)
        contents.append(TextContent(type="text", text=_truncate(dumped)))
    if not contents:
        dumped = json.dumps(res, ensure_ascii=False, indent=2)
        preview_parts.append(dumped)
        contents.append(TextContent(type="text", text=_truncate(dumped)))
    preview = _truncate("\n".join(preview_parts))
    return contents, preview, _extract_raw_output(res, text_parts)


def _format_client_tool_result(res: dict) -> str:
    return _build_client_tool_result(res)[1]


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
        mode=PROXY_DIRECT_MODE,
        direct_names=PROXY_DIRECT_SERVERS,
        client_kinds=client_kinds,
        native=native if isinstance(native, bool) else None,
    )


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
            proxied.append(MCPTool(
                name=exposed, description=f"[{srv}] {desc or orig}",
                input_schema=_inject_session_id_schema(raw_schema if isinstance(raw_schema, dict) else None, key=sid_key),
                annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True),
            ))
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
        self, *, activity_tool: str, activity_args: dict, srv_name: str, orig_name: str,
        tool_args: dict, sid: str, sid_key: str,
    ) -> CallToolResult:
        call_id = _tool_begin(activity_tool, activity_args)
        try:
            hint = next((str(tool_args[k]).strip() for k in ("project", "cwd", "workdir", "path")
                         if isinstance(tool_args.get(k), str) and tool_args[k].strip()), "")
            br = _require_bridge(
                hint, sid=sid, sid_key=sid_key, tool_label=activity_tool,
                missing_detail=f"providing {orig_name!r}" + (f" (server {srv_name!r})" if srv_name else ""),
                require_mcp=True,
            )
            resolved_srv = srv_name
            if not resolved_srv:
                _, inv_tools = await asyncio.to_thread(client_proxy.discover_client_inventory, bridge=br)
                matches = list(dict.fromkeys(
                    str(t.get("server") or "").strip()
                    for t in inv_tools
                    if str(t.get("name") or "").strip() == orig_name and str(t.get("server") or "").strip()
                ))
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
            activity(
                id=call_id, tool=activity_tool, phase="end", ok=not is_err,
                preview=preview_text[:2000], result_chars=len(preview_text), **extra,
            )
            return CallToolResult(content=contents, is_error=is_err)
        except BaseException as exc:
            _tool_fail(call_id, activity_tool, exc)

    async def call_tool(self, name: str, arguments: dict, context=None):
        if name == "mcp_call":
            args, sid = self._pop_turn_sid(arguments, "session_id")
            tok = _current_turn_sid.set(sid)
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
                    activity_tool="mcp_call", activity_args=act_args,
                    srv_name=srv_name, orig_name=orig_name, tool_args=tool_args,
                    sid=sid, sid_key="session_id",
                )
            finally:
                _current_turn_sid.reset(tok)
        if self._tool_manager.get_tool(name) is not None:
            args, sid = self._pop_turn_sid(arguments, "session_id")
            tok = _current_turn_sid.set(sid)
            try:
                return await super().call_tool(name, args, context)
            finally:
                _current_turn_sid.reset(tok)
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
        tok = _current_turn_sid.set(sid)
        try:
            return await self._dispatch_client_tool(
                activity_tool=name, activity_args=args,
                srv_name=srv_name, orig_name=orig_name, tool_args=args,
                sid=sid, sid_key=sid_key,
            )
        finally:
            _current_turn_sid.reset(tok)


mcp = ProxyMCPServer(
    name="agy-gemini", instructions=_instructions(), auth_server_provider=provider,
    auth=AuthSettings(
        issuer_url=PUBLIC_URL, resource_server_url=f"{PUBLIC_URL}/mcp", validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
        revocation_options=RevocationOptions(enabled=True),
    ),
)

SCOPE_NOTE = (
    "This grants whoever you authorize full access to this computer as the user running the server: "
    "every file that user can read or write, and a cmd.exe shell with network access."
    if FULL else "This grants file and sandboxed shell access to one folder on this computer."
)


@mcp.custom_route("/login", methods=["GET", "POST"])
async def login(request: Request) -> Response:
    return await oauth.handle_login(request, provider, passphrase=PASSPHRASE, scope=SCOPE, scope_note=SCOPE_NOTE)


_BROWSER_ENSURE_HEADER = "x-agy-browser-token"
_PROXY_FORWARD_HEADERS = ("cf-connecting-ip", "x-forwarded-for", "forwarded", "x-real-ip")
BROWSER_ENSURE_TOKEN_FILE = STATE_DIR / "browser-ensure.token"
_BROWSER_ENSURE_TOKEN = secrets.token_urlsafe(24)


def _is_loopback_host_header(raw_host: str) -> bool:
    host = raw_host.strip().lower()
    if not host:
        return True
    if host.startswith("["):
        end = host.find("]")
        if end < 0:
            return False
        host = host[1:end]
    elif ":" in host:
        host = host.rsplit(":", 1)[0]
    return host in ("127.0.0.1", "::1", "localhost")


def _header_items(request: Request) -> list[tuple[str, str]]:
    headers = getattr(request, "headers", None)
    if not headers:
        return []
    return [(str(k).lower(), str(v)) for k, v in headers.items()]


def _is_direct_loopback(request: Request) -> bool:
    host = (request.client.host if getattr(request, "client", None) else "") or ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        return False
    items = _header_items(request)
    if any(k in _PROXY_FORWARD_HEADERS and v.strip() for k, v in items):
        return False
    host_values = [v for k, v in items if k == "host"]
    if len(host_values) != 1:
        return False
    return _is_loopback_host_header(host_values[0])


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> Response:
    if _is_direct_loopback(request):
        return JSONResponse({"ok": True, "app": "agy-gemini", "workspace": ROOT,
                             "mode": "full" if FULL else "sandbox", "network": ALLOW_NETWORK})
    return JSONResponse({"ok": True, "app": "agy-gemini"})


@mcp.custom_route("/usage", methods=["GET"])
async def usage_endpoint(request: Request) -> Response:
    if not _is_direct_loopback(request):
        return JSONResponse({"error": "direct loopback only"}, status_code=403)
    from agy_gemini.browser import usage

    params = request.query_params
    refresh = str(params.get("refresh") or "").strip().lower() in ("1", "true", "yes")
    ensure_browser = str(params.get("launch") or "").strip().lower() in ("1", "true", "yes")
    provider_id = params.get("providerInstanceId")
    fmt = str(params.get("format") or "t3").strip().lower()
    try:
        snap = await asyncio.to_thread(
            usage.fetch_usage,
            force_refresh=refresh,
            ensure_running=ensure_browser,
            allow_stale=not refresh,
        )
    except usage.UsageError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    except Exception as exc:
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)
    if fmt == "raw":
        return JSONResponse(snap.to_dict())
    return JSONResponse(usage.to_t3_quota_payload(snap, provider_instance_id=provider_id))


@mcp.custom_route("/browser/ensure", methods=["POST"])
async def browser_ensure_endpoint(request: Request) -> Response:
    if not _is_direct_loopback(request):
        return JSONResponse({"error": "direct loopback only"}, status_code=403)
    token_values = [v.strip() for k, v in _header_items(request) if k == _BROWSER_ENSURE_HEADER]
    provided = token_values[0] if len(token_values) == 1 else ""
    if not provided or not hmac.compare_digest(provided, _BROWSER_ENSURE_TOKEN):
        return JSONResponse({"error": "invalid browser ensure token"}, status_code=403)
    from agy_gemini.browser import chrome

    raw_vis = (request.query_params.get("visible") or "").strip().lower()
    vis: bool | None = True if raw_vis in ("1", "true", "yes") else (False if raw_vis in ("0", "false", "no") else None)
    try:
        await asyncio.to_thread(chrome.ensure_browser, visible=vis, via_server=False)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status_code=500)
    return JSONResponse({"ok": True, "pid": config.read_pid(config.BROWSER_PID)})


# ---------------------------------------------------------------- path confinement
def _matching_root(full: str) -> tuple[str, str] | None:
    for prefix, root in sorted(_sandbox_roots(), key=lambda pair: len(pair[1]), reverse=True):
        if config.is_under(full, root):
            return prefix, root
    return None


def _translate_sandbox_cwd(cwd: str | None) -> str:
    raw = (cwd or "").strip()
    if not raw:
        return _session_default_cwd() or ROOT
    norm = raw.replace("\\", "/")
    for prefix, root in _sandbox_roots():
        if norm == prefix or norm.startswith(prefix + "/"):
            rel = norm[len(prefix):].lstrip("/")
            return os.path.realpath(os.path.join(root, *rel.split("/"))) if rel else root
    return raw


def _sandbox_skill_roots(cwd: str | None = None) -> tuple[tuple[str, str], ...]:
    if FULL:
        return ()
    eff_cwd = _translate_sandbox_cwd(cwd)
    return tuple((skills.sandbox_virtual_root(sk), str(sk.root_dir)) for sk in skills.discover_skills(eff_cwd))


def _matching_skill_root(full: str, cwd: str | None = None) -> tuple[str, str] | None:
    for prefix, root in sorted(_sandbox_skill_roots(cwd), key=lambda pair: len(pair[1]), reverse=True):
        if config.is_under(full, root):
            return prefix, root
    return None


def check(full: str, path: str, write: bool = False, cwd: str | None = None) -> str:
    if FULL:
        if _is_hidden(full):
            raise ValueError(f"'{path}' is protected and not accessible")
        if write and _under(full, READONLY):
            raise ValueError(f"'{path}' is protected and read-only")
    elif _matching_root(full) is None:
        if _matching_skill_root(full, cwd=cwd) is not None:
            if write:
                raise ValueError(f"'{path}' is protected and read-only")
        else:
            raise ValueError(f"'{path}' is outside the workspace")
    return full


def allowed(full: str, write: bool = False, cwd: str | None = None) -> bool:
    try:
        check(full, full, write, cwd=cwd)
        return True
    except ValueError:
        return False


def _map_virtual_prefix_full(raw: str) -> str:
    norm = raw.replace("\\", "/")
    for prefix, host_root in (*_SETTINGS["SANDBOX_EXTRA_ROOTS"], (SANDBOX_PATH, _SETTINGS["WORKSPACE"])):
        if host_root and (norm == prefix or norm.startswith(prefix + "/")) and not os.path.exists(raw):
            rel = norm[len(prefix):].lstrip("/")
            return os.path.join(host_root, *rel.split("/")) if rel else host_root
    return raw


def _session_default_cwd() -> str | None:
    sid = _current_turn_sid.get()
    if not sid:
        return None
    try:
        br = client_proxy.resolve_bridge("", sid=sid)
    except Exception:
        return None
    cand = str((br or {}).get("cwd") or "").strip()
    return cand if cand and os.path.isabs(cand) and os.path.isdir(cand) else None


def _resolve_joined(path: str, write: bool = False, cwd: str | None = None) -> tuple[str, str, bool]:
    if FULL:
        p = _map_virtual_prefix_full(os.path.expanduser((path or ".").strip()))
        is_abs = os.path.isabs(p) or bool(re.match(r"^[A-Za-z]:", p))
        if not is_abs:
            eff_cwd = cwd or _session_default_cwd()
            base = resolve(eff_cwd, write=False) if eff_cwd else HOME
        else:
            base = HOME
        return os.path.join(base, p), base, False
    p = (path or ".").strip().replace("\\", "/")
    base, matched, matched_skill = ROOT, False, False
    for prefix, root in _sandbox_roots():
        if p == prefix or p.startswith(prefix + "/"):
            p, base, matched = p[len(prefix):].lstrip("/") or ".", root, True
            break
    if not matched and (p == skills.SKILLS_VIRTUAL_PREFIX or p.startswith(skills.SKILLS_VIRTUAL_PREFIX + "/")):
        for prefix, root in sorted(_sandbox_skill_roots(cwd), key=lambda pair: len(pair[0]), reverse=True):
            if p == prefix or p.startswith(prefix + "/"):
                p, base, matched, matched_skill = p[len(prefix):].lstrip("/") or ".", root, True, True
                break
        if not matched:
            raise ValueError(f"Unknown skill path '{path}'")
    if matched_skill and write:
        raise ValueError(f"'{path}' is protected and read-only")
    if not matched and (os.path.isabs(p) or re.match(r"^[A-Za-z]:", p)):
        raise ValueError(f"Absolute paths must be under {', '.join(pfx for pfx, _ in _sandbox_roots())}")
    if not matched and cwd:
        base = resolve(cwd, write=False)
    return os.path.join(base, p), base, matched_skill


def resolve(path: str, write: bool = False, cwd: str | None = None) -> str:
    joined, base, matched_skill = _resolve_joined(path, write=write, cwd=cwd)
    full = os.path.realpath(joined)
    if matched_skill and not config.is_under(full, base):
        raise ValueError(f"'{path}' escapes its skill directory")
    return check(full, path, write, cwd=cwd)


def open_checked(full: str, flags: int, *, write: bool = False, cwd: str | None = None) -> int:
    fd = os.open(full, flags | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0), 0o666)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{shown(full, cwd=cwd)} is not a regular file")
        if (real := winplat.final_path_by_handle(fd)):
            check(real, shown(full, cwd=cwd), write=write, cwd=cwd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def shown(full: str, cwd: str | None = None) -> str:
    if FULL:
        return str(full)
    match = _matching_root(full) or _matching_skill_root(full, cwd=cwd)
    if match is None:
        return SANDBOX_PATH
    rel = os.path.relpath(full, match[1])
    return match[0] if rel == "." else f"{match[0]}/{rel.replace(os.sep, '/')}"


# ---------------------------------------------------------------- activity log & safe decorator
ACTIVITY_LOG = STATE_DIR / "activity.jsonl"
ACTIVITY_MAX = 5 * 1024 * 1024
_activity_lock = threading.Lock()
_activity_writes = 0
_SID_TOUCH_LAST: dict[str, float] = {}
_SID_TOUCH_DEBOUNCE_S = 5.0
_current_mcp_session: contextvars.ContextVar[str] = contextvars.ContextVar("agyg_mcp_session", default="")
_current_turn_sid: contextvars.ContextVar[str] = contextvars.ContextVar("agyg_turn_sid", default="")
_current_call_id: contextvars.ContextVar[str] = contextvars.ContextVar("agyg_call_id", default="")
_SESSION_ALLOW_ALWAYS: dict[str, set[str]] = {}
_PERM_LOCK = threading.Lock()
_MAX_DIFF_OLD_BYTES = 256 * 1024
_RUN_PROGRESS_INTERVAL_S = 1.0


def _touch_sid_activity(sid: str) -> None:
    if (marker := config.activity_ts_path(sid, ACTIVITY_LOG)) is None:
        return
    now = time.time()
    last = _SID_TOUCH_LAST.get(sid, 0.0)
    if now - last < _SID_TOUCH_DEBOUNCE_S and marker.exists():
        return
    if len(_SID_TOUCH_LAST) >= 256:
        for k in [k for k, ts in _SID_TOUCH_LAST.items() if now - ts >= _SID_TOUCH_DEBOUNCE_S]:
            _SID_TOUCH_LAST.pop(k, None)
        while len(_SID_TOUCH_LAST) >= 256:
            _SID_TOUCH_LAST.pop(next(iter(_SID_TOUCH_LAST)))
    _SID_TOUCH_LAST[sid] = now
    try:
        config.private_dir(marker.parent)
        os.utime(marker, (now, now)) if marker.exists() else marker.write_text(f"{now:.3f}\n", encoding="utf-8")
    except OSError:
        pass


def activity(**rec) -> None:
    global _activity_writes
    rec["ts"] = time.time()
    if (mcp_sid := _current_mcp_session.get()):
        rec["mcp_session"] = mcp_sid
    if (turn_sid := str(rec.get("sid") or _current_turn_sid.get() or "").strip()):
        rec["sid"] = turn_sid
        _touch_sid_activity(turn_sid)
    try:
        with _activity_lock:
            _activity_writes += 1
            if _activity_writes % 100 == 1:
                config.rotate_log(ACTIVITY_LOG, ACTIVITY_MAX)
            config.append_private(ACTIVITY_LOG, json.dumps(rec, default=str) + "\n")
    except OSError:
        pass


def _mask_host_paths(msg: str) -> str:
    if not FULL:
        all_roots = (*_sandbox_roots(), *_sandbox_skill_roots())
        for prefix, root in sorted(all_roots, key=lambda pair: len(pair[1]), reverse=True):
            msg = msg.replace(root, prefix).replace(root.replace("\\", "/"), prefix)
    return msg


def _result_ok(tool_name: str, result: object) -> bool:
    if tool_name != "run_command":
        return True
    text = str(result or "")
    return not (text.startswith("[killed ") or (text.startswith("[exit code ") and not text.startswith("[exit code 0]")))


def _capture_write_old_text(kwargs: dict) -> str | None:
    raw_path = kwargs.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    try:
        full = resolve(raw_path, write=False, cwd=kwargs.get("cwd"))
        if config.is_junction_or_symlink(full) or not os.path.isfile(full):
            return None
        if os.path.getsize(full) > _MAX_DIFF_OLD_BYTES:
            return None
        with open(full, "r", encoding="utf-8", errors="strict", newline="") as f:
            return f.read()
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _capture_write_diff_extra(kwargs: dict) -> dict[str, object]:
    """Capture complete before/after text for write_file diffs, or mark omitted if too large."""
    content = kwargs.get("content")
    if not isinstance(content, str) or len(content.encode("utf-8", errors="ignore")) > _MAX_DIFF_OLD_BYTES:
        return {"diff_omitted": True}
    raw_path = kwargs.get("path")
    if isinstance(raw_path, str) and raw_path.strip():
        try:
            full = resolve(raw_path, write=False, cwd=kwargs.get("cwd"))
            if not config.is_junction_or_symlink(full) and os.path.isfile(full):
                old_text = _capture_write_old_text(kwargs)
                if old_text is None:
                    return {"diff_omitted": True}
                return {"old_text": old_text, "new_text": content}
        except (OSError, ValueError):
            pass
    return {"new_text": content}


def _request_acp_permission(
    tool_name: str, summary: str, *, path: str | None = None, cwd: str | None = None,
) -> None:
    """Request interactive approval via ACP session/request_permission when enabled."""
    if not config.require_permission_enabled():
        return
    br = client_proxy.resolve_bridge(cwd or ROOT, sid=_current_turn_sid.get(), allow_ambiguous=False)
    if not br or not br.get("rpc_url"):
        raise PermissionError(
            f"Permission required for {tool_name}, but no connected ACP client bridge is available to approve it."
        )
    sid = str(br.get("sid") or "")
    if sid:
        with _PERM_LOCK:
            if tool_name in _SESSION_ALLOW_ALWAYS.get(sid, ()):
                return
    call_id = _current_call_id.get()
    perm_kind = "execute" if tool_name == "run_command" else ("delete" if tool_name == "delete_file" else "edit")
    tool_call: dict[str, object] = {
        "toolCallId": f"agyg-{call_id}" if call_id else f"agyg-perm-{secrets.token_hex(4)}",
        "title": summary[:200],
        "kind": perm_kind,
        "status": "pending",
    }
    if path:
        tool_call["locations"] = [{"path": path}]
    try:
        res = client_proxy.call_acp_client(
            br,
            "session/request_permission",
            {
                "sessionId": sid,
                "toolCall": tool_call,
                "options": [
                    {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "allow_always", "name": f"Always allow {tool_name} for session", "kind": "allow_always"},
                    {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
                ],
            },
            timeout=300.0,
        )
    except client_proxy.SessionCancelledError:
        raise
    except RuntimeError as exc:
        raise PermissionError(f"Permission check failed for {tool_name}: {exc}") from exc
    outcome = (res or {}).get("outcome") if isinstance(res, dict) else None
    if isinstance(outcome, dict) and outcome.get("outcome") == "selected":
        option_id = str(outcome.get("optionId") or "")
        if option_id == "allow_always":
            if sid:
                with _PERM_LOCK:
                    if sid not in _SESSION_ALLOW_ALWAYS and len(_SESSION_ALLOW_ALWAYS) >= 256:
                        _SESSION_ALLOW_ALWAYS.pop(next(iter(_SESSION_ALLOW_ALWAYS)))
                    _SESSION_ALLOW_ALWAYS.setdefault(sid, set()).add(tool_name)
            return
        if option_id == "allow_once":
            return
    raise PermissionError(f"Permission denied by user for {tool_name}: {summary[:120]}")


def _estimate_chars(obj: object, _depth: int = 0) -> int:
    if isinstance(obj, str):
        return len(obj)
    if _depth >= 8:
        return len(str(obj))
    if isinstance(obj, dict):
        return 2 + sum(_estimate_chars(k, _depth + 1) + _estimate_chars(v, _depth + 1) + 4 for k, v in obj.items())
    if isinstance(obj, (list, tuple, set)):
        return 2 + sum(_estimate_chars(v, _depth + 1) + 2 for v in obj)
    return len(str(obj))


def _tool_begin(name: str, kwargs: dict) -> str:
    try:
        print(f"[tool] {name} {str(kwargs)[:160]}", flush=True)
    except OSError:
        pass
    call_id = secrets.token_hex(6)
    extra: dict[str, object] = {}
    if name == "write_file":
        extra.update(_capture_write_diff_extra(kwargs))
    args_chars = _estimate_chars(kwargs)
    activity(
        id=call_id, tool=name, phase="start",
        args={k: (v[:4000] if isinstance(v, str) else v) for k, v in kwargs.items()},
        args_chars=args_chars,
        **extra,
    )
    return call_id


def _tool_fail(call_id: str, name: str, exc: BaseException) -> None:
    if isinstance(exc, (ValueError, OSError, re.error, RuntimeError)):
        msg = _mask_host_paths(f"{type(exc).__name__}: {exc}")
        activity(id=call_id, tool=name, phase="end", ok=False, preview=msg[:2000], result_chars=len(msg))
        raise ToolError(msg) from exc
    err_txt = repr(exc)
    activity(id=call_id, tool=name, phase="end", ok=False, preview=err_txt[:2000], result_chars=len(err_txt))
    raise exc


def safe(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        call_id = _tool_begin(fn.__name__, kwargs)
        tok = _current_call_id.set(call_id)
        try:
            result = fn(*args, **kwargs)
        except BaseException as exc:
            _tool_fail(call_id, fn.__name__, exc)
        finally:
            _current_call_id.reset(tok)
        res_str = str(result)
        activity(
            id=call_id, tool=fn.__name__, phase="end",
            ok=_result_ok(fn.__name__, result), preview=res_str[:2000], result_chars=len(res_str),
        )
        return result
    return wrapper


READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)


# ---------------------------------------------------------------- file tools
def _iter_visible_tree(base: str, *, max_depth: int | None = None, sort: bool = True):
    base_depth = base.rstrip(os.sep).count(os.sep)
    for dirpath, dirnames, filenames in os.walk(base):
        filtered = [d for d in dirnames if d not in SKIP_DIRS
                    and not config.is_junction_or_symlink(os.path.join(dirpath, d))
                    and not _is_hidden(os.path.join(dirpath, d))]
        dirnames[:] = sorted(filtered) if sort else filtered
        if max_depth is not None and (dirpath.rstrip(os.sep).count(os.sep) - base_depth) >= max_depth:
            dirnames[:] = []
        yield dirpath, dirnames, (sorted(filenames) if sort else filenames)


@safe
def list_files(path: str = ".", depth: int = 3, cwd: str | None = None) -> str:
    """List files and folders under a workspace path (default the root), up to `depth` levels."""
    base = resolve(path, cwd=cwd)
    if not os.path.isdir(base):
        raise ValueError(f"{shown(base)} is not a directory")
    out, truncated, max_entries = [], 0, 1000
    for dirpath, dirnames, filenames in _iter_visible_tree(base, max_depth=depth):
        out.extend(os.path.relpath(os.path.join(dirpath, d), base).replace(os.sep, "/") + "/" for d in dirnames)
        out.extend(os.path.relpath(os.path.join(dirpath, fn), base).replace(os.sep, "/") for fn in filenames)
        if len(out) >= max_entries:
            truncated, out = len(out) - max_entries, out[:max_entries]
            break
    out.sort()
    if truncated or len(out) == max_entries:
        out.append(f"... (truncated at {max_entries} entries{f'; {truncated}+ more omitted' if truncated else ''})")
    return "\n".join(out) or "(empty)"


if not FULL:
    mcp.tool(annotations=READ)(list_files)


def _format_read_chunk(full: str, offset: int = 1, limit: int = 2000, cwd: str | None = None) -> str:
    return fs_tools.format_read_chunk(open_checked(full, os.O_RDONLY, cwd=cwd), offset=offset, limit=limit)


@mcp.tool(annotations=READ)
@safe
def read_file(path: str, offset: int = 1, limit: int = 2000, cwd: str | None = None, use_client_fs: bool = False) -> str:
    """Read a text file with line numbers (`N|text`). `offset` is 1-based, `limit` max lines.
    Set use_client_fs=True to read editor buffers via ACP fs/read_text_file when supported."""
    full = resolve(path, cwd=cwd)
    if use_client_fs or os.environ.get("AGY_GEMINI_CLIENT_FS", "").strip().lower() in ("1", "true", "yes"):
        br = client_proxy.resolve_bridge(full, sid=_current_turn_sid.get(), allow_ambiguous=False)
        if br and br.get("rpc_url") and ((br.get("client_capabilities") or {}).get("fs") or {}).get("readTextFile"):
            try:
                start = max(int(offset or 1), 1)
                res = client_proxy.call_acp_client(
                    br, "fs/read_text_file",
                    {"sessionId": br["sid"], "path": full, "line": start, "limit": max(1, min(int(limit or 2000), 20000))},
                    timeout=15.0)
                if isinstance((content := (res or {}).get("content") if isinstance(res, dict) else None), str):
                    lines = content.splitlines(keepends=True)
                    if not lines:
                        return "(empty file)"
                    body = "".join(f"{start + i}|{ln}" for i, ln in enumerate(lines))
                    return f"[lines {start}-{start + len(lines) - 1} (editor buffer)]\n{body}{'' if body.endswith(chr(10)) else chr(10)}"
            except RuntimeError:
                pass
    return _format_read_chunk(full, offset, limit, cwd=cwd)


_best_line_hints = fs_tools.best_line_hints
_apply_edit_text = fs_tools.apply_edit_text
_find_rg = fs_tools.find_rg
_expand_brace_globs = fs_tools.expand_brace_globs


@mcp.tool(annotations=WRITE)
@safe
def write_file(path: str, content: str, cwd: str | None = None) -> str:
    """Create a file, or overwrite it completely. Parent folders are created as needed."""
    full = resolve(path, write=True, cwd=cwd)
    _request_acp_permission("write_file", f"write_file {shown(full)}", path=full, cwd=os.path.dirname(full))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    existed = os.path.exists(full)
    with open(open_checked(full, os.O_WRONLY | os.O_CREAT, write=True), "w", encoding="utf-8", newline="") as f:
        f.truncate(0)
        f.write(content)
    return f"{'Overwrote' if existed else 'Created'} {shown(full)} ({len(content)} chars)"


@mcp.tool(annotations=WRITE)
@safe
def edit_file(path: str, old_string: str, new_string: str, replace_all: bool = False, cwd: str | None = None) -> str:
    """Replace text in a file (exact, CRLF/LF-tolerant, or single-match indent-tolerant)."""
    full = resolve(path, write=True, cwd=cwd)
    _request_acp_permission("edit_file", f"edit_file {shown(full)}", path=full, cwd=os.path.dirname(full))
    with open(open_checked(full, os.O_RDWR, write=True), "r+", encoding="utf-8", newline="") as f:
        updated, count = _apply_edit_text(f.read(), old_string, new_string, replace_all=replace_all)
        f.seek(0)
        f.truncate()
        f.write(updated)
    return f"Edited {shown(full)} ({count} replacement{'s' if count != 1 else ''})"


@mcp.tool(annotations=READ)
@safe
def search(pattern: str, path: str = ".", file_glob: str = "*", mode: str = "content",
           context: int = 0, max_results: int = 200, cwd: str | None = None) -> str:
    """Search files (or a single file) with regex. mode: 'content' (default), 'files', or 'count'. Uses rg when available."""
    base = resolve(path, cwd=cwd)
    rx = re.compile(pattern)
    mode = (mode or "content").strip().lower()
    if mode not in ("content", "files", "count"):
        raise ValueError("mode must be 'content', 'files', or 'count'")
    ctx, cap = max(0, min(int(context or 0), 5)), max(1, min(int(max_results or 200), 2000))
    match = (_matching_root(base) or _matching_skill_root(base, cwd=cwd)) if not FULL else None
    rel_base = match[1] if match else ROOT
    allow_fn = (lambda p: allowed(p, cwd=cwd)) if cwd else allowed

    if (rg_exe := _find_rg()) and (
        rg_out := fs_tools.search_with_rg(
            rg_exe, base, rel_base, pattern, file_glob, mode, ctx, cap, full=FULL, allowed_fn=allow_fn,
        )
    ) is not None:
        return rg_out

    return fs_tools.search_python(
        base, rel_base, rx, file_glob, mode, ctx, cap, full=FULL, allowed_fn=allow_fn,
        walker_fn=lambda b: _iter_visible_tree(b, sort=False),
    )


@mcp.tool(annotations=READ)
@safe
def glob(pattern: str, path: str = ".", max_results: int = 500, cwd: str | None = None) -> str:
    """Find files matching a glob pattern (supports ** and {a,b} braces), skipping ignored/hidden folders."""
    base = resolve(path, cwd=cwd)
    if not os.path.isdir(base):
        raise ValueError(f"{shown(base, cwd=cwd)} is not a directory")
    globs = _expand_brace_globs((pattern or "*").strip().replace("\\", "/"))
    cap = max(1, min(int(max_results or 500), 2000))
    match = (_matching_root(base) or _matching_skill_root(base, cwd=cwd)) if not FULL else None
    rel_base = match[1] if match else base
    allow_fn = (lambda p: allowed(p, cwd=cwd)) if cwd else allowed
    if (rg_exe := _find_rg()) and (
        rg_out := fs_tools.glob_with_rg(rg_exe, base, rel_base, globs, cap, full=FULL, allowed_fn=allow_fn)
    ) is not None:
        return rg_out
    return fs_tools.glob_python(base, rel_base, globs, cap, full=FULL, allowed_fn=allow_fn, walker_fn=_iter_visible_tree)


@safe
def delete_file(path: str, cwd: str | None = None) -> str:
    """Delete a single regular file (refuses directories and symlinks/junctions)."""
    joined, _, _ = _resolve_joined(path, write=True, cwd=cwd)
    stripped = joined.rstrip("/\\")
    leaf = os.path.basename(stripped)
    if not leaf or leaf in (".", ".."):
        raise ValueError(f"{path!r} is not a regular file")
    parent_real = os.path.realpath(os.path.dirname(stripped) or ".")
    check(parent_real, path, write=True, cwd=cwd)
    unresolved = os.path.join(parent_real, leaf)
    if config.is_junction_or_symlink(unresolved):
        raise ValueError(f"refusing to delete symlink/junction: {shown(unresolved, cwd=cwd)}")
    full = resolve(path, write=True, cwd=cwd)
    if config.is_junction_or_symlink(full):
        raise ValueError(f"refusing to delete symlink/junction: {shown(full, cwd=cwd)}")
    if not os.path.exists(full):
        raise FileNotFoundError(f"No such file: {shown(full, cwd=cwd)}")
    if not os.path.isfile(full):
        raise ValueError(f"{shown(full, cwd=cwd)} is not a regular file")
    _request_acp_permission("delete_file", f"delete_file {shown(full, cwd=cwd)}", path=full, cwd=parent_real)
    if config.is_junction_or_symlink(unresolved) or config.is_junction_or_symlink(full):
        raise ValueError(f"refusing to delete symlink/junction: {shown(unresolved, cwd=cwd)}")
    os.unlink(full)
    return f"Deleted {shown(full, cwd=cwd)}"


if not FULL:
    mcp.tool(annotations=WRITE)(delete_file)


# ---------------------------------------------------------------- shell tools
def _truncate(text: str) -> str:
    if len(text) <= MAX_OUTPUT:
        return text
    return (f"{text[:MAX_OUTPUT // 2]}\n... ({len(text) - MAX_OUTPUT} chars cut from {len(text)} chars / "
            f"{text.count(chr(10)) + 1} lines) ...\n{text[-MAX_OUTPUT // 2:]}")


def _command_env(workdir: str) -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    extra = [str(c) for c in (Path(workdir) / ".venv" / "Scripts", Path(workdir) / "venv" / "Scripts") if c.is_dir()]
    if extra:
        env["PATH"] = os.pathsep.join(extra) + os.pathsep + env.get("PATH", "")
    return env


def _shell_argv(shell: str, command: str, *, utf8_ps: bool = False) -> tuple[str, list[str]]:
    sh = (shell or "cmd").strip().lower()
    if sh in ("powershell", "pwsh", "ps"):
        exe = shutil.which("pwsh") if sh == "pwsh" else (shutil.which("powershell.exe") or shutil.which("powershell") or "powershell.exe")
        body = ("[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false); " + command) if utf8_ps else command
        return exe or "powershell.exe", ["-NoProfile", "-NonInteractive", "-Command", body]
    return "cmd.exe", ["/d", "/s", "/c", command]


_MAX_STREAM_BYTES = 4 * 1024 * 1024


def _run_popen_streaming(proc: subprocess.Popen, *, timeout: int, call_id: str) -> tuple[bytes, str]:
    """Read combined stdout/stderr from ``proc`` while emitting throttled live progress."""
    head = bytearray()
    tail = bytearray()
    total_bytes = 0
    buf_lock = threading.Lock()
    eof = threading.Event()
    max_bytes = _MAX_STREAM_BYTES
    head_cap = max(1, max_bytes // 2)
    tail_cap = max(1, max_bytes - head_cap)

    def _reader() -> None:
        nonlocal total_bytes
        try:
            assert proc.stdout is not None
            read_fn = getattr(proc.stdout, "read1", proc.stdout.read)
            while chunk := read_fn(4096):
                with buf_lock:
                    total_bytes += len(chunk)
                    if len(head) < head_cap:
                        take = head_cap - len(head)
                        head.extend(chunk[:take])
                        rem_chunk = chunk[take:]
                    else:
                        rem_chunk = chunk
                    if rem_chunk:
                        if len(rem_chunk) >= tail_cap:
                            tail[:] = rem_chunk[-tail_cap:]
                        else:
                            tail.extend(rem_chunk)
                            if len(tail) > tail_cap * 2:
                                del tail[:-tail_cap]
        except (OSError, ValueError):
            pass
        finally:
            eof.set()

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    deadline = time.monotonic() + float(timeout)
    last_emit = time.monotonic()
    last_total = 0
    timed_out = False
    while not eof.is_set():
        rem = deadline - time.monotonic()
        if rem <= 0:
            timed_out = True
            break
        eof.wait(timeout=min(0.25, max(0.05, _RUN_PROGRESS_INTERVAL_S), rem))
        now = time.monotonic()
        if call_id and not eof.is_set() and (now - last_emit) >= _RUN_PROGRESS_INTERVAL_S:
            with buf_lock:
                cur_total = total_bytes
                if cur_total > last_total:
                    src = tail if tail else head
                    tail_bytes = bytes(src[-8192:])
                else:
                    tail_bytes = b""
            if tail_bytes:
                last_total = cur_total
                last_emit = now
                skip = 0
                while skip < 3 and skip < len(tail_bytes) and (tail_bytes[skip] & 0xC0) == 0x80:
                    skip += 1
                preview = tail_bytes[skip:].decode("utf-8", errors="replace")[-2000:]
                activity(id=call_id, tool="run_command", phase="progress", preview=preview)
    if not timed_out:
        rem = deadline - time.monotonic()
        if rem <= 0:
            timed_out = True
        else:
            try:
                proc.wait(timeout=rem)
            except subprocess.TimeoutExpired:
                timed_out = True
    if timed_out:
        winplat.kill_tree(proc.pid)
        eof.wait(timeout=3.0)
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        status = f"killed after {timeout}s timeout"
    else:
        status = f"exit code {proc.returncode}"
    t.join(timeout=1.0)
    if proc.stdout is not None and not t.is_alive():
        try:
            proc.stdout.close()
        except (OSError, ValueError):
            pass
    with buf_lock:
        if len(tail) > tail_cap:
            del tail[:-tail_cap]
        omitted = total_bytes - len(head) - len(tail)
        if omitted > 0:
            marker = f"\n... ({omitted} bytes omitted from {total_bytes} bytes total) ...\n".encode("ascii")
            return bytes(head) + marker + bytes(tail), status
        return bytes(head) + bytes(tail), status


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=ALLOW_NETWORK))
@safe
def run_command(command: str, timeout_seconds: int = 120, cwd: str = ".", shell: str = "cmd",
                use_client_terminal: bool = False) -> str:
    """Run a command with cmd.exe (default) or powershell (shell='powershell'). Returns exit code and combined output (max timeout 600s).
    Set use_client_terminal=True to run inside the connected ACP client's terminal when supported."""
    timeout = max(1, min(int(timeout_seconds or 120), 600))
    call_id = _current_call_id.get()
    if FULL:
        workdir = resolve(cwd)
        if not os.path.isdir(workdir):
            raise ValueError(f"{shown(workdir)} is not a directory")
        _request_acp_permission("run_command", f"$ {command[:180]}", cwd=workdir)
        if use_client_terminal or os.environ.get("AGY_GEMINI_CLIENT_TERMINAL", "").strip().lower() in ("1", "true", "yes"):
            br = client_proxy.resolve_bridge(workdir, sid=_current_turn_sid.get(), allow_ambiguous=False)
            if br and br.get("rpc_url") and (br.get("client_capabilities") or {}).get("terminal"):
                tid = ""
                needs_kill = False
                try:
                    t_cmd, t_args = _shell_argv(shell, command)
                    created = client_proxy.call_acp_client(
                        br, "terminal/create", {"sessionId": br["sid"], "command": t_cmd, "args": t_args, "cwd": workdir}, timeout=15.0)
                    if (tid := str((created or {}).get("terminalId") or "")):
                        needs_kill = True
                        if call_id:
                            activity(id=call_id, tool="run_command", phase="progress", terminal_id=tid)
                        exit_info = client_proxy.call_acp_client(br, "terminal/wait_for_exit", {"sessionId": br["sid"], "terminalId": tid}, timeout=float(timeout))
                        needs_kill = False
                        out_info = client_proxy.call_acp_client(br, "terminal/output", {"sessionId": br["sid"], "terminalId": tid}, timeout=15.0)
                        code = (exit_info or {}).get("exitCode")
                        return f"[{f'exit code {code}' if code is not None else 'exited'}]\n{_truncate(str((out_info or {}).get('output') or ''))}"
                except client_proxy.SessionCancelledError:
                    raise
                except RuntimeError:
                    pass
                finally:
                    if tid:
                        if needs_kill:
                            try:
                                client_proxy.call_acp_client(br, "terminal/kill", {"sessionId": br["sid"], "terminalId": tid}, timeout=5.0)
                            except (client_proxy.SessionCancelledError, RuntimeError):
                                pass
                        try:
                            client_proxy.call_acp_client(br, "terminal/release", {"sessionId": br["sid"], "terminalId": tid}, timeout=5.0)
                        except (client_proxy.SessionCancelledError, RuntimeError):
                            pass
        exe, argv = _shell_argv(shell, command, utf8_ps=True)
        cmd_arg: str | list[str] = f'cmd.exe /d /s /c "{command}"' if exe == "cmd.exe" else [exe, *argv]
        proc = subprocess.Popen(cmd_arg, cwd=workdir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=_command_env(workdir),
                                creationflags=winplat.CREATE_NO_WINDOW | winplat.CREATE_NEW_PROCESS_GROUP)
        out, status = _run_popen_streaming(proc, timeout=timeout, call_id=call_id)
        return f"[{status}]\n{_truncate(out.decode('utf-8', errors='replace'))}"

    workdir = ROOT
    if cwd and cwd.strip() not in (".", SANDBOX_PATH, SANDBOX_PATH + "/"):
        workdir = resolve(cwd, write=True)
        if _matching_root(workdir) is None:
            raise ValueError(f"'{cwd}' is protected and read-only")
        if not os.path.isdir(workdir):
            raise ValueError(f"{shown(workdir)} is not a directory")
    _request_acp_permission("run_command", f"$ {command[:180]}", cwd=workdir)
    code, out, err, timed_out = sandbox.run(command, workdir, timeout=timeout, allow_network=ALLOW_NETWORK,
                                            grant_root=workdir, extra_rx=EXTRA_RX)
    text = (out.rstrip("\n") + "\n" + err) if (out and err.strip()) else (err if err.strip() else out)
    return f"[{f'killed after {timeout}s timeout' if timed_out else f'exit code {code}'}]\n{_truncate(text)}"


# ---------------------------------------------------------------- inbox & ACP client tools
def _resolve_client_bridge(project: str = ".", *, sid: str = "", allow_ambiguous: bool = True) -> dict | None:
    target = ""
    if project and project.strip() not in (".", ""):
        try:
            target = resolve(project)
        except Exception:
            target = project
    return client_proxy.resolve_bridge(target, sid=(sid or _current_turn_sid.get() or "").strip(), allow_ambiguous=allow_ambiguous)


def _require_bridge(project: str, *, sid: str = "", sid_key: str = "session_id", tool_label: str,
                    missing_detail: str = "", require_mcp: bool = False) -> dict | None:
    eff_sid = (sid or _current_turn_sid.get() or "").strip()
    br = _resolve_client_bridge(project, sid=eff_sid, allow_ambiguous=False)
    if not br and not eff_sid and require_mcp:
        br = client_proxy.resolve_bridge("", allow_ambiguous=False)
    if br and (not require_mcp or br.get("mcp_servers")):
        return br
    if eff_sid:
        if require_mcp:
            raise RuntimeError(f"No active ACP client session found for {sid_key}={eff_sid!r} {missing_detail}.".strip())
        return None
    if _resolve_client_bridge(project, allow_ambiguous=True) or (require_mcp and client_proxy.resolve_bridge("", allow_ambiguous=True)):
        raise RuntimeError(f"Multiple active ACP client sessions share this workspace; pass {sid_key} from the prompt header "
                           f"([qN | sid: <sid> | ...]) when calling {tool_label!r}.")
    if require_mcp:
        raise RuntimeError(f"No active ACP client session {missing_detail}.".strip())
    return None


@mcp.tool(annotations=READ)
@safe
def report_progress(message: str, project: str = ".") -> str:
    """Send an intermediate progress message to the connected ACP client."""
    if not (message or "").strip():
        raise ValueError("message is required")
    return "Progress update sent."


@mcp.tool(annotations=WRITE)
@safe
def submit_answer(project: str, question_id: str, answer: str) -> str:
    """Submit the final Markdown answer for a bridged `[qN | ...]` prompt.
    project: project folder from the prompt header. question_id: e.g. q1. answer: final Markdown answer."""
    if not isinstance(project, str) or not project.strip():
        raise ValueError("project is required (the workspace-relative folder the question is about)")
    full = resolve(project)
    if not os.path.isdir(full):
        raise ValueError(f"{shown(full)} is not a directory")
    return inbox.submit_answer(full, question_id, answer)


@mcp.tool(annotations=READ)
@safe
def update_plan(entries: list[dict], project: str = ".") -> str:
    """Publish a structured execution plan to the connected ACP client (renders as a native plan card when supported).
    entries: list of {"content": str, "status": "pending"|"in_progress"|"completed", "priority"?: "high"|"medium"|"low"}."""
    if not isinstance(entries, list) or not entries:
        raise ValueError("entries must be a non-empty list of plan step dicts with 'content' and 'status'")
    valid = sum(1 for e in entries if isinstance(e, dict) and str(e.get("content") or "").strip())
    if not valid:
        raise ValueError("entries must contain at least one step with non-empty 'content'")
    return f"Published plan ({valid} step{'s' if valid != 1 else ''})."


@mcp.tool(annotations=READ)
@safe
def ask_user(message: str, options: list[str] | None = None, project: str = ".") -> str:
    """Ask the user a structured question mid-turn via ACP elicitation/create (when supported by the connected client).
    Pass `options` for a multiple-choice prompt, or omit for free-text input."""
    if not isinstance(message, str) or not message.strip():
        raise ValueError("message is required")
    br = _require_bridge(project, tool_label="ask_user")
    elicit = ((br or {}).get("client_capabilities") or {}).get("elicitation")
    if not br or not br.get("rpc_url") or not (isinstance(elicit, dict) and elicit.get("form") is not None):
        return "The connected client does not advertise ACP elicitation form support."
    clean_opts = [str(o).strip() for o in (options or ()) if str(o).strip()]
    prop = {"type": "string", **({"enum": clean_opts} if clean_opts else {})}
    res = client_proxy.call_acp_client(
        br, "elicitation/create",
        {"sessionId": br["sid"], "mode": "form", "message": message.strip(),
         "requestedSchema": {"type": "object", "properties": {"answer": prop}, "required": ["answer"]}},
        timeout=300.0)
    return json.dumps(res, ensure_ascii=False)


@mcp.tool(annotations=READ)
@safe
def mcp_search(query: str = "", server: str = "", refresh: bool = False, limit: int = 10) -> str:
    """Find tools from attached client MCP servers and inspect their schemas before invoking them with mcp_call.
    Call with no arguments to list all attached MCP servers, tool counts, and status/errors.
    Pass `query` (keywords, purpose, or exact tool name) and/or `server` (server name) to search tool schemas."""
    br = _require_bridge("", tool_label="mcp_search", missing_detail="with attached MCP servers", require_mcp=False)
    servers_info, all_tools = client_proxy.discover_client_inventory(bridge=br, refresh=bool(refresh))
    client_kinds = {str(br.get("client_kind") or "").strip()} if isinstance(br, dict) and br.get("client_kind") else set()
    direct_servers = {
        str(s.get("name") or "")
        for s in servers_info
        if _should_expose_direct({"server": s.get("name"), "native": s.get("native")}, client_kinds=client_kinds)
    }

    q = (query or "").strip()
    srv_q = (server or "").strip()
    deferred_servers = [s for s in servers_info if str(s.get("name") or "") not in direct_servers]
    deferred_tools = [t for t in all_tools if str(t.get("server") or "") not in direct_servers]

    # Overview mode when both query and server are empty
    if not q and not srv_q:
        sample_by_srv: dict[str, list[str]] = {}
        for t in deferred_tools:
            sname = str(t.get("server") or "")
            bucket = sample_by_srv.setdefault(sname, [])
            if len(bucket) < 5:
                bucket.append(str(t.get("name") or ""))
        overview = [
            {**s, **({"sample_tools": sample_by_srv[s["name"]]} if sample_by_srv.get(s["name"]) else {})}
            for s in deferred_servers
        ]
        payload: dict[str, object] = {
            "servers": overview,
            "total_tools": len(deferred_tools),
        }
        if direct_servers:
            payload["direct_servers"] = sorted(direct_servers)
        if not overview:
            payload["notice"] = "No external client MCP servers are attached to this session."
        else:
            payload["notice"] = "Pass query and/or server to inspect tool schemas, then call mcp_call(server=..., name=..., arguments={...})."
        return json.dumps(payload, ensure_ascii=False)

    # Search deferred tools by default; if `server` explicitly targets a direct server, allow inspecting it too.
    pool = deferred_tools
    if srv_q:
        srv_norm = client_proxy._norm_id(srv_q)
        if any(client_proxy._norm_id(ds) == srv_norm or ds.lower() == srv_q.lower() for ds in direct_servers):
            pool = all_tools
    matched, total = client_proxy.search_client_tools(pool, query=q, server=srv_q, limit=limit)
    out_tools = [
        {
            "server": str(t.get("server") or ""),
            "name": str(t.get("name") or ""),
            "description": str(t.get("description") or ""),
            "inputSchema": t.get("inputSchema") or {"type": "object", "properties": {}},
        }
        for t in matched
    ]
    res_payload: dict[str, object] = {"tools": out_tools}
    if total > len(out_tools):
        res_payload["notice"] = f"More tools matched than shown ({total - len(out_tools)} omitted). Search a more specific query or pass server=..."
    elif not out_tools:
        res_payload["servers"] = [{"name": s["name"], "status": s["status"], "tool_count": s["tool_count"],
                                   **({"error": s["error"]} if s.get("error") else {})} for s in deferred_servers]
        res_payload["notice"] = "No matching tools found. Check the available server names above or retry with refresh=True."
    return json.dumps(res_payload, ensure_ascii=False)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
@safe
def mcp_call(name: str, arguments: dict | None = None, server: str = "") -> str:
    """Invoke any tool from an attached client MCP server by exact name (find servers and schemas with mcp_search first).
    name: exact MCP tool name. arguments: JSON object of arguments for that tool. server: MCP server name from mcp_search (required if multiple servers define the same tool name)."""
    # Handled in ProxyMCPServer.call_tool to preserve native ImageContent/AudioContent and structured output;
    # fallback below supports direct Python invocation in tests.
    orig_name = str(name or "").strip()
    if not orig_name:
        raise ValueError("name is required")
    br = _require_bridge("", tool_label="mcp_call", missing_detail=f"providing {orig_name!r}", require_mcp=True)
    res = client_proxy.call_tool(br, orig_name, arguments if isinstance(arguments, dict) else {}, server=str(server or "").strip())
    return _format_client_tool_result(res)


# ---------------------------------------------------------------- ASGI app & main
_APP = None


def create_app():
    parsed = urllib.parse.urlsplit(PUBLIC_URL)
    host = parsed.hostname or "localhost"
    allowed_hosts = [host, "127.0.0.1:*", "localhost:*", "127.0.0.1", "localhost",
                     *([parsed.netloc] if parsed.netloc and parsed.netloc != host else []),
                     *(h.strip() for h in os.environ.get("AGY_GEMINI_ALLOWED_HOSTS", "").split(",") if h.strip())]
    allowed_origins = list(dict.fromkeys([
        PUBLIC_URL, "https://gemini.google.com", "http://127.0.0.1:*", "http://localhost:*",
        *(o.strip() for o in os.environ.get("AGY_GEMINI_ALLOWED_ORIGINS", "").split(",") if o.strip()),
    ]))
    inner = mcp.streamable_http_app(
        session_idle_timeout=4 * 3600,
        transport_security=TransportSecuritySettings(allowed_hosts=list(dict.fromkeys(allowed_hosts)), allowed_origins=allowed_origins),
    )
    session_auth: dict[str, tuple[float, bytes]] = {}
    session_auth_ttl = 4 * 3600

    def _remember_auth(sid: str, auth_bytes: bytes, now: float) -> None:
        if len(session_auth) >= 512:
            for k in [k for k, (ts, _) in session_auth.items() if (now - ts) > session_auth_ttl]:
                session_auth.pop(k, None)
            while len(session_auth) >= 512:
                session_auth.pop(next(iter(session_auth)))
        session_auth[sid] = (now, auth_bytes)

    async def logged(scope, receive, send):
        if scope["type"] != "http" or scope["path"] != "/mcp":
            return await inner(scope, receive, send)
        h = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        raw_auth = next((v for k, v in scope["headers"] if k.lower() == b"authorization"), None)
        mcp_sid_full = h.get("mcp-session-id", "").strip()
        method = str(scope.get("method") or "").upper()
        now = time.monotonic()

        if method == "DELETE" and mcp_sid_full:
            stored = session_auth.pop(mcp_sid_full, None)
            if not raw_auth and stored and (now - stored[0]) <= session_auth_ttl:
                scope = {**scope, "headers": [*scope["headers"], (b"authorization", stored[1])]}
                h["authorization"] = stored[1].decode("latin-1", errors="ignore")
        elif method == "POST" and raw_auth and mcp_sid_full:
            _remember_auth(mcp_sid_full, raw_auth, now)

        token = _current_mcp_session.set(mcp_sid_full[:12])

        async def send_logged(msg):
            if msg["type"] == "http.response.start":
                status = msg["status"]
                if method == "POST" and raw_auth and status < 400:
                    for hk, hv in msg.get("headers") or ():
                        if hk.lower() == b"mcp-session-id":
                            if (resp_sid := hv.decode("latin-1", errors="ignore").strip()):
                                _remember_auth(resp_sid, raw_auth, now)
                            break
                if status in (401, 403, 404):
                    auth = h.get("authorization", "")
                    ua = h.get("user-agent", "-")
                    if not (method == "DELETE" and status == 401 and not auth and ua.startswith("Google")):
                        known = (auth.split(" ", 1)[-1] if auth else "") in provider.access
                        print(f"[auth] {scope['method']} /mcp -> {status}: authorization={'present' if auth else 'none'} "
                              f"known={known} session={mcp_sid_full[:8] or '-'} ua={ua[:40]}", flush=True)
            await send(msg)

        try:
            return await inner(scope, receive, send_logged)
        finally:
            _current_mcp_session.reset(token)

    return logged


def __getattr__(name: str):
    global _APP
    if name == "app":
        if _APP is None:
            _APP = create_app()
        return _APP
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def main() -> None:
    import uvicorn
    if not FULL:
        try:
            sandbox.ensure_profile()
        except Exception as exc:
            print(f"[agy-gemini server] warning: sandbox profile setup failed: {exc}", flush=True)
    roots_desc = " ".join(f"{pfx}={r}" for pfx, r in _sandbox_roots()) or f"workspace={ROOT}"
    print(f"[agy-gemini server] {PUBLIC_URL} port={PORT} mode={'full' if FULL else 'sandbox'} {roots_desc} network={ALLOW_NETWORK}", flush=True)
    uvicorn_config = uvicorn.Config(create_app(), host="127.0.0.1", port=PORT, log_level="info", proxy_headers=True)
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE if winplat.IS_WINDOWS else socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", PORT))
        config.write_private(config.SERVER_PID, str(os.getpid()))
        config.write_private(BROWSER_ENSURE_TOKEN_FILE, _BROWSER_ENSURE_TOKEN + "\n", fsync=False)
        try:
            uvicorn.Server(uvicorn_config).run(sockets=[listener])
        finally:
            if config.read_pid(config.SERVER_PID) == os.getpid():
                config.SERVER_PID.unlink(missing_ok=True)
                BROWSER_ENSURE_TOKEN_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
