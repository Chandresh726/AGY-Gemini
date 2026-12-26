"""Client-aware MCP proxy and bidirectional ACP local RPC client."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import queue
import re
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from agy_gemini.core import config, winplat

BRIDGES_FILE = config.STATE_DIR / "client-bridges.json"
BRIDGES_LOCK = config.STATE_DIR / "client-bridges.lock"
TOOLS_CACHE_FILE = config.STATE_DIR / "client-tools-cache.json"
_TOOLS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_TOOLS_ERROR_CACHE: dict[str, tuple[float, str]] = {}
_TOOLS_CACHE_TTL_S = 60.0
_TOOLS_CACHE_LOCK = threading.Lock()
_HTTP_SESSIONS: dict[tuple[str, tuple[tuple[str, str], ...]], tuple[float, str]] = {}
_HTTP_SESSIONS_TTL_S = 600.0
_HTTP_SESSIONS_LOCK = threading.Lock()
_STDIO_POOL: dict[str, "_StdioSession"] = {}
_STDIO_POOL_TTL_S = 300.0
_STDIO_POOL_LOCK = threading.Lock()
_BRIDGES_CACHE: tuple[str, int, int, float, dict[str, dict[str, Any]]] | None = None
_BRIDGES_CACHE_GEN = 0
_BRIDGES_CACHE_LOCK = threading.Lock()
_BRIDGES_PID_TTL_S = 2.0

_MCP_INIT_MSG = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "agy-gemini-proxy", "version": "1.0"}},
}
_MCP_INITIALIZED_MSG = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def _read_raw_bridges() -> dict[str, dict[str, Any]]:
    data = config.read_json(BRIDGES_FILE, {})
    return data if isinstance(data, dict) else {}


def _prune_dead(data: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {sid: e for sid, e in data.items()
            if isinstance(e, dict) and (int(e.get("pid") or 0) <= 0 or winplat.pid_alive(int(e["pid"])))}


def register_bridge(
    sid: str, *, cwd: str, client_kind: str = "generic",
    client_capabilities: dict[str, Any] | None = None, mcp_servers: list[dict[str, Any]] | None = None,
    rpc_url: str = "", rpc_token: str = "",
) -> None:
    global _BRIDGES_CACHE, _BRIDGES_CACHE_GEN
    if not sid:
        return
    with config.file_lock(BRIDGES_LOCK):
        data = _prune_dead(_read_raw_bridges())
        data[sid] = {
            "sid": sid, "pid": os.getpid(), "cwd": os.path.normpath(cwd or os.getcwd()),
            "client_kind": client_kind or "generic", "client_capabilities": dict(client_capabilities or {}),
            "mcp_servers": list(mcp_servers or []), "rpc_url": rpc_url or "", "rpc_token": rpc_token or "",
            "updated": time.time(),
        }
        config.write_private(BRIDGES_FILE, json.dumps(data), fsync=False)
        with _BRIDGES_CACHE_LOCK:
            _BRIDGES_CACHE = None
            _BRIDGES_CACHE_GEN += 1


def unregister_bridge(sid: str) -> None:
    global _BRIDGES_CACHE, _BRIDGES_CACHE_GEN
    if not sid:
        return
    try:
        marker = config.activity_ts_path(sid)
        if marker is not None:
            marker.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        with config.file_lock(BRIDGES_LOCK):
            data = _prune_dead(_read_raw_bridges())
            if sid in data:
                data.pop(sid, None)
                config.write_private(BRIDGES_FILE, json.dumps(data), fsync=False)
                with _BRIDGES_CACHE_LOCK:
                    _BRIDGES_CACHE = None
                    _BRIDGES_CACHE_GEN += 1
    except OSError:
        pass


def active_bridges() -> dict[str, dict[str, Any]]:
    global _BRIDGES_CACHE, _BRIDGES_CACHE_GEN
    with _BRIDGES_CACHE_LOCK:
        gen = _BRIDGES_CACHE_GEN
    try:
        st = BRIDGES_FILE.stat()
    except OSError:
        with _BRIDGES_CACHE_LOCK:
            _BRIDGES_CACHE = None
            _BRIDGES_CACHE_GEN += 1
        return {}
    now, key_path = time.monotonic(), str(BRIDGES_FILE)
    with _BRIDGES_CACHE_LOCK:
        cached = _BRIDGES_CACHE
    if cached and cached[0] == key_path and cached[1] == st.st_mtime_ns and cached[2] == st.st_size and (now - cached[3]) < _BRIDGES_PID_TTL_S:
        return dict(cached[4])
    alive = _prune_dead(_read_raw_bridges())
    with _BRIDGES_CACHE_LOCK:
        if _BRIDGES_CACHE_GEN == gen:
            _BRIDGES_CACHE = (key_path, st.st_mtime_ns, st.st_size, now, alive)
    return dict(alive)


def _disambiguate_by_active_turn(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    live_sids = config.active_session_ids()
    if not live_sids:
        return None
    running = [e for e in entries if str(e.get("sid") or "").strip() in live_sids]
    return running[0] if len(running) == 1 else None


def resolve_bridge(project_or_cwd: str = "", *, sid: str = "", allow_ambiguous: bool = True) -> dict[str, Any] | None:
    bridges = active_bridges()
    if not bridges:
        return None
    if (clean_sid := (sid or "").strip()):
        return bridges.get(clean_sid)
    target = os.path.normpath(project_or_cwd) if project_or_cwd else ""
    if target:
        best: list[dict[str, Any]] = []
        best_len = -1
        for entry in bridges.values():
            bcwd = os.path.normpath(str(entry.get("cwd") or ""))
            if bcwd and (config.is_under(target, bcwd) or config.is_under(bcwd, target)):
                if len(bcwd) > best_len:
                    best, best_len = [entry], len(bcwd)
                elif len(bcwd) == best_len:
                    best.append(entry)
        if len(best) == 1:
            return best[0]
        if len(best) > 1:
            if (unique := _disambiguate_by_active_turn(best)) is not None:
                return unique
            return max(best, key=lambda e: float(e.get("updated") or 0)) if allow_ambiguous else None
    if len(bridges) == 1:
        return next(iter(bridges.values()))
    if (unique := _disambiguate_by_active_turn(list(bridges.values()))) is not None:
        return unique
    if not target and allow_ambiguous:
        return max(bridges.values(), key=lambda e: float(e.get("updated") or 0))
    return None


def _normalize_kv(raw: Any) -> dict[str, str]:
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items() if k}
    if isinstance(raw, list):
        return {str(i["name"]): str(i.get("value") or "") for i in raw if isinstance(i, dict) and i.get("name")}
    return {}


def _http_post_raw(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float, label: str) -> tuple[str, str, str]:
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with config.opener_for_url(url).open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            ct = resp.headers.get("Content-Type", "")
            sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id") or ""
            return body, ct, sid
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")[:400]
        except OSError:
            pass
        finally:
            e.close()
        raise RuntimeError(f"{label} HTTP {e.code}: {err_body or e.reason}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"{label} error: {e.reason}") from e


def _parse_mcp_http_body(body: str, content_type: str, *, request_id: Any = None) -> dict[str, Any]:
    text = (body or "").strip()
    if not text:
        return {}
    if "text/event-stream" in (content_type or "").lower() or text.startswith(("event:", "data:")):
        id_match: dict[str, Any] | None = None
        rpc_resp: dict[str, Any] | None = None
        last: dict[str, Any] = {}
        for line in text.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload and payload != "[DONE]":
                    try:
                        if isinstance(parsed := json.loads(payload), dict):
                            last = parsed
                            if (
                                request_id is not None
                                and type(parsed.get("id")) is type(request_id)
                                and parsed.get("id") == request_id
                                and ("result" in parsed or "error" in parsed)
                            ):
                                id_match = parsed
                            elif "result" in parsed or "error" in parsed:
                                rpc_resp = parsed
                    except ValueError:
                        pass
        if id_match is not None:
            return id_match
        if rpc_resp is not None:
            return rpc_resp
        if last:
            return last
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {"result": parsed}
    except ValueError as e:
        raise RuntimeError(f"Invalid MCP HTTP response: {e}") from e


def _http_post_jsonrpc(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float) -> tuple[dict[str, Any], str]:
    req_headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **headers}
    body, ct, sid = _http_post_raw(url, req_headers, payload, timeout, f"MCP ({url})")
    return _parse_mcp_http_body(body, ct, request_id=payload.get("id")), sid


def _http_session_key(url: str, base_headers: dict[str, str]) -> tuple[str, tuple[tuple[str, str], ...]]:
    return (url, tuple(sorted((k.lower(), v) for k, v in base_headers.items())))


def _http_init_session(url: str, base_headers: dict[str, str], timeout: float) -> str:
    init_resp, sess_id = _http_post_jsonrpc(url, base_headers, _MCP_INIT_MSG, timeout=min(timeout, 20.0))
    if "error" in init_resp:
        raise RuntimeError(f"MCP initialize failed: {init_resp['error']}")
    hdrs = {**base_headers, "Mcp-Session-Id": sess_id} if sess_id else base_headers
    try:
        _http_post_jsonrpc(url, hdrs, _MCP_INITIALIZED_MSG, timeout=5.0)
    except RuntimeError:
        pass
    if sess_id:
        with _HTTP_SESSIONS_LOCK:
            _HTTP_SESSIONS[_http_session_key(url, base_headers)] = (time.monotonic(), sess_id)
    return sess_id


def _http_mcp_request(srv: dict[str, Any], method: str, params: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
    url = str(srv.get("url") or "").strip()
    if not url:
        raise RuntimeError("MCP HTTP server entry is missing 'url'")
    base_headers = _normalize_kv(srv.get("headers"))
    skey = _http_session_key(url, base_headers)
    with _HTTP_SESSIONS_LOCK:
        entry = _HTTP_SESSIONS.get(skey)
        cached_sid = entry[1] if entry and (time.monotonic() - entry[0]) < _HTTP_SESSIONS_TTL_S else ""

    def _send(sid: str):
        hdrs = {**base_headers, "Mcp-Session-Id": sid} if sid else dict(base_headers)
        return _http_post_jsonrpc(url, hdrs, {"jsonrpc": "2.0", "id": 2, "method": method, "params": params}, timeout=timeout)

    sess_id = cached_sid or _http_init_session(url, base_headers, timeout)
    try:
        resp, new_sid = _send(sess_id)
    except RuntimeError:
        if not cached_sid:
            raise
        with _HTTP_SESSIONS_LOCK:
            _HTTP_SESSIONS.pop(skey, None)
        sess_id = _http_init_session(url, base_headers, timeout)
        resp, new_sid = _send(sess_id)
    if new_sid or sess_id:
        with _HTTP_SESSIONS_LOCK:
            _HTTP_SESSIONS[skey] = (time.monotonic(), new_sid or sess_id)
    if "error" in resp:
        raise RuntimeError(f"MCP {method} error: {resp['error']}")
    return resp.get("result") if isinstance(resp.get("result"), dict) else {"value": resp.get("result")}


class _StdioSession:
    """Persistent stdio MCP server subprocess with a dedicated line-reader queue."""

    def __init__(self, srv: dict[str, Any]):
        self.srv = srv
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self._out_thread: threading.Thread | None = None
        self._err_thread: threading.Thread | None = None
        self.lines: queue.Queue[str | None] = queue.Queue()
        self.err_tail: list[str] = []
        self.next_id = 2
        self.last_used = time.monotonic()

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def close(self) -> None:
        proc, self.proc = self.proc, None
        out_t, self._out_thread = self._out_thread, None
        err_t, self._err_thread = self._err_thread, None
        if proc is not None:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except (OSError, ValueError, RuntimeError):
                    pass
            if proc.poll() is None:
                winplat.kill_tree(proc.pid)
            try:
                proc.wait(timeout=1.0)
            except (OSError, subprocess.SubprocessError):
                pass
            for t in (out_t, err_t):
                if t is not None and t.is_alive():
                    t.join(timeout=0.5)
            for stream, t in ((proc.stdout, out_t), (proc.stderr, err_t)):
                if stream is not None and (t is None or not t.is_alive()):
                    try:
                        stream.close()
                    except (OSError, ValueError, RuntimeError):
                        pass

    def _start(self, timeout: float) -> None:
        self.close()
        cmd = str(self.srv.get("command") or "").strip()
        if not cmd:
            raise RuntimeError("MCP stdio server entry is missing 'command'")
        env = {**os.environ, **_normalize_kv(self.srv.get("env"))}
        flags = (winplat.CREATE_NO_WINDOW | winplat.CREATE_NEW_PROCESS_GROUP) if winplat.IS_WINDOWS else 0
        proc = subprocess.Popen(
            [cmd, *(str(a) for a in (self.srv.get("args") or ()))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, creationflags=flags,
        )
        lines: queue.Queue[str | None] = queue.Queue()
        err_tail: list[str] = []

        def _pump_out():
            assert proc.stdout is not None
            try:
                for raw in proc.stdout:
                    lines.put(raw.decode("utf-8", errors="replace"))
            except (OSError, ValueError, RuntimeError):
                pass
            finally:
                lines.put(None)

        def _pump_err():
            assert proc.stderr is not None
            try:
                for raw in proc.stderr:
                    txt = raw.decode("utf-8", errors="replace").strip()
                    if txt:
                        err_tail.append(txt)
                        if len(err_tail) > 20:
                            del err_tail[:-20]
            except (OSError, ValueError, RuntimeError):
                pass

        out_t = threading.Thread(target=_pump_out, daemon=True)
        err_t = threading.Thread(target=_pump_err, daemon=True)
        out_t.start()
        err_t.start()
        self.proc, self._out_thread, self._err_thread = proc, out_t, err_t
        self.lines, self.err_tail, self.next_id = lines, err_tail, 2

        init_payload = (json.dumps(_MCP_INIT_MSG) + "\n").encode("utf-8")
        assert proc.stdin is not None
        proc.stdin.write(init_payload)
        proc.stdin.flush()
        self._wait_for_id(1, "initialize", timeout)
        proc.stdin.write((json.dumps(_MCP_INITIALIZED_MSG) + "\n").encode("utf-8"))
        proc.stdin.flush()

    def _wait_for_id(self, req_id: int, method: str, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.5, float(timeout))
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                self.close()
                raise RuntimeError(f"MCP stdio {method} timed out after {timeout}s")
            try:
                line = self.lines.get(timeout=rem)
            except queue.Empty as e:
                self.close()
                raise RuntimeError(f"MCP stdio {method} timed out after {timeout}s") from e
            if line is None:
                err_txt = " | ".join(self.err_tail)[-400:]
                self.close()
                name = self.srv.get("name") or self.srv.get("command") or "stdio"
                raise EOFError(f"MCP stdio server '{name}' returned no response for {method}. {err_txt}")
            stripped = line.strip()
            if not stripped.startswith("{"):
                continue
            try:
                msg = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"MCP {method} error: {msg['error']}")
                res = msg.get("result")
                return res if isinstance(res, dict) else {"value": res}

    def request(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        with self.lock:
            for attempt in range(2):
                reused = self.is_alive()
                try:
                    if not reused:
                        self._start(min(timeout, 30.0))
                    req_id = self.next_id
                    self.next_id += 1
                    msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
                    assert self.proc is not None and self.proc.stdin is not None
                    self.proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
                    self.proc.stdin.flush()
                    res = self._wait_for_id(req_id, method, timeout)
                    self.last_used = time.monotonic()
                    return res
                except (BrokenPipeError, OSError, EOFError) as exc:
                    self.close()
                    if reused and attempt == 0:
                        continue
                    raise RuntimeError(str(exc)) from exc
            raise RuntimeError(f"MCP stdio {method} failed after retry")


def _cleanup_stdio_pool(*, force: bool = False) -> None:
    now = time.monotonic()
    stale: list[tuple[_StdioSession, bool]] = []
    with _STDIO_POOL_LOCK:
        for key in list(_STDIO_POOL):
            sess = _STDIO_POOL[key]
            if force or not sess.is_alive() or (now - sess.last_used) > _STDIO_POOL_TTL_S:
                locked = sess.lock.acquire(blocking=False)
                if not locked and not force:
                    continue
                if force or not sess.is_alive() or (now - sess.last_used) > _STDIO_POOL_TTL_S:
                    stale.append((_STDIO_POOL.pop(key), locked))
                elif locked:
                    sess.lock.release()
    for sess, locked in stale:
        try:
            sess.close()
        finally:
            if locked:
                sess.lock.release()


atexit.register(_cleanup_stdio_pool, force=True)


def _stdio_mcp_request(srv: dict[str, Any], method: str, params: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
    cmd = str(srv.get("command") or "").strip()
    if not cmd:
        raise RuntimeError("MCP stdio server entry is missing 'command'")
    _cleanup_stdio_pool()
    key = _server_cache_key(srv)
    with _STDIO_POOL_LOCK:
        sess = _STDIO_POOL.get(key)
        if sess is None:
            sess = _StdioSession(srv)
            _STDIO_POOL[key] = sess
    return sess.request(method, params, timeout)


def _mcp_request(srv: dict[str, Any], method: str, params: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
    stype = str(srv.get("type") or "").strip().lower()
    if stype == "sse":
        raise RuntimeError("MCP SSE transport is not supported by AGY-Gemini (mcpCapabilities.sse is false); use http or stdio.")
    if stype == "http" or (not stype and srv.get("url")):
        return _http_mcp_request(srv, method, params, timeout=timeout)
    return _stdio_mcp_request(srv, method, params, timeout=timeout)


def _server_cache_key(srv: dict[str, Any]) -> str:
    hdrs = _normalize_kv(srv.get("headers"))
    raw_env = srv.get("env")
    return json.dumps({
        "name": srv.get("name"), "type": srv.get("type"), "url": srv.get("url"),
        "command": srv.get("command"), "args": srv.get("args"),
        "hdr_fp": hashlib.sha256(json.dumps(sorted(hdrs.items())).encode()).hexdigest()[:16] if hdrs else "",
        "env_fp": hashlib.sha256(json.dumps(raw_env, sort_keys=True, default=str).encode()).hexdigest()[:16] if raw_env else "",
    }, sort_keys=True)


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
    server_name: str, *, mode: str, direct_names: set[str],
    client_kinds: set[str] | None = None, native: bool | None = None,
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


def _server_transport(srv: dict[str, Any]) -> str:
    stype = str(srv.get("type") or "").strip().lower()
    if stype:
        return stype
    return "http" if srv.get("url") else "stdio"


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
                item = {"server": sname, "name": str(t["name"]),
                        "description": str(t.get("description") or "").strip(),
                        "inputSchema": t.get("inputSchema") or {}}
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
            info = by_srv.setdefault(sname, {
                "name": sname,
                "transport": "cached",
                "native": item.get("native") if isinstance(item.get("native"), bool) else True,
                "status": "ok",
                "tool_count": 0,
            })
            info["tool_count"] += 1
        return list(by_srv.values()), cached
    if not collected:
        return [], []
    servers_info: list[dict[str, Any]] = []
    live: list[dict[str, Any]] = []
    for srv, kinds in collected:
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
            servers_info.append(info)
            continue
        tagged = [{**t, "native": is_native} for t in srv_tools]
        info["tool_count"] = len(tagged)
        servers_info.append(info)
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
        exact = [t for t in tools if str(t.get("server") or "").strip().lower() == srv_q
                 or _norm_id(str(t.get("server") or "")) == srv_norm]
        candidates = exact if exact else [
            t for t in tools
            if srv_q in str(t.get("server") or "").lower() or (srv_norm and srv_norm in _norm_id(str(t.get("server") or "")))
        ]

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


def call_tool(bridge: dict[str, Any], tool_name: str, arguments: dict[str, Any] | None = None,
              *, server: str = "", timeout: float = 90.0) -> dict[str, Any]:
    servers = [s for s in (bridge.get("mcp_servers") or ()) if isinstance(s, dict)]
    if not servers:
        raise RuntimeError("No client MCP servers are attached to this session.")
    target_srv: dict[str, Any] | None = None
    if (want := (server or "").strip().lower()):
        target_srv = next((s for s in servers if str(s.get("name") or "").lower() == want), None)
        if target_srv is None:
            raise RuntimeError(f"Client MCP server {server!r} not found (available: {', '.join(str(s.get('name') or '?') for s in servers)})")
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
    return _mcp_request(target_srv, "tools/call",
                        {"name": tool_name, "arguments": arguments if isinstance(arguments, dict) else {}}, timeout=timeout)


class SessionCancelledError(RuntimeError):
    """Raised when an ACP client RPC is aborted because its session was cancelled or closed."""


def call_acp_client(bridge: dict[str, Any], method: str, params: dict[str, Any], *, timeout: float = 60.0) -> Any:
    rpc_url = str(bridge.get("rpc_url") or "").strip()
    if not rpc_url:
        raise RuntimeError("Active ACP session does not expose a local RPC callback URL.")
    hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {str(bridge.get('rpc_token') or '').strip()}"}
    body, _, _ = _http_post_raw(rpc_url.rstrip("/") + "/rpc", hdrs,
                                {"method": method, "params": params, "timeout": timeout}, timeout + 5.0, "ACP RPC bridge")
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
    """Prompt the connected ACP client with a yes/no confirmation modal.

    Uses ``elicitation/create`` (form mode) when advertised, falling back to
    core ACP ``session/request_permission``. Returns ``True`` if confirmed,
    ``False`` if declined/dismissed, or ``None`` if no interactive ACP client
    handled the prompt (caller should fall back to non-interactive behavior).
    Propagates ``SessionCancelledError`` if the session was cancelled.
    """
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
