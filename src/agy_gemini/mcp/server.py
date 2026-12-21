"""AGY-Gemini MCP server: expose Windows workspace files, shell, and project Q&A over Streamable HTTP + OAuth 2.1."""

from __future__ import annotations

import asyncio
import contextvars
import copy
import functools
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
from agy_gemini.mcp import client_proxy, oauth, sandbox
from agy_gemini.runtime import inbox

if sys.stdout is None or sys.stderr is None:
    _log_f = open(config.open_log_file(config.SERVER_LOG, 5 * 1024 * 1024), "a", encoding="utf-8", errors="replace", buffering=1)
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
try:
    PROXY_MAX_TOOLS = max(0, int(str(_EFFECTIVE_ENV.get("PROXY_MAX_TOOLS") or "40").strip()))
except ValueError:
    PROXY_MAX_TOOLS = 40

client_proxy.BRIDGES_FILE = STATE_DIR / "client-bridges.json"
client_proxy.BRIDGES_LOCK = STATE_DIR / "client-bridges.lock"
client_proxy.TOOLS_CACHE_FILE = STATE_DIR / "client-tools-cache.json"

SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", ".next", ".turbo", "dist", "build", "out", "coverage", config.STATE_FOLDER}
SKIP_FILE_GLOBS = ("*.tsbuildinfo", "*.map", "*.min.js", "*.min.css")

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
UNHIDE = [_U(os.path.expanduser(p)) for p in _split_paths(os.environ.get("AGY_GEMINI_ALLOW", ""))]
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
    bridge_help = (
        'Deliver final answers for [qN | ...] prompts with submit_answer(project="<project>", question_id="<qN>", answer="<Markdown>"). '
        "Pass session_id=<id> (or agy_session_id when a tool already defines session_id) when sid: <id> appears in the prompt header. "
        f"Leave {config.STATE_FOLDER} untouched."
    )
    if FULL:
        return "Full-access Windows workspace. Pass cwd=<project> or absolute paths (relative paths without cwd resolve against the user's home directory). " + bridge_help
    extra_roots = [p for p, _ in _sandbox_roots()[1:]]
    roots_note = f"{SANDBOX_PATH} (plus {', '.join(extra_roots)})" if extra_roots else SANDBOX_PATH
    return f"Sandboxed Windows workspace at {roots_note} ({'network on' if ALLOW_NETWORK else 'no network'}). " + bridge_help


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


class ProxyMCPServer(MCPServer):
    """MCPServer that flattens connected ACP client MCP tools directly onto the top-level tool surface."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._proxied_routes: dict[str, tuple[str, str, str]] = {}

    def _build_proxied_tools(self, native_names: set[str]) -> list[MCPTool]:
        if PROXY_MAX_TOOLS <= 0:
            self._proxied_routes = {}
            return []
        proxied, routes, used = [], {}, set(native_names)
        for item in client_proxy.discover_client_tools():
            if len(proxied) >= PROXY_MAX_TOOLS:
                break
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
        self._proxied_routes = routes
        return proxied

    async def list_tools(self) -> list[MCPTool]:
        native = [_with_session_id_param(t) for t in await super().list_tools()]
        proxied = await asyncio.to_thread(self._build_proxied_tools, {t.name for t in native})
        return [*native, *proxied]

    async def call_tool(self, name: str, arguments: dict, context=None):
        if self._tool_manager.get_tool(name) is not None:
            args = dict(arguments) if isinstance(arguments, dict) else {}
            sid = str(args.pop("session_id", "") or "").strip()
            if sid and config.is_session_cancelled(sid):
                raise ToolError("This turn was cancelled by the user. Stop immediately and do not invoke further tools.")
            tok = _current_turn_sid.set(sid)
            try:
                return await super().call_tool(name, args, context)
            finally:
                _current_turn_sid.reset(tok)
        route = self._proxied_routes.get(name)
        if route is None:
            await asyncio.to_thread(self._build_proxied_tools, {t.name for t in self._tool_manager.list_tools()})
            route = self._proxied_routes.get(name)
        if route is None:
            return await super().call_tool(name, arguments, context)

        srv_name, orig_name, sid_key = route
        args = dict(arguments) if isinstance(arguments, dict) else {}
        sid = str(args.pop(sid_key, "") or "").strip()
        if sid and config.is_session_cancelled(sid):
            raise ToolError("This turn was cancelled by the user. Stop immediately and do not invoke further tools.")
        tok = _current_turn_sid.set(sid)
        try:
            call_id = _tool_begin(name, args)
            try:
                hint = next((str(args[k]).strip() for k in ("project", "cwd", "workdir", "path")
                             if isinstance(args.get(k), str) and args[k].strip()), "")
                br = _require_bridge(hint, sid=sid, sid_key=sid_key, tool_label=name,
                                     missing_detail=f"providing {orig_name!r} (server {srv_name!r})", require_mcp=True)
                res = await asyncio.to_thread(client_proxy.call_tool, br, orig_name, args, server=srv_name)
                contents, preview_text, raw_output = _build_client_tool_result(res)
                is_err = bool(res.get("isError"))
                extra = {"raw_output": raw_output} if raw_output is not None else {}
                activity(id=call_id, tool=name, phase="end", ok=not is_err, preview=preview_text[:2000], **extra)
                return CallToolResult(content=contents, is_error=is_err)
            except BaseException as exc:
                _tool_fail(call_id, name, exc)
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


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> Response:
    if ((request.client.host if request.client else "") or "") in ("127.0.0.1", "::1", "localhost"):
        return JSONResponse({"ok": True, "app": "agy-gemini", "workspace": ROOT,
                             "mode": "full" if FULL else "sandbox", "network": ALLOW_NETWORK})
    return JSONResponse({"ok": True, "app": "agy-gemini"})


@mcp.custom_route("/usage", methods=["GET"])
async def usage_endpoint(request: Request) -> Response:
    host = (request.client.host if request.client else "") or ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        return JSONResponse({"error": "localhost only"}, status_code=403)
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


# ---------------------------------------------------------------- path confinement
def _matching_root(full: str) -> tuple[str, str] | None:
    for prefix, root in sorted(_sandbox_roots(), key=lambda pair: len(pair[1]), reverse=True):
        if config.is_under(full, root):
            return prefix, root
    return None


def check(full: str, path: str, write: bool = False) -> str:
    if FULL:
        if _is_hidden(full):
            raise ValueError(f"'{path}' is protected and not accessible")
        if write and _under(full, READONLY):
            raise ValueError(f"'{path}' is protected and read-only")
    elif _matching_root(full) is None:
        raise ValueError(f"'{path}' is outside the workspace")
    return full


def allowed(full: str, write: bool = False) -> bool:
    try:
        check(full, full, write)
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


def resolve(path: str, write: bool = False, cwd: str | None = None) -> str:
    if FULL:
        p = _map_virtual_prefix_full(os.path.expanduser((path or ".").strip()))
        is_abs = os.path.isabs(p) or bool(re.match(r"^[A-Za-z]:", p))
        if not is_abs:
            eff_cwd = cwd or _session_default_cwd()
            base = resolve(eff_cwd, write=False) if eff_cwd else HOME
        else:
            base = HOME
        return check(os.path.realpath(os.path.join(base, p)), path, write)
    p = (path or ".").strip().replace("\\", "/")
    base, matched = ROOT, False
    for prefix, root in _sandbox_roots():
        if p == prefix or p.startswith(prefix + "/"):
            p, base, matched = p[len(prefix):].lstrip("/") or ".", root, True
            break
    if not matched and (os.path.isabs(p) or re.match(r"^[A-Za-z]:", p)):
        raise ValueError(f"Absolute paths must be under {', '.join(pfx for pfx, _ in _sandbox_roots())}")
    if not matched and cwd:
        base = resolve(cwd, write=False)
    return check(os.path.realpath(os.path.join(base, p)), path, write)


def open_checked(full: str, flags: int, *, write: bool = False) -> int:
    fd = os.open(full, flags | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0), 0o666)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{shown(full)} is not a regular file")
        if (real := winplat.final_path_by_handle(fd)):
            check(real, shown(full), write=write)
    except BaseException:
        os.close(fd)
        raise
    return fd


def shown(full: str) -> str:
    if FULL:
        return str(full)
    match = _matching_root(full)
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


def _touch_sid_activity(sid: str) -> None:
    if (marker := config.activity_ts_path(sid, ACTIVITY_LOG)) is None:
        return
    now = time.time()
    last = _SID_TOUCH_LAST.get(sid, 0.0)
    if now - last < _SID_TOUCH_DEBOUNCE_S and marker.exists():
        return
    if len(_SID_TOUCH_LAST) > 256:
        _SID_TOUCH_LAST.clear()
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
        for prefix, root in sorted(_sandbox_roots(), key=lambda pair: len(pair[1]), reverse=True):
            msg = msg.replace(root, prefix).replace(root.replace("\\", "/"), prefix)
    return msg


def _result_ok(tool_name: str, result: object) -> bool:
    if tool_name != "run_command":
        return True
    text = str(result or "")
    return not (text.startswith("[killed ") or (text.startswith("[exit code ") and not text.startswith("[exit code 0]")))


def _tool_begin(name: str, kwargs: dict) -> str:
    try:
        print(f"[tool] {name} {str(kwargs)[:160]}", flush=True)
    except OSError:
        pass
    call_id = secrets.token_hex(6)
    activity(id=call_id, tool=name, phase="start", args={k: (v[:4000] if isinstance(v, str) else v) for k, v in kwargs.items()})
    return call_id


def _tool_fail(call_id: str, name: str, exc: BaseException) -> None:
    if isinstance(exc, (ValueError, OSError, re.error, RuntimeError)):
        msg = _mask_host_paths(f"{type(exc).__name__}: {exc}")
        activity(id=call_id, tool=name, phase="end", ok=False, preview=msg[:2000])
        raise ToolError(msg) from exc
    activity(id=call_id, tool=name, phase="end", ok=False, preview=repr(exc)[:2000])
    raise exc


def safe(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        call_id = _tool_begin(fn.__name__, kwargs)
        try:
            result = fn(*args, **kwargs)
        except BaseException as exc:
            _tool_fail(call_id, fn.__name__, exc)
        activity(id=call_id, tool=fn.__name__, phase="end", ok=_result_ok(fn.__name__, result), preview=str(result)[:2000])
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


def _format_read_chunk(full: str, offset: int = 1, limit: int = 2000) -> str:
    start, lim = max(int(offset or 1), 1), max(1, min(int(limit or 2000), 20000))
    chunk, total = [], 0
    with open(open_checked(full, os.O_RDONLY), encoding="utf-8", errors="replace") as f:
        for idx, line in enumerate(f, 1):
            total = idx
            if start <= idx < start + lim:
                chunk.append((idx, line))
    if total == 0:
        return "(empty file)"
    end = chunk[-1][0] if chunk else start - 1
    header = f"[lines {start}-{end} of {total}]" if chunk else f"[offset {start} past end of {total} lines]"
    body = "".join(f"{i}|{line}" for i, line in chunk)
    if body and not body.endswith("\n"):
        body += "\n"
    return header + "\n" + body + (f"... ({total - end} more lines)" if chunk and end < total else "")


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
    return _format_read_chunk(full, offset, limit)


def _best_line_hints(text: str, old_string: str, limit: int = 3) -> str:
    needle = next((ln.strip() for ln in old_string.splitlines() if ln.strip()), "")
    if not needle:
        return ""
    tokens = re.findall(r"[A-Za-z0-9_]{3,}", needle)[:5]
    hits = [idx for idx, line in enumerate(text.splitlines(), 1)
            if (s := line.strip()) and (needle in s or (tokens and sum(t in s for t in tokens) >= max(1, len(tokens) // 2 + 1)))][:limit]
    return f" (closest line(s): {', '.join(map(str, hits))})" if hits else ""


def _apply_edit_text(text: str, old_string: str, new_string: str, replace_all: bool = False) -> tuple[str, int]:
    if not old_string:
        raise ValueError("old_string must not be empty")
    target_old, target_new = old_string, new_string
    count = text.count(target_old)
    if count == 0 and "\r\n" in text and "\r\n" not in target_old and "\n" in target_old:
        crlf_old = target_old.replace("\n", "\r\n")
        if (count := text.count(crlf_old)):
            target_old, target_new = crlf_old, target_new.replace("\r\n", "\n").replace("\n", "\r\n")
    if count > 0:
        if count > 1 and not replace_all:
            raise ValueError(f"old_string matches {count} times; add context or set replace_all")
        return (text.replace(target_old, target_new) if replace_all else text.replace(target_old, target_new, 1)), (count if replace_all else 1)

    eol = "\r\n" if "\r\n" in text else "\n"
    file_lines = text.splitlines(keepends=True)
    old_lines = [ln.strip() for ln in old_string.splitlines()]
    while old_lines and not old_lines[0]:
        old_lines.pop(0)
    while old_lines and not old_lines[-1]:
        old_lines.pop()
    if old_lines and len(old_lines) <= len(file_lines):
        span = len(old_lines)
        matches = [i for i in range(len(file_lines) - span + 1)
                   if all(file_lines[i + j].strip() == old_lines[j] for j in range(span))]
        if len(matches) == 1:
            idx = matches[0]
            file_indent = file_lines[idx][:len(file_lines[idx]) - len(file_lines[idx].lstrip())]
            old_first = next((ln for ln in old_string.splitlines() if ln.strip()), "")
            old_indent = old_first[:len(old_first) - len(old_first.lstrip())]
            rebuilt = [
                eol if not ln.strip() else
                (file_indent + ln[len(old_indent):] + eol) if (old_indent and ln.startswith(old_indent)) else
                ((file_indent if not old_indent and not ln.startswith((" ", "\t")) else "") + ln + eol)
                for ln in new_string.splitlines()
            ]
            if not file_lines[idx + span - 1].endswith(("\n", "\r\n")) and rebuilt:
                rebuilt[-1] = rebuilt[-1].rstrip("\r\n")
            return "".join(file_lines[:idx]) + "".join(rebuilt) + "".join(file_lines[idx + span:]), 1
        if len(matches) > 1:
            raise ValueError(f"old_string matches {len(matches)}+ spans (ignoring indentation); add context")
    raise ValueError("old_string not found in file" + _best_line_hints(text, old_string))


@mcp.tool(annotations=WRITE)
@safe
def write_file(path: str, content: str, cwd: str | None = None) -> str:
    """Create a file, or overwrite it completely. Parent folders are created as needed."""
    full = resolve(path, write=True, cwd=cwd)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    existed = os.path.exists(full)
    fd = open_checked(full, os.O_WRONLY | os.O_CREAT, write=True)
    os.ftruncate(fd, 0)
    with open(fd, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    return f"{'Overwrote' if existed else 'Created'} {shown(full)} ({len(content)} chars)"


@mcp.tool(annotations=WRITE)
@safe
def edit_file(path: str, old_string: str, new_string: str, replace_all: bool = False, cwd: str | None = None) -> str:
    """Replace text in a file (exact, CRLF/LF-tolerant, or single-match indent-tolerant)."""
    full = resolve(path, write=True, cwd=cwd)
    with open(open_checked(full, os.O_RDWR, write=True), "r+", encoding="utf-8", newline="") as f:
        updated, count = _apply_edit_text(f.read(), old_string, new_string, replace_all=replace_all)
        f.seek(0)
        f.truncate()
        f.write(updated)
    return f"Edited {shown(full)} ({count} replacement{'s' if count != 1 else ''})"


@functools.lru_cache(maxsize=1)
def _find_rg() -> str | None:
    if (rg := shutil.which("rg")):
        return rg
    if os.name == "nt" and (lad := os.environ.get("LOCALAPPDATA", "")):
        for cand in (Path(lad) / "Microsoft" / "WinGet" / "Packages").glob("BurntSushi.ripgrep*/**/rg.exe"):
            if cand.is_file():
                return str(cand)
    return None


def _expand_brace_globs(glob_pattern: str) -> list[str]:
    pat = (glob_pattern or "*").strip()
    if not (m := re.search(r"\{([^{}]+)\}", pat)):
        return [pat]
    return [x for part in m.group(1).split(",") for x in _expand_brace_globs(pat[:m.start()] + part.strip() + pat[m.end():])] or [pat]


def _search_with_rg(rg_exe: str, base: str, rel_base: str, pattern: str, file_glob: str,
                    mode: str, context: int, max_results: int) -> str | None:
    args = [rg_exe, "--no-heading", "--color=never", "--line-number", "--with-filename", "--max-filesize", "2M"]
    if not os.path.isfile(base):
        if file_glob and file_glob != "*":
            args.extend(["--glob", file_glob])
        args.extend(x for s in sorted(SKIP_DIRS) for x in ("--glob", f"!{s}/**"))
        args.extend(x for g in SKIP_FILE_GLOBS for x in ("--glob", f"!{g}"))
    if mode == "files":
        args.append("--files-with-matches")
    elif mode == "count":
        args.append("--count")
    elif context > 0:
        args.extend(["-C", str(context), "--field-context-separator", "\t"])
    args.extend(["-e", pattern, base])
    flags = winplat.CREATE_NO_WINDOW if winplat.IS_WINDOWS else 0
    try:
        proc = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    timed_out = False

    def _kill_on_timeout():
        nonlocal timed_out
        timed_out = True
        try:
            proc.kill()
        except OSError:
            pass

    timer = threading.Timer(20.0, _kill_on_timeout)
    timer.daemon = True
    timer.start()
    hits, file_cache, capped = [], {}, False
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            raw = raw.rstrip("\r\n")
            if raw == "--":
                if mode == "content" and context > 0:
                    hits.append("--")
                continue
            if mode == "files":
                fp, tail = raw, ""
            elif context > 0 and (m := re.match(r"^([^\t]+)\t(\d+)\t(.*)$", raw)):
                fp, tail = m.group(1), f"-{m.group(2)}-{m.group(3)[:300]}"
            elif (m := re.match(r"^((?:[A-Za-z]:)?[^:]+):(\d+):(.*)$", raw)):
                fp, tail = m.group(1), f":{m.group(2)}: {m.group(3).rstrip()[:300]}"
            elif (m := re.match(r"^((?:[A-Za-z]:)?[^:]+):(\d+)$", raw)):
                fp, tail = m.group(1), f":{m.group(2)}"
            else:
                continue
            if fp not in file_cache:
                real = "" if config.is_junction_or_symlink(fp) else os.path.realpath(fp)
                ok = bool(real) and config.is_under(real, base) and allowed(real)
                file_cache[fp] = (ok, (fp if FULL else os.path.relpath(real, rel_base).replace(os.sep, "/")) if ok else "")
            if file_cache[fp][0]:
                hits.append(file_cache[fp][1] + tail)
                if len(hits) >= max_results:
                    hits.append(f"... (max_results {max_results} reached)")
                    capped = True
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    break
    finally:
        timer.cancel()
        try:
            if proc.stdout:
                proc.stdout.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass
    if timed_out and not hits:
        return None
    if capped or hits:
        return "\n".join(hits)
    if proc.returncode == 1:
        return "No matches"
    if proc.returncode != 0:
        return None
    return "No matches"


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
    match = _matching_root(base) if not FULL else None
    rel_base = match[1] if match else ROOT

    if (rg_exe := _find_rg()) and (rg_out := _search_with_rg(rg_exe, base, rel_base, pattern, file_glob, mode, ctx, cap)) is not None:
        return rg_out

    include_globs = _expand_brace_globs(file_glob)
    is_file = os.path.isfile(base)
    walker = [(os.path.dirname(base), [], [os.path.basename(base)])] if is_file else _iter_visible_tree(base, sort=False)
    hits: list[str] = []
    for dirpath, _, filenames in walker:
        for name in filenames:
            if not is_file and (any(Path(name).match(g) for g in SKIP_FILE_GLOBS) or not any(Path(name).match(g) for g in include_globs)):
                continue
            fp = os.path.join(dirpath, name)
            try:
                if config.is_junction_or_symlink(fp) or os.path.getsize(fp) > 2_000_000:
                    continue
                real = os.path.realpath(fp)
                if not config.is_under(real, base) or not allowed(real):
                    continue
                with open(fp, encoding="utf-8", errors="strict") as f:
                    lines = f.read().splitlines()
                sp = fp if FULL else os.path.relpath(fp, rel_base).replace(os.sep, "/")
                if mode == "files":
                    if any(rx.search(ln) for ln in lines):
                        hits.append(sp)
                elif mode == "count":
                    if (c := sum(1 for ln in lines if rx.search(ln))):
                        hits.append(f"{sp}:{c}")
                else:
                    matched = [i for i, ln in enumerate(lines) if rx.search(ln)]
                    emitted: set[int] = set()
                    for idx in matched:
                        lo, hi = (idx, idx + 1) if ctx == 0 else (max(0, idx - ctx), min(len(lines), idx + ctx + 1))
                        if ctx > 0 and hits and (lo - 1) not in emitted:
                            hits.append("--")
                        for j in range(lo, hi):
                            if j not in emitted:
                                emitted.add(j)
                                sep = ":" if j == idx else "-"
                                hits.append(f"{sp}{sep}{j + 1}{sep} {lines[j].rstrip()[:300]}")
                                if len(hits) >= cap:
                                    return "\n".join(hits) + f"\n... (max_results {cap} reached)"
                if len(hits) >= cap:
                    return "\n".join(hits) + f"\n... (max_results {cap} reached)"
            except (UnicodeDecodeError, OSError):
                continue
    return "\n".join(hits) or "No matches"


def _glob_with_rg(rg_exe: str, base: str, rel_base: str, globs: list[str], cap: int) -> str | None:
    args = [rg_exe, "--files", "--no-ignore", "--color=never"]
    for g in globs:
        if g and g != "*":
            args.extend(["--glob", g])
    args.extend(x for s in sorted(SKIP_DIRS) for x in ("--glob", f"!{s}/**"))
    args.append(base)
    flags = winplat.CREATE_NO_WINDOW if winplat.IS_WINDOWS else 0
    try:
        proc = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    timed_out = False

    def _kill_on_timeout():
        nonlocal timed_out
        timed_out = True
        try:
            proc.kill()
        except OSError:
            pass

    timer = threading.Timer(15.0, _kill_on_timeout)
    timer.daemon = True
    timer.start()
    hits, capped = [], False
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            fp = raw.rstrip("\r\n")
            if not fp or config.is_junction_or_symlink(fp):
                continue
            real = os.path.realpath(fp)
            if config.is_under(real, base) and allowed(real):
                hits.append(fp if FULL else os.path.relpath(real, rel_base).replace(os.sep, "/"))
                if len(hits) >= cap:
                    hits.append(f"... (max_results {cap} reached)")
                    capped = True
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    break
    finally:
        timer.cancel()
        try:
            if proc.stdout:
                proc.stdout.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass
    if timed_out and not hits:
        return None
    if capped or hits:
        return "\n".join(hits)
    if proc.returncode in (0, 1):
        return "No matches"
    return None


@mcp.tool(annotations=READ)
@safe
def glob(pattern: str, path: str = ".", max_results: int = 500, cwd: str | None = None) -> str:
    """Find files matching a glob pattern (supports ** and {a,b} braces), skipping ignored/hidden folders."""
    base = resolve(path, cwd=cwd)
    if not os.path.isdir(base):
        raise ValueError(f"{shown(base)} is not a directory")
    globs = _expand_brace_globs((pattern or "*").strip().replace("\\", "/"))
    cap = max(1, min(int(max_results or 500), 2000))
    match = _matching_root(base) if not FULL else None
    rel_base = match[1] if match else base
    if (rg_exe := _find_rg()) and (rg_out := _glob_with_rg(rg_exe, base, rel_base, globs, cap)) is not None:
        return rg_out
    hits: list[str] = []
    for dirpath, _, filenames in _iter_visible_tree(base):
        for name in filenames:
            fp = os.path.join(dirpath, name)
            if config.is_junction_or_symlink(fp):
                continue
            rel = os.path.relpath(fp, base).replace(os.sep, "/")
            if not any(Path(rel).match(g) or (g.startswith("**/") and Path(rel).match(g[3:])) or ("/" not in g and Path(name).match(g)) for g in globs):
                continue
            real = os.path.realpath(fp)
            if config.is_under(real, base) and allowed(real):
                hits.append(fp if FULL else os.path.relpath(real, rel_base).replace(os.sep, "/"))
                if len(hits) >= cap:
                    return "\n".join([*hits, f"... (max_results {cap} reached)"])
    return "\n".join(hits) or "No matches"


@safe
def delete_file(path: str, cwd: str | None = None) -> str:
    """Delete a single regular file (refuses directories and symlinks/junctions)."""
    full = resolve(path, write=True, cwd=cwd)
    if config.is_junction_or_symlink(full):
        raise ValueError(f"refusing to delete symlink/junction: {shown(full)}")
    if not os.path.exists(full):
        raise FileNotFoundError(f"No such file: {shown(full)}")
    if not os.path.isfile(full):
        raise ValueError(f"{shown(full)} is not a regular file")
    os.unlink(full)
    return f"Deleted {shown(full)}"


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


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=ALLOW_NETWORK))
@safe
def run_command(command: str, timeout_seconds: int = 120, cwd: str = ".", shell: str = "cmd",
                use_client_terminal: bool = False) -> str:
    """Run a command with cmd.exe (default) or powershell (shell='powershell'). Returns exit code and combined output (max timeout 600s).
    Set use_client_terminal=True to run inside the connected ACP client's terminal when supported."""
    timeout = max(1, min(int(timeout_seconds or 120), 600))
    if FULL:
        workdir = resolve(cwd)
        if not os.path.isdir(workdir):
            raise ValueError(f"{shown(workdir)} is not a directory")
        if use_client_terminal or os.environ.get("AGY_GEMINI_CLIENT_TERMINAL", "").strip().lower() in ("1", "true", "yes"):
            br = client_proxy.resolve_bridge(workdir, sid=_current_turn_sid.get(), allow_ambiguous=False)
            if br and br.get("rpc_url") and (br.get("client_capabilities") or {}).get("terminal"):
                tid = ""
                try:
                    t_cmd, t_args = _shell_argv(shell, command)
                    created = client_proxy.call_acp_client(
                        br, "terminal/create", {"sessionId": br["sid"], "command": t_cmd, "args": t_args, "cwd": workdir}, timeout=15.0)
                    if (tid := str((created or {}).get("terminalId") or "")):
                        exit_info = client_proxy.call_acp_client(br, "terminal/wait_for_exit", {"sessionId": br["sid"], "terminalId": tid}, timeout=float(timeout))
                        out_info = client_proxy.call_acp_client(br, "terminal/output", {"sessionId": br["sid"], "terminalId": tid}, timeout=15.0)
                        code = (exit_info or {}).get("exitCode")
                        return f"[{f'exit code {code}' if code is not None else 'exited'}]\n{_truncate(str((out_info or {}).get('output') or ''))}"
                except RuntimeError:
                    pass
                finally:
                    if tid:
                        try:
                            client_proxy.call_acp_client(br, "terminal/release", {"sessionId": br["sid"], "terminalId": tid}, timeout=5.0)
                        except RuntimeError:
                            pass
        exe, argv = _shell_argv(shell, command, utf8_ps=True)
        cmd_arg: str | list[str] = f'cmd.exe /d /s /c "{command}"' if exe == "cmd.exe" else [exe, *argv]
        proc = subprocess.Popen(cmd_arg, cwd=workdir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=_command_env(workdir),
                                creationflags=winplat.CREATE_NO_WINDOW | winplat.CREATE_NEW_PROCESS_GROUP)
        try:
            out, _ = proc.communicate(timeout=timeout)
            status = f"exit code {proc.returncode}"
        except subprocess.TimeoutExpired:
            winplat.kill_tree(proc.pid)
            try:
                out, _ = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                out = b""
            status = f"killed after {timeout}s timeout"
        return f"[{status}]\n{_truncate((out or b'').decode('utf-8', errors='replace'))}"

    workdir = ROOT
    if cwd and cwd.strip() not in (".", SANDBOX_PATH, SANDBOX_PATH + "/"):
        workdir = resolve(cwd)
        if not os.path.isdir(workdir):
            raise ValueError(f"{shown(workdir)} is not a directory")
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

    async def logged(scope, receive, send):
        if scope["type"] != "http" or scope["path"] != "/mcp":
            return await inner(scope, receive, send)
        h = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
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
            if len(session_auth) > 512:
                session_auth.clear()
            session_auth[mcp_sid_full] = (now, raw_auth)

        token = _current_mcp_session.set(mcp_sid_full[:12])

        async def send_logged(msg):
            if msg["type"] == "http.response.start":
                status = msg["status"]
                if method == "POST" and raw_auth and status < 400:
                    for hk, hv in msg.get("headers") or ():
                        if hk.lower() == b"mcp-session-id":
                            resp_sid = hv.decode("latin-1", errors="ignore").strip()
                            if resp_sid:
                                if len(session_auth) > 512:
                                    session_auth.clear()
                                session_auth[resp_sid] = (now, raw_auth)
                            break
                if status in (401, 403, 404):
                    auth = h.get("authorization", "")
                    known = (auth.split(" ", 1)[-1] if auth else "") in provider.access
                    print(f"[auth] {scope['method']} /mcp -> {status}: authorization={'present' if auth else 'none'} "
                          f"known={known} session={mcp_sid_full[:8] or '-'} ua={h.get('user-agent', '-')[:40]}", flush=True)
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
        try:
            uvicorn.Server(uvicorn_config).run(sockets=[listener])
        finally:
            if config.read_pid(config.SERVER_PID) == os.getpid():
                config.SERVER_PID.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
