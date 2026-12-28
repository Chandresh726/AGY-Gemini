"""Tests for Phase 2 multi-account usage aggregation and account-routed chat deletion queue."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import tests  # noqa: F401
from agy_gemini.browser import usage
from agy_gemini.core import accounts, config
from agy_gemini.mcp import routes
from agy_gemini.runtime import chats, commands
from tests.helpers import SAMPLE_USAGE_TEXT


class MultiAccountUsageAndChatsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.cache = self.home / "cache"
        self.state = self.home / "state"
        self.sess_dir = self.cache / "sessions"
        self.active_dir = self.cache / "active"
        for d in (self.home, self.cache, self.state, self.sess_dir, self.active_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._env_vals = {"AGY_GEMINI_ACCOUNT": "primary@example.com"}
        self._patches = [
            mock.patch.object(config, "HOME", self.home),
            mock.patch.object(config, "CACHE_DIR", self.cache),
            mock.patch.object(config, "STATE_DIR", self.state),
            mock.patch.object(config, "SESS_DIR", self.sess_dir),
            mock.patch.object(config, "ACTIVE_DIR", self.active_dir),
            mock.patch.object(config, "ACTIVE_TABS_DIR", self.state / "active-tabs"),
            mock.patch.object(config, "BROWSER_PROFILE", self.home / "browser-profile"),
            mock.patch.object(config, "BROWSER_PID", self.cache / "browser.pid"),
            mock.patch.object(config, "USAGE_CACHE", self.cache / "usage.json"),
            mock.patch.object(config, "DELETE_QUEUE_FILE", self.cache / "delete-queue.json"),
            mock.patch.object(config, "DELETE_FAILED_FILE", self.cache / "delete-failed.json"),
            mock.patch.object(config, "ACCOUNTS_REGISTRY", self.home / "accounts.json"),
            mock.patch.object(config, "setting", side_effect=lambda k, d="": self._env_vals.get(k, d)),
            mock.patch.object(config, "cdp_port", return_value=9333),
            mock.patch.object(config, "auto_delete_delay", return_value=0.0),
        ]
        for p in self._patches:
            p.start()
        self.work = accounts.add_account("work", email="work@example.com", cdp_port=9334)
        self.primary = accounts.find_account("primary")

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_multi_account_usage_cache_t3_payload_and_http_route(self) -> None:
        snap_p = usage.parse_usage_text(SAMPLE_USAGE_TEXT, account="primary@example.com", source="live")
        snap_w = usage.parse_usage_text(
            "Usage limits\nULTRA\nCurrent usage\n10% used\nResets in 2 hours\n",
            account="work@example.com",
            source="live",
        )
        usage._write_cache(snap_p, acct=self.primary)
        usage._write_cache(snap_w, acct=self.work)

        results = usage.fetch_all_usage(force_refresh=False, allow_stale=True)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0][0].id, "primary")
        self.assertEqual(results[0][1].plan, "PRO")
        self.assertEqual(results[1][0].id, "work")
        self.assertEqual(results[1][1].plan, "ULTRA")

        payload = usage.to_t3_quota_payload_multi(results, provider_instance_id="agy-gemini")
        self.assertEqual(payload["version"], 1)
        self.assertEqual(len(payload["accounts"]), 2)
        self.assertEqual(payload["accounts"][0]["id"], "primary@example.com")
        self.assertIn("primary", payload["accounts"][0]["label"])
        self.assertEqual(payload["accounts"][1]["id"], "work@example.com")
        self.assertIn("work", payload["accounts"][1]["label"])
        self.assertEqual(payload["accounts"][1]["windows"][0]["usedPercent"], 10.0)

        # HTTP /usage multi-account T3 format
        req = SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            headers={"host": "127.0.0.1:8765"},
            query_params={"providerInstanceId": "agy-gemini"},
        )
        resp = asyncio.run(routes.usage_endpoint(req))
        self.assertEqual(resp.status_code, 200)
        body = json.loads(resp.body.decode("utf-8"))
        self.assertEqual(len(body["accounts"]), 2)

        # HTTP /usage?account=work
        req_one = SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            headers={"host": "127.0.0.1:8765"},
            query_params={"account": "work", "format": "raw"},
        )
        resp_one = asyncio.run(routes.usage_endpoint(req_one))
        self.assertEqual(resp_one.status_code, 200)
        body_one = json.loads(resp_one.body.decode("utf-8"))
        self.assertEqual(body_one["plan"], "ULTRA")
        self.assertEqual(body_one["account_id"], "work")

        # HTTP /usage?account=missing -> 404
        req_404 = SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            headers={"host": "127.0.0.1:8765"},
            query_params={"account": "missing"},
        )
        resp_404 = asyncio.run(routes.usage_endpoint(req_404))
        self.assertEqual(resp_404.status_code, 404)

    def test_slash_usage_multi_account_and_partial_failure(self) -> None:
        snap_p = usage.parse_usage_text(SAMPLE_USAGE_TEXT, account="primary@example.com", source="live")
        usage._write_cache(snap_p, acct=self.primary)
        # work has no cache and browser is down (smart_launch fails cleanly)
        with (
            mock.patch.object(usage.chrome, "cdp_up", return_value=False),
            mock.patch.object(usage.chrome, "ensure_browser", side_effect=RuntimeError("browser down")),
        ):
            md = asyncio.run(commands._handle_usage(SimpleNamespace(), ""))
        self.assertIn("Gemini Usage Limits (All Accounts)", md)
        self.assertIn("`primary`", md)
        self.assertIn("`work`", md)
        self.assertIn("Unavailable:", md)

        # Unknown account
        md_err = asyncio.run(commands._handle_usage(SimpleNamespace(), "nonexistent"))
        self.assertIn("Unknown account", md_err)

    def test_common_delete_queue_routes_per_account_and_isolates_blocks(self) -> None:
        u1 = "https://gemini.google.com/app/1111111111111111"
        u2 = "https://gemini.google.com/app/2222222222222222"
        u3 = "https://gemini.google.com/app/3333333333333333"
        chats.enqueue_chat(u1, account="primary@example.com", account_id="primary", reason="ttl")
        chats.enqueue_chat(u2, account="work@example.com", account_id="work", reason="ttl")
        chats.enqueue_chat(u3, account="gone@example.com", account_id="removed_acct", reason="ttl")

        calls: list[tuple[str, str]] = []

        def fake_delete(url: str, *, account: str = "", acct=None):
            aid = acct.id if acct is not None else "none"
            calls.append((url, aid))
            if aid == "primary":
                return False, "verification_required"
            return True, "deleted"

        with mock.patch.object(chats, "can_auto_drain", return_value=True), \
             mock.patch.object(chats, "delete_chat_in_browser", side_effect=fake_delete):
            summary = chats.drain_delete_queue(max_items=5, force=False)

        # primary yielded (blocked), work succeeded, removed_acct failed with account_not_found
        self.assertEqual(summary["deleted"], 1)
        self.assertEqual(summary["yielded"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertIn((u1, "primary"), calls)
        self.assertIn((u2, "work"), calls)
        # removed_acct never touched delete_chat_in_browser
        self.assertFalse(any(url == u3 for url, _ in calls))
        q = chats.read_queue()
        self.assertIn("1111111111111111", q)
        self.assertNotIn("2222222222222222", q)
        self.assertEqual(q["3333333333333333"]["last_error"], "account_not_found")

    def test_can_auto_drain_scoped_by_account_and_filter_and_requeue(self) -> None:
        # Active tab on primary should block primary, NOT work
        config.register_active_tab("run-p", "TID-P", account_id="primary")
        try:
            with mock.patch.object(chats.chrome, "verification_active", return_value=False), \
                 mock.patch.object(chats.chrome, "cdp_up", return_value=False):
                self.assertFalse(chats.can_auto_drain(acct=self.primary))
                self.assertTrue(chats.can_auto_drain(acct=self.work))
        finally:
            config.unregister_active_tab("run-p")

        # Filter by account_id + missing_explicit skips sleep & budget
        u_p = "https://gemini.google.com/app/aaaaaaaaaaaaaaaa"
        u_w = "https://gemini.google.com/app/bbbbbbbbbbbbbbbb"
        u_gone = "https://gemini.google.com/app/cccccccccccccccc"
        chats.enqueue_chat(u_gone, account="gone@example.com", account_id="gone", reason="ttl")
        chats.enqueue_chat(u_p, account="primary@example.com", account_id="primary", reason="ttl")
        chats.enqueue_chat(u_w, account="work@example.com", account_id="work", reason="ttl")

        seen: list[str] = []
        with mock.patch.object(chats, "can_auto_drain", return_value=True), \
             mock.patch.object(chats, "_sleep_interruptible") as m_sleep, \
             mock.patch.object(chats, "delete_chat_in_browser", side_effect=lambda url, **kw: (seen.append(url) or True, "deleted")):
            # Filter only 'work'
            s = chats.drain_delete_queue(max_items=5, force=True, delay=10.0, account_id="work")
            self.assertEqual(s["deleted"], 1)
            self.assertEqual(seen, [u_w])
            m_sleep.assert_not_called()

            # Drain remaining with max_items=1 and delay=10.0: gone does NOT sleep or burn max_items
            seen.clear()
            s2 = chats.drain_delete_queue(max_items=1, force=True, delay=10.0)
            self.assertEqual(s2["deleted"], 1)
            self.assertEqual(s2["failed"], 1)
            self.assertEqual(seen, [u_p])
            m_sleep.assert_not_called()

        # Requeue failed preserves account_id
        chats.write_failed({
            "dddddddddddddddd": {
                "url": "https://gemini.google.com/app/dddddddddddddddd",
                "account": "work@example.com",
                "account_id": "work",
                "reason": "ttl",
            }
        })
        self.assertEqual(chats.requeue_failed(), 1)
        self.assertEqual(chats.read_queue()["dddddddddddddddd"]["account_id"], "work")

    def test_t3_payload_uses_snap_account_id_and_format_text_multi(self) -> None:
        snap = usage.parse_usage_text(SAMPLE_USAGE_TEXT, account="", source="live")
        snap = usage.dataclasses.replace(snap, account_id="work")
        payload = usage.to_t3_quota_payload(snap, provider_instance_id="agy-gemini")
        self.assertEqual(payload["accounts"][0]["id"], "work")

        txt = usage.format_text_multi([(self.primary, None, "idle"), (self.work, snap, None)])
        self.assertIn("[primary]", txt)
        self.assertIn("Unavailable: idle", txt)
        self.assertIn("[work]", txt)


if __name__ == "__main__":
    unittest.main()
