"""Minimal persistent OAuth 2.1 + PKCE authorization server for AGY-Gemini MCP."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import secrets
import threading
import time
import urllib.parse
from pathlib import Path

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from agy_gemini.core import config

_LOG = logging.getLogger(__name__)
FAIL_WINDOW, FAIL_LIMIT = 900, 10
MAX_CLIENTS, MAX_PENDING, MAX_CODES = 100, 100, 100

LOGIN_PAGE = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Authorize AGY-Gemini</title>
<style>body{{font:16px system-ui;background:#111;color:#eee;max-width:28rem;margin:4rem auto;padding:0 1rem}}
input,button{{font:inherit;padding:.6rem;width:100%;box-sizing:border-box;margin:.4rem 0;border-radius:6px;border:1px solid #444;background:#1b1b1b;color:#eee}}
button{{background:#eee;color:#111;cursor:pointer}}.err{{color:#f77}}</style>
<h2>Authorize AGY-Gemini</h2>
<p>{scope}</p>
<p>Client <b>{client}</b> asked for this, and the access is sent to <b>{host}</b>.
Only continue if you just added or reconnected this server in your chat app yourself.</p>
{error}
<form method=post><input type=hidden name=req value="{req}">
<input type=password name=passphrase placeholder="Passphrase" autofocus required>
<button>Authorize</button></form>"""

PAGE_HEADERS = {
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
}

_STORE_MODELS = (
    ("clients", OAuthClientInformationFull),
    ("access", AccessToken),
    ("refresh", RefreshToken),
)


class Provider:
    """Minimal persistent OAuth authorization server. One user: whoever knows the passphrase."""

    def __init__(self, path: Path, *, public_url: str, access_ttl: int = 7 * 24 * 3600, refresh_ttl: int = 30 * 24 * 3600):
        self.path = path
        self.public_url = public_url.rstrip("/")
        self.access_ttl, self.refresh_ttl = access_ttl, refresh_ttl
        self.clients: dict[str, OAuthClientInformationFull] = {}
        self.access: dict[str, AccessToken] = {}
        self.refresh: dict[str, RefreshToken] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.pending: dict[str, tuple[str, AuthorizationParams, float]] = {}
        self.failures: dict[str, int] = {}
        self.failed_at: list[float] = []
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()
        data = config.read_json(path, None)
        if isinstance(data, dict):
            for attr, model in _STORE_MODELS:
                raw_map = data.get(attr)
                if not isinstance(raw_map, dict):
                    continue
                loaded = {}
                for k, v in raw_map.items():
                    try:
                        loaded[k] = model.model_validate(v)
                    except (ValueError, KeyError, TypeError) as exc:
                        _LOG.warning("Skipping malformed OAuth %s entry %r: %s", attr, k, exc)
                setattr(self, attr, loaded)

    def _snapshot_locked(self) -> str:
        now = time.time()
        self.access = {k: v for k, v in self.access.items() if not v.expires_at or v.expires_at > now}
        self.refresh = {k: v for k, v in self.refresh.items() if not v.expires_at or v.expires_at > now}
        payload = {attr: {k: v.model_dump(mode="json") for k, v in getattr(self, attr).items()} for attr, _ in _STORE_MODELS}
        return json.dumps(payload)

    def _save(self) -> None:
        with self._io_lock:
            with self._lock:
                serialized = self._snapshot_locked()
            config.write_private(self.path, serialized)

    async def get_client(self, client_id: str):
        with self._lock:
            return self.clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        with self._lock:
            if len(self.clients) >= MAX_CLIENTS:
                live = {t.client_id for t in (*self.access.values(), *self.refresh.values())}
                idle = sorted((c for c in self.clients if c not in live), key=lambda c: self.clients[c].client_id_issued_at or 0)
                for cid in idle[: len(self.clients) - MAX_CLIENTS + 1]:
                    del self.clients[cid]
            self.clients[client_info.client_id] = client_info
        await asyncio.to_thread(self._save)

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        now = time.time()
        for k in [k for k, v in self.pending.items() if v[2] < now]:
            self.pending.pop(k, None)
            self.failures.pop(k, None)
        while len(self.pending) >= MAX_PENDING:
            k = next(iter(self.pending))
            self.pending.pop(k, None)
            self.failures.pop(k, None)
        req = secrets.token_urlsafe(24)
        self.pending[req] = (client.client_id, params, now + 600)
        return f"{self.public_url}/login?req={req}"

    async def load_authorization_code(self, client, authorization_code: str):
        with self._lock:
            code = self.codes.get(authorization_code)
        return code if code and code.client_id == client.client_id and code.expires_at > time.time() else None

    def _issue_in_memory_locked(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        now = int(time.time())
        at, rt = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.access[at] = AccessToken(token=at, client_id=client_id, scopes=scopes,
                                      expires_at=now + self.access_ttl, resource=resource, subject="owner")
        self.refresh[rt] = RefreshToken(token=rt, client_id=client_id, scopes=scopes,
                                        expires_at=now + self.refresh_ttl, resource=resource, subject="owner")
        return OAuthToken(access_token=at, expires_in=self.access_ttl, scope=" ".join(scopes), refresh_token=rt)

    def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        with self._lock:
            token = self._issue_in_memory_locked(client_id, scopes, resource)
        self._save()
        return token

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        with self._lock:
            if self.codes.pop(authorization_code.code, None) is None:
                raise TokenError("invalid_grant", "authorization code already used")
            token = self._issue_in_memory_locked(client.client_id, authorization_code.scopes, authorization_code.resource)
        await asyncio.to_thread(self._save)
        return token

    async def load_refresh_token(self, client, refresh_token: str):
        with self._lock:
            rt = self.refresh.get(refresh_token)
        return rt if rt and rt.client_id == client.client_id and (not rt.expires_at or rt.expires_at > time.time()) else None

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        if scopes and not set(scopes).issubset(set(refresh_token.scopes)):
            raise TokenError("invalid_scope", "requested scopes exceed refresh token grant")
        with self._lock:
            if self.refresh.pop(refresh_token.token, None) is None:
                raise TokenError("invalid_grant", "refresh token already used")
            token = self._issue_in_memory_locked(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)
        await asyncio.to_thread(self._save)
        return token

    async def load_access_token(self, token: str):
        with self._lock:
            at = self.access.get(token)
        return at if at and (not at.expires_at or at.expires_at > time.time()) else None

    async def revoke_token(self, token) -> None:
        with self._lock:
            self.access.pop(token.token, None)
            self.refresh.pop(token.token, None)
        await asyncio.to_thread(self._save)


def render_login_page(provider: Provider, req: str, scope_note: str, error: str = "", status: int = 200) -> HTMLResponse:
    client_id, params, _ = provider.pending[req]
    client = provider.clients.get(client_id)
    name = (client.client_name if client else None) or client_id
    host = urllib.parse.urlsplit(str(params.redirect_uri)).hostname or str(params.redirect_uri)
    body = LOGIN_PAGE.format(req=html.escape(req), error=error, scope=scope_note,
                             client=html.escape(name[:100]), host=html.escape(host))
    return HTMLResponse(body, status, headers=PAGE_HEADERS)


async def handle_login(request: Request, provider: Provider, *, passphrase: str, scope: str, scope_note: str) -> Response:
    if request.method == "GET":
        req = request.query_params.get("req", "")
        if req not in provider.pending:
            return HTMLResponse("Authorization request expired. Start again from your chat app.", 400)
        return render_login_page(provider, req, scope_note)

    form = await request.form()
    req = str(form.get("req", ""))
    entry = provider.pending.get(req)
    now = time.time()
    if not entry or entry[2] < now:
        provider.pending.pop(req, None)
        return HTMLResponse("Authorization request expired. Start again from your chat app.", 400)
    client_id, params, _ = entry
    provider.failed_at[:] = [t for t in provider.failed_at if t > now - FAIL_WINDOW]
    if len(provider.failed_at) >= FAIL_LIMIT:
        wait = int((provider.failed_at[0] + FAIL_WINDOW - now) / 60) + 1
        return HTMLResponse(f"Too many failed attempts. Login is locked for about {wait} more minutes.", 429)
    if not secrets.compare_digest(str(form.get("passphrase", "")), passphrase):
        provider.failed_at.append(now)
        attempts = provider.failures.get(req, 0) + 1
        provider.failures[req] = attempts
        if attempts >= 5:
            provider.pending.pop(req, None)
            provider.failures.pop(req, None)
            return HTMLResponse("Too many attempts. Start again from your chat app.", 403)
        await asyncio.sleep(1)
        if req not in provider.pending:
            return HTMLResponse("Authorization request expired. Start again from your chat app.", 400)
        return render_login_page(provider, req, scope_note, "<p class=err>Wrong passphrase.</p>", 401)

    provider.pending.pop(req, None)
    provider.failures.pop(req, None)
    provider.codes = {k: v for k, v in provider.codes.items() if v.expires_at > now}
    while len(provider.codes) >= MAX_CODES:
        provider.codes.pop(next(iter(provider.codes)), None)
    code = secrets.token_urlsafe(32)
    provider.codes[code] = AuthorizationCode(
        code=code, scopes=params.scopes or [scope], expires_at=time.time() + 300, client_id=client_id,
        code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
        redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
        resource=params.resource, subject="owner")
    return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state), 302)
