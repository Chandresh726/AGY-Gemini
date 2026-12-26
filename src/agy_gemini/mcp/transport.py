"""HTTP and persistent stdio MCP client transports."""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import queue
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from agy_gemini.core import config, winplat

_HTTP_SESSIONS: dict[tuple[str, tuple[tuple[str, str], ...]], tuple[float, str]] = {}
_HTTP_SESSIONS_TTL_S = 600.0
_HTTP_SESSIONS_LOCK = threading.Lock()
_STDIO_POOL: dict[str, "_StdioSession"] = {}
_STDIO_POOL_TTL_S = 300.0
_STDIO_POOL_LOCK = threading.Lock()

_MCP_INIT_MSG = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "agy-gemini-proxy", "version": "1.0"},
    },
}
_MCP_INITIALIZED_MSG = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def _normalize_kv(raw: Any) -> dict[str, str]:
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items() if k}
    if isinstance(raw, list):
        return {str(i["name"]): str(i.get("value") or "") for i in raw if isinstance(i, dict) and i.get("name")}
    return {}


def _server_cache_key(srv: dict[str, Any]) -> str:
    hdrs = _normalize_kv(srv.get("headers"))
    raw_env = srv.get("env")
    return json.dumps(
        {
            "name": srv.get("name"),
            "type": srv.get("type"),
            "url": srv.get("url"),
            "command": srv.get("command"),
            "args": srv.get("args"),
            "hdr_fp": hashlib.sha256(json.dumps(sorted(hdrs.items())).encode()).hexdigest()[:16] if hdrs else "",
            "env_fp": hashlib.sha256(json.dumps(raw_env, sort_keys=True, default=str).encode()).hexdigest()[:16] if raw_env else "",
        },
        sort_keys=True,
    )


def _server_transport(srv: dict[str, Any]) -> str:
    stype = str(srv.get("type") or "").strip().lower()
    if stype:
        return stype
    return "http" if srv.get("url") else "stdio"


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
        self._in_use = 0

    def is_alive(self) -> bool:
        proc = self.proc
        return proc is not None and proc.poll() is None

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
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            creationflags=flags,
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
            if not force and sess._in_use > 0:
                continue
            if force or not sess.is_alive() or (now - sess.last_used) > _STDIO_POOL_TTL_S:
                locked = sess.lock.acquire(blocking=False)
                if not locked and not force:
                    continue
                if force or (sess._in_use == 0 and (not sess.is_alive() or (now - sess.last_used) > _STDIO_POOL_TTL_S)):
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
        sess._in_use += 1
        sess.last_used = time.monotonic()
    try:
        return sess.request(method, params, timeout)
    finally:
        with _STDIO_POOL_LOCK:
            sess._in_use = max(0, sess._in_use - 1)


def _mcp_request(srv: dict[str, Any], method: str, params: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
    stype = str(srv.get("type") or "").strip().lower()
    if stype == "sse":
        raise RuntimeError("MCP SSE transport is not supported by AGY-Gemini (mcpCapabilities.sse is false); use http or stdio.")
    if stype == "http" or (not stype and srv.get("url")):
        return _http_mcp_request(srv, method, params, timeout=timeout)
    return _stdio_mcp_request(srv, method, params, timeout=timeout)
