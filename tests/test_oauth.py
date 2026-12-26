"""Unit tests for agy_gemini.mcp.oauth Provider and login handler."""

from __future__ import annotations

import tests  # noqa: F401

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from mcp.server.auth.provider import AuthorizationParams, TokenError
from mcp.shared.auth import OAuthClientInformationFull

from agy_gemini.mcp import oauth


def _make_client(cid: str, *, issued_at: int = 1000, name: str | None = None) -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id=cid,
        client_id_issued_at=issued_at,
        client_name=name or f"Client {cid}",
        redirect_uris=["https://client.example.com/callback"],
    )


def _make_params(scopes: list[str] | None = None, state: str = "st-1") -> AuthorizationParams:
    return AuthorizationParams(
        state=state,
        scopes=scopes if scopes is not None else ["read", "write"],
        code_challenge="challenge123",
        redirect_uri="https://client.example.com/callback",
        redirect_uri_provided_explicitly=True,
        resource="https://mcp.example.com",
    )


class _FakeRequest:
    def __init__(self, method: str, *, query_params: dict[str, str] | None = None, form_data: dict[str, str] | None = None):
        self.method = method
        self.query_params = query_params or {}
        self._form_data = form_data or {}

    async def form(self) -> dict[str, str]:
        return self._form_data


class OAuthProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store_path = Path(self._tmp.name) / "oauth.json"
        self.provider = oauth.Provider(self.store_path, public_url="https://mcp.example.com/")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_client_registration_persistence_and_idle_eviction(self) -> None:
        with patch.object(oauth, "MAX_CLIENTS", 3):
            c1 = _make_client("c1", issued_at=10)
            c2 = _make_client("c2", issued_at=20)
            c3 = _make_client("c3", issued_at=30)
            c4 = _make_client("c4", issued_at=40)
            for c in (c1, c2, c3):
                await self.provider.register_client(c)

            # Give c1 a live token so it is protected from idle eviction
            self.provider._issue("c1", ["read"], None)
            await self.provider.register_client(c4)

            # c2 (oldest idle) should be evicted; c1 (live), c3, c4 remain
            self.assertIsNotNone(await self.provider.get_client("c1"))
            self.assertIsNone(await self.provider.get_client("c2"))
            self.assertIsNotNone(await self.provider.get_client("c3"))
            self.assertIsNotNone(await self.provider.get_client("c4"))

        # Inject a malformed entry into persisted JSON and verify reload skips it cleanly
        raw = json.loads(self.store_path.read_text(encoding="utf-8"))
        raw["clients"]["broken"] = {"not": "valid"}
        self.store_path.write_text(json.dumps(raw), encoding="utf-8")

        reloaded = oauth.Provider(self.store_path, public_url="https://mcp.example.com")
        self.assertIsNotNone(await reloaded.get_client("c1"))
        self.assertIsNone(await reloaded.get_client("broken"))

    async def test_authorize_pending_expiration_and_max_pending_eviction(self) -> None:
        client = _make_client("c1")
        await self.provider.register_client(client)

        # Seed an already-expired pending request
        self.provider.pending["expired-req"] = ("c1", _make_params(), time.time() - 10)
        self.provider.failures["expired-req"] = 2

        with patch.object(oauth, "MAX_PENDING", 2):
            u1 = await self.provider.authorize(client, _make_params(state="s1"))
            self.assertNotIn("expired-req", self.provider.pending)
            self.assertNotIn("expired-req", self.provider.failures)
            self.assertTrue(u1.startswith("https://mcp.example.com/login?req="))
            req1 = parse_qs(urlsplit(u1).query)["req"][0]

            u2 = await self.provider.authorize(client, _make_params(state="s2"))
            req2 = parse_qs(urlsplit(u2).query)["req"][0]

            # Third authorize evicts the oldest (req1)
            u3 = await self.provider.authorize(client, _make_params(state="s3"))
            req3 = parse_qs(urlsplit(u3).query)["req"][0]

            self.assertNotIn(req1, self.provider.pending)
            self.assertIn(req2, self.provider.pending)
            self.assertIn(req3, self.provider.pending)

    async def test_exchange_authorization_code_happy_and_replay_rejection(self) -> None:
        client = _make_client("c1")
        other = _make_client("c2")
        await self.provider.register_client(client)
        login_url = await self.provider.authorize(client, _make_params(scopes=["read", "write"]))
        req = parse_qs(urlsplit(login_url).query)["req"][0]

        resp = await oauth.handle_login(
            _FakeRequest("POST", form_data={"req": req, "passphrase": "secret"}),
            self.provider,
            passphrase="secret",
            scope="read",
            scope_note="Allow access",
        )
        self.assertEqual(resp.status_code, 302)
        code_str = parse_qs(urlsplit(resp.headers["location"]).query)["code"][0]

        self.assertIsNone(await self.provider.load_authorization_code(other, code_str))
        auth_code = await self.provider.load_authorization_code(client, code_str)
        self.assertIsNotNone(auth_code)

        token = await self.provider.exchange_authorization_code(client, auth_code)
        self.assertTrue(token.access_token)
        self.assertTrue(token.refresh_token)
        self.assertIsNotNone(await self.provider.load_access_token(token.access_token))
        self.assertIsNotNone(await self.provider.load_refresh_token(client, token.refresh_token))

        # Replay must fail with invalid_grant
        with self.assertRaises(TokenError) as ctx:
            await self.provider.exchange_authorization_code(client, auth_code)
        self.assertEqual(ctx.exception.error, "invalid_grant")

    async def test_exchange_refresh_token_rotation_scope_subset_and_replay(self) -> None:
        client = _make_client("c1")
        await self.provider.register_client(client)
        initial = self.provider._issue("c1", ["read", "write"], "https://mcp.example.com")
        rt = await self.provider.load_refresh_token(client, initial.refresh_token)
        self.assertIsNotNone(rt)

        # Exceeding granted scopes raises invalid_scope without consuming the refresh token
        with self.assertRaises(TokenError) as scope_ctx:
            await self.provider.exchange_refresh_token(client, rt, ["read", "admin"])
        self.assertEqual(scope_ctx.exception.error, "invalid_scope")
        self.assertIsNotNone(await self.provider.load_refresh_token(client, initial.refresh_token))

        # Requesting a valid subset rotates the refresh token
        rotated = await self.provider.exchange_refresh_token(client, rt, ["read"])
        self.assertEqual(rotated.scope, "read")
        self.assertNotEqual(rotated.refresh_token, initial.refresh_token)
        self.assertIsNone(await self.provider.load_refresh_token(client, initial.refresh_token))
        self.assertIsNotNone(await self.provider.load_refresh_token(client, rotated.refresh_token))

        # Replaying the consumed refresh token raises invalid_grant
        with self.assertRaises(TokenError) as replay_ctx:
            await self.provider.exchange_refresh_token(client, rt, ["read"])
        self.assertEqual(replay_ctx.exception.error, "invalid_grant")

    async def test_revoke_token_removes_and_persists(self) -> None:
        client = _make_client("c1")
        await self.provider.register_client(client)
        issued = self.provider._issue("c1", ["read"], None)
        at = await self.provider.load_access_token(issued.access_token)
        rt = await self.provider.load_refresh_token(client, issued.refresh_token)
        self.assertIsNotNone(at)
        self.assertIsNotNone(rt)

        await self.provider.revoke_token(at)
        await self.provider.revoke_token(rt)
        self.assertIsNone(await self.provider.load_access_token(issued.access_token))
        self.assertIsNone(await self.provider.load_refresh_token(client, issued.refresh_token))

        reloaded = oauth.Provider(self.store_path, public_url="https://mcp.example.com")
        self.assertIsNone(await reloaded.load_access_token(issued.access_token))
        self.assertIsNone(await reloaded.load_refresh_token(client, issued.refresh_token))

    @patch("agy_gemini.mcp.oauth.asyncio.sleep", new_callable=AsyncMock)
    async def test_handle_login_invalid_req_lockout_and_success(self, mock_sleep) -> None:
        client = _make_client("c1", name="Test <App>")
        await self.provider.register_client(client)

        # GET missing/invalid req -> 400
        resp_get_bad = await oauth.handle_login(
            _FakeRequest("GET", query_params={"req": "missing"}),
            self.provider,
            passphrase="secret",
            scope="read",
            scope_note="Allow access",
        )
        self.assertEqual(resp_get_bad.status_code, 400)

        # POST missing req -> 400
        resp_post_bad = await oauth.handle_login(
            _FakeRequest("POST", form_data={"req": "", "passphrase": "secret"}),
            self.provider,
            passphrase="secret",
            scope="read",
            scope_note="Allow access",
        )
        self.assertEqual(resp_post_bad.status_code, 400)

        # GET valid req -> 200 with security headers and escaped client name
        login_url = await self.provider.authorize(client, _make_params(state="st-ok"))
        req = parse_qs(urlsplit(login_url).query)["req"][0]
        resp_get_ok = await oauth.handle_login(
            _FakeRequest("GET", query_params={"req": req}),
            self.provider,
            passphrase="secret",
            scope="read",
            scope_note="Allow access",
        )
        self.assertEqual(resp_get_ok.status_code, 200)
        self.assertEqual(resp_get_ok.headers["X-Frame-Options"], "DENY")
        self.assertIn("Test &lt;App&gt;", resp_get_ok.body.decode("utf-8"))

        # 4 wrong passphrases -> 401; 5th -> 403 and evicts req
        for attempt in range(1, 5):
            r = await oauth.handle_login(
                _FakeRequest("POST", form_data={"req": req, "passphrase": "wrong"}),
                self.provider,
                passphrase="secret",
                scope="read",
                scope_note="Allow access",
            )
            self.assertEqual(r.status_code, 401, f"attempt {attempt}")
        self.assertEqual(mock_sleep.await_count, 4)

        r5 = await oauth.handle_login(
            _FakeRequest("POST", form_data={"req": req, "passphrase": "wrong"}),
            self.provider,
            passphrase="secret",
            scope="read",
            scope_note="Allow access",
        )
        self.assertEqual(r5.status_code, 403)
        self.assertNotIn(req, self.provider.pending)

        # Global FAIL_LIMIT lockout -> 429
        login_url2 = await self.provider.authorize(client, _make_params(state="st-2"))
        req2 = parse_qs(urlsplit(login_url2).query)["req"][0]
        self.provider.failed_at = [time.time()] * oauth.FAIL_LIMIT
        r_lock = await oauth.handle_login(
            _FakeRequest("POST", form_data={"req": req2, "passphrase": "secret"}),
            self.provider,
            passphrase="secret",
            scope="read",
            scope_note="Allow access",
        )
        self.assertEqual(r_lock.status_code, 429)

        # Clear global failures and verify valid passphrase issues code + 302 redirect
        self.provider.failed_at.clear()
        r_ok = await oauth.handle_login(
            _FakeRequest("POST", form_data={"req": req2, "passphrase": "secret"}),
            self.provider,
            passphrase="secret",
            scope="read",
            scope_note="Allow access",
        )
        self.assertEqual(r_ok.status_code, 302)
        qs = parse_qs(urlsplit(r_ok.headers["location"]).query)
        self.assertEqual(qs["state"], ["st-2"])
        self.assertIn(qs["code"][0], self.provider.codes)
        self.assertNotIn(req2, self.provider.pending)


if __name__ == "__main__":
    unittest.main()
