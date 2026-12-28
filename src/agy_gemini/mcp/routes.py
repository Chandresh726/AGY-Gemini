"""HTTP routes (/login, /health, /usage, /browser/ensure), loopback guard, and ASGI middleware."""

from __future__ import annotations

import asyncio
import hmac
import os
import secrets
import sys
import time
import urllib.parse
from typing import Any

from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from agy_gemini.core import config
from agy_gemini.mcp import activity as act
from agy_gemini.mcp import oauth

_BROWSER_ENSURE_HEADER = "x-agy-browser-token"
_PROXY_FORWARD_HEADERS = ("cf-connecting-ip", "x-forwarded-for", "forwarded", "x-real-ip")
_BROWSER_ENSURE_TOKEN = secrets.token_urlsafe(24)


def _srv():
    return sys.modules.get("agy_gemini.mcp.server")


def _cfg(name: str, default: Any = None) -> Any:
    srv = _srv()
    return getattr(srv, name, default) if srv is not None else default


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


async def login(request: Request) -> Response:
    srv = _srv()
    assert srv is not None
    return await oauth.handle_login(
        request,
        srv.get_provider(),
        passphrase=srv.get_passphrase(),
        scope=srv.SCOPE,
        scope_note=srv.SCOPE_NOTE,
    )


async def health(request: Request) -> Response:
    if _is_direct_loopback(request):
        full = bool(_cfg("FULL", False))
        return JSONResponse(
            {
                "ok": True,
                "app": "agy-gemini",
                "workspace": _cfg("ROOT", ""),
                "mode": "full" if full else "sandbox",
                "network": bool(_cfg("ALLOW_NETWORK", False)),
            }
        )
    return JSONResponse({"ok": True, "app": "agy-gemini"})


async def usage_endpoint(request: Request) -> Response:
    if not _is_direct_loopback(request):
        return JSONResponse({"error": "direct loopback only"}, status_code=403)
    from agy_gemini.browser import usage
    from agy_gemini.core import accounts

    params = request.query_params
    refresh = str(params.get("refresh") or "").strip().lower() in ("1", "true", "yes")
    ensure_browser = str(params.get("launch") or "").strip().lower() in ("1", "true", "yes")
    provider_id = params.get("providerInstanceId")
    fmt = str(params.get("format") or "t3").strip().lower()
    raw_acct = str(params.get("account") or "").strip()

    if raw_acct:
        ctx = accounts.find_account(raw_acct)
        if ctx is None:
            return JSONResponse({"error": f"Unknown account: {raw_acct}"}, status_code=404)
        try:
            snap = await asyncio.to_thread(
                usage.fetch_usage,
                force_refresh=refresh,
                ensure_running=ensure_browser,
                allow_stale=not refresh,
                smart_launch=True,
                acct=ctx,
            )
        except usage.UsageError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
        except Exception as exc:
            return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)
        if fmt == "raw":
            return JSONResponse(snap.to_dict())
        return JSONResponse(usage.to_t3_quota_payload(snap, provider_instance_id=provider_id))

    if accounts.is_multi_account():
        try:
            results = await asyncio.to_thread(
                usage.fetch_all_usage,
                force_refresh=refresh,
                ensure_running=ensure_browser,
                allow_stale=not refresh,
                smart_launch=True,
            )
        except Exception as exc:
            return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)
        if not any(snap is not None for _ctx, snap, _err in results):
            errs = "; ".join(f"{ctx.id}: {err}" for ctx, _snap, err in results if err) or "No usage data available."
            return JSONResponse({"error": errs}, status_code=503)
        if fmt == "raw":
            return JSONResponse({
                "accounts": [
                    {
                        "account_id": ctx.id,
                        "email": ctx.email,
                        "usage": snap.to_dict() if snap is not None else None,
                        "error": err,
                    }
                    for ctx, snap, err in results
                ]
            })
        return JSONResponse(usage.to_t3_quota_payload_multi(results, provider_instance_id=provider_id))

    try:
        snap = await asyncio.to_thread(
            usage.fetch_usage,
            force_refresh=refresh,
            ensure_running=ensure_browser,
            allow_stale=not refresh,
            smart_launch=True,
        )
    except usage.UsageError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    except Exception as exc:
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)
    if fmt == "raw":
        return JSONResponse(snap.to_dict())
    return JSONResponse(usage.to_t3_quota_payload(snap, provider_instance_id=provider_id))


async def browser_ensure_endpoint(request: Request) -> Response:
    if not _is_direct_loopback(request):
        return JSONResponse({"error": "direct loopback only"}, status_code=403)
    expected_token = str(_cfg("_BROWSER_ENSURE_TOKEN", _BROWSER_ENSURE_TOKEN))
    token_values = [v.strip() for k, v in _header_items(request) if k == _BROWSER_ENSURE_HEADER]
    provided = token_values[0] if len(token_values) == 1 else ""
    if not provided or not hmac.compare_digest(provided, expected_token):
        return JSONResponse({"error": "invalid browser ensure token"}, status_code=403)
    from agy_gemini.browser import chrome
    from agy_gemini.core import accounts

    raw_vis = (request.query_params.get("visible") or "").strip().lower()
    vis: bool | None = True if raw_vis in ("1", "true", "yes") else (False if raw_vis in ("0", "false", "no") else None)
    raw_acct = (request.query_params.get("account") or "").strip()
    ctx: accounts.AccountContext | None = None
    if raw_acct:
        ctx = accounts.find_account(raw_acct)
        if ctx is None:
            return JSONResponse({"ok": False, "error": f"Unknown account: {raw_acct}"}, status_code=404)
    try:
        if ctx is not None:
            await asyncio.to_thread(chrome.ensure_browser, visible=vis, via_server=False, acct=ctx)
        else:
            await asyncio.to_thread(chrome.ensure_browser, visible=vis, via_server=False)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status_code=500)
    pid_path = ctx.browser_pid if ctx is not None else config.BROWSER_PID
    resp: dict[str, Any] = {"ok": True, "pid": config.read_pid(pid_path)}
    if ctx is not None:
        resp["account"] = ctx.id
    return JSONResponse(resp)


def register_routes(mcp_server) -> None:
    mcp_server.custom_route("/login", methods=["GET", "POST"])(login)
    mcp_server.custom_route("/health", methods=["GET"])(health)
    mcp_server.custom_route("/usage", methods=["GET"])(usage_endpoint)
    mcp_server.custom_route("/browser/ensure", methods=["POST"])(browser_ensure_endpoint)


def _route_setting(key: str) -> str:
    """Resolve a server route setting with precedence: os.environ > server.env > config.env."""
    if (val := os.environ.get(key)) is not None:
        return val
    server_val = config.read_env_file(config.SERVER_ENV).get(key)
    if server_val is not None:
        return server_val
    return config.setting(key)


def build_asgi_app(mcp_server, *, public_url: str, provider: oauth.Provider):
    parsed = urllib.parse.urlsplit(public_url)
    host = parsed.hostname or "localhost"
    allowed_hosts = [
        host,
        "127.0.0.1:*",
        "localhost:*",
        "127.0.0.1",
        "localhost",
        *([parsed.netloc] if parsed.netloc and parsed.netloc != host else []),
        *(h.strip() for h in _route_setting("AGY_GEMINI_ALLOWED_HOSTS").split(",") if h.strip()),
    ]
    allowed_origins = list(
        dict.fromkeys(
            [
                public_url,
                "https://gemini.google.com",
                "http://127.0.0.1:*",
                "http://localhost:*",
                *(o.strip() for o in _route_setting("AGY_GEMINI_ALLOWED_ORIGINS").split(",") if o.strip()),
            ]
        )
    )
    inner = mcp_server.streamable_http_app(
        session_idle_timeout=4 * 3600,
        transport_security=TransportSecuritySettings(
            allowed_hosts=list(dict.fromkeys(allowed_hosts)),
            allowed_origins=allowed_origins,
        ),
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

        token = act._current_mcp_session.set(mcp_sid_full[:12])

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
                        print(
                            f"[auth] {scope['method']} /mcp -> {status}: authorization={'present' if auth else 'none'} "
                            f"known={known} session={mcp_sid_full[:8] or '-'} ua={ua[:40]}",
                            flush=True,
                        )
            await send(msg)

        try:
            return await inner(scope, receive, send_logged)
        finally:
            act._current_mcp_session.reset(token)

    return logged
