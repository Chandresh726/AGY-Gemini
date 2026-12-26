"""Tests for browser.usage parsing, cache fallback, HTTP /usage route, and CLI usage."""

from __future__ import annotations

import asyncio
import datetime
import io
import json
import shutil
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import tests  # noqa: F401
from agy_gemini.browser import usage
from agy_gemini.cli import commands as cli_commands
from agy_gemini.core import config

SAMPLE_GEMINI_USAGE_TEXT = """\
Usage limits
PRO

Your plan's limits determine how much you can use Gemini over time. Advanced models and features can take up more usage. Learn more

Updated just now

Current usage
info
32% used
Resets at 9:38 pm
Weekly limit
Resets on 26 Dec at 2:38 pm
15% used
Get 5x more usage with AI Ultra
₹6,500/month
Upgrade
Usage settings
Extra usage
Off
arrow_forward_ios
"""


class TestUsageParsingAndFormatting(unittest.TestCase):
    def setUp(self) -> None:
        self.ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        self.now = datetime.datetime(2026, 12, 20, 18, 10, 0, tzinfo=self.ist)

    def test_parse_reset_time_variants(self) -> None:
        # Same day later in evening: 9:38 pm IST -> 16:08Z
        self.assertEqual(usage.parse_reset_time("Resets at 9:38 pm", now=self.now), "2026-12-20T16:08:00Z")
        # Earlier time rolls to next day: 2:00 pm IST -> next day 08:30Z
        self.assertEqual(usage.parse_reset_time("Resets at 2:00 pm", now=self.now), "2026-12-21T08:30:00Z")
        # Day-first explicit date: 26 Dec at 2:38 pm IST -> 09:08Z
        self.assertEqual(usage.parse_reset_time("Resets on 26 Dec at 2:38 pm", now=self.now), "2026-12-26T09:08:00Z")
        # Month-first explicit date
        self.assertEqual(usage.parse_reset_time("Resets on Dec 26, 2:38 pm", now=self.now), "2026-12-26T09:08:00Z")
        # Year rollover from Dec to Jan
        self.assertEqual(usage.parse_reset_time("Resets on 3 Jan at 10:00 am", now=self.now), "2027-01-03T04:30:00Z")
        # Relative duration
        self.assertEqual(usage.parse_reset_time("Resets in 2 hr 15 min", now=self.now), "2026-12-20T14:55:00Z")

    def test_parse_real_gemini_usage_page(self) -> None:
        snap = usage.parse_usage_text(
            SAMPLE_GEMINI_USAGE_TEXT,
            account="user@example.com",
            now=self.now,
            source="live",
        )
        self.assertEqual(snap.plan, "PRO")
        self.assertEqual(snap.account, "user@example.com")
        self.assertEqual(snap.extra_usage, "Off")
        self.assertEqual(len(snap.windows), 2)

        w_sess, w_week = snap.windows
        self.assertEqual(w_sess.id, "session")
        self.assertEqual(w_sess.kind, "session")
        self.assertEqual(w_sess.used_percent, 32.0)
        self.assertEqual(w_sess.resets_at, "2026-12-20T16:08:00Z")

        self.assertEqual(w_week.id, "weekly")
        self.assertEqual(w_week.kind, "weekly")
        self.assertEqual(w_week.used_percent, 15.0)
        self.assertEqual(w_week.resets_at, "2026-12-26T09:08:00Z")

    def test_parse_remaining_and_future_generic_window(self) -> None:
        text = "Daily limit\n70% remaining\nResets in 4 hours\n"
        snap = usage.parse_usage_text(text, now=self.now)
        self.assertEqual(len(snap.windows), 1)
        self.assertEqual(snap.windows[0].kind, "other")
        self.assertEqual(snap.windows[0].used_percent, 30.0)
        self.assertEqual(snap.windows[0].resets_at, "2026-12-20T16:40:00Z")

    def test_t3_quota_payload_schema(self) -> None:
        snap = usage.parse_usage_text(SAMPLE_GEMINI_USAGE_TEXT, account="user@example.com", now=self.now)
        payload = usage.to_t3_quota_payload(snap, provider_instance_id="agy-gemini")
        self.assertEqual(payload["version"], 1)
        self.assertEqual(len(payload["accounts"]), 1)
        acct = payload["accounts"][0]
        self.assertEqual(acct["id"], "user@example.com")
        self.assertEqual(acct["label"], "Gemini Web (PRO)")
        self.assertEqual(acct["providerInstanceId"], "agy-gemini")
        self.assertEqual(len(acct["windows"]), 2)
        self.assertEqual(acct["windows"][0]["kind"], "session")
        self.assertEqual(acct["windows"][0]["usedPercent"], 32.0)
        self.assertEqual(acct["windows"][0]["resetsAt"], "2026-12-20T16:08:00Z")

        payload_unbound = usage.to_t3_quota_payload(snap, provider_instance_id="")
        self.assertNotIn("providerInstanceId", payload_unbound["accounts"][0])

    def test_markdown_and_text_formatters(self) -> None:
        snap = usage.parse_usage_text(SAMPLE_GEMINI_USAGE_TEXT, account="user@example.com", now=self.now)
        md = usage.format_markdown(snap)
        self.assertIn("### Gemini Usage Limits", md)
        self.assertIn("32%", md)
        self.assertIn("68%", md)
        self.assertIn("15%", md)
        self.assertIn("/usage refresh", md)

        txt = usage.format_text(snap)
        self.assertIn("Gemini Usage Limits (PRO)", txt)
        self.assertIn("Current usage", txt)
        self.assertIn("Weekly limit", txt)


class TestUsageHTTPAndCLI(unittest.TestCase):
    def test_http_usage_route_localhost_and_remote_guard(self) -> None:
        from agy_gemini.mcp import server

        snap = usage.parse_usage_text(SAMPLE_GEMINI_USAGE_TEXT, account="user@example.com")

        # Non-localhost must be rejected with 403
        remote_req = SimpleNamespace(client=SimpleNamespace(host="100.64.0.5"), query_params={})
        resp_403 = asyncio.run(server.usage_endpoint(remote_req))
        self.assertEqual(resp_403.status_code, 403)

        # Localhost returns T3 Code schema
        local_req = SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            query_params={"providerInstanceId": "agy-gemini"},
        )
        with mock.patch.object(usage, "fetch_usage", return_value=snap) as fetch_mock:
            resp_200 = asyncio.run(server.usage_endpoint(local_req))
        self.assertEqual(resp_200.status_code, 200)
        fetch_mock.assert_called_once_with(force_refresh=False, ensure_running=False, allow_stale=True)
        body = json.loads(resp_200.body.decode("utf-8"))
        self.assertEqual(body["version"], 1)
        self.assertEqual(body["accounts"][0]["providerInstanceId"], "agy-gemini")

        # Explicit ?refresh=true disables stale fallback and forces a live fetch
        refresh_req = SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            query_params={"providerInstanceId": "agy-gemini", "refresh": "true"},
        )
        with mock.patch.object(usage, "fetch_usage", return_value=snap) as refresh_mock:
            resp_refresh = asyncio.run(server.usage_endpoint(refresh_req))
        self.assertEqual(resp_refresh.status_code, 200)
        refresh_mock.assert_called_once_with(force_refresh=True, ensure_running=False, allow_stale=False)

        # UsageError returns 503
        with mock.patch.object(usage, "fetch_usage", side_effect=usage.UsageError("browser stopped")):
            resp_503 = asyncio.run(server.usage_endpoint(local_req))
        self.assertEqual(resp_503.status_code, 503)

    def test_stale_cache_fallback_and_refresh_if_stale(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-usage-stale-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cache_file = tmp / "usage.json"
        snap = usage.parse_usage_text(SAMPLE_GEMINI_USAGE_TEXT, account="user@example.com")

        with (
            mock.patch.object(config, "CACHE_DIR", tmp),
            mock.patch.object(config, "USAGE_CACHE", cache_file),
            mock.patch.object(usage, "usage_cache_ttl", return_value=90.0),
            mock.patch.object(usage.chrome, "cdp_up", return_value=False),
        ):
            usage._write_cache(snap)
            # Age cache beyond TTL by shifting fetched_ts
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            data["fetched_ts"] = 1.0
            cache_file.write_text(json.dumps(data), encoding="utf-8")

            stale = usage.fetch_usage(force_refresh=False, ensure_running=False, allow_stale=True)
            self.assertEqual(stale.source, "stale")
            self.assertEqual(len(stale.windows), 2)

            with self.assertRaises(usage.UsageError):
                usage.fetch_usage(force_refresh=False, ensure_running=False, allow_stale=False)

            with self.assertRaises(usage.UsageError):
                usage.fetch_usage(force_refresh=True, ensure_running=False, allow_stale=True)

            # refresh_usage_if_stale must no-op when Chrome is not running
            self.assertFalse(usage.refresh_usage_if_stale())

    def test_cli_usage_url_and_t3_json(self) -> None:
        buf = io.StringIO()
        with mock.patch.object(config, "server_settings", return_value={"PORT": 8791}), \
             redirect_stdout(buf):
            rc = cli_commands.cmd_usage(["--url", "--provider-id", "my-agy"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "http://127.0.0.1:8791/usage?providerInstanceId=my-agy")

        snap = usage.parse_usage_text(SAMPLE_GEMINI_USAGE_TEXT, account="user@example.com")
        buf2 = io.StringIO()
        with mock.patch.object(usage, "fetch_usage", return_value=snap), redirect_stdout(buf2):
            rc2 = cli_commands.cmd_usage(["--t3", "--provider-id", "my-agy"])
        self.assertEqual(rc2, 0)
        parsed = json.loads(buf2.getvalue())
        self.assertEqual(parsed["version"], 1)
        self.assertEqual(parsed["accounts"][0]["providerInstanceId"], "my-agy")

    def test_default_ttl_is_30_and_verification_returns_stale_or_raises(self) -> None:
        self.assertEqual(usage.DEFAULT_USAGE_CACHE_TTL, 30.0)
        self.assertEqual(usage.DEFAULT_USAGE_BACKGROUND_MIN_AGE, 300.0)
        tmp = Path(tempfile.mkdtemp(prefix="agyg-usage-verif-"))
        try:
            cache_file = tmp / "usage.json"
            snap = usage.parse_usage_text(SAMPLE_GEMINI_USAGE_TEXT, account="user@example.com")
            with mock.patch.object(config, "USAGE_CACHE", cache_file), \
                 mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch("agy_gemini.browser.chrome.cdp_up", return_value=True), \
                 mock.patch("agy_gemini.browser.chrome.verification_active", return_value=True):
                usage._write_cache(snap)
                data = json.loads(cache_file.read_text(encoding="utf-8"))
                data["fetched_ts"] = 1.0
                cache_file.write_text(json.dumps(data), encoding="utf-8")

                stale = usage.fetch_usage(force_refresh=False, ensure_running=False, allow_stale=True)
                self.assertEqual(stale.source, "stale")
                with self.assertRaises(usage.UsageError):
                    usage.fetch_usage(force_refresh=True, ensure_running=False, allow_stale=True)

            # refresh_usage_if_stale uses 300s background floor even when HTTP debounce TTL is 30s.
            with mock.patch.object(config, "USAGE_CACHE", cache_file), \
                 mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch.object(usage, "usage_cache_ttl", return_value=30.0), \
                 mock.patch("agy_gemini.browser.chrome.cdp_up", return_value=True), \
                 mock.patch("agy_gemini.browser.chrome.verification_active", return_value=False), \
                 mock.patch("agy_gemini.browser.chrome.new_tab_cooldown_remaining", return_value=0.0), \
                 mock.patch.object(usage, "fetch_usage", return_value=snap) as mock_fetch:
                data = json.loads(cache_file.read_text(encoding="utf-8"))
                data["fetched_ts"] = time.time() - 60.0  # older than 30s TTL, fresher than 300s background floor
                cache_file.write_text(json.dumps(data), encoding="utf-8")
                self.assertFalse(usage.refresh_usage_if_stale())
                mock_fetch.assert_not_called()

                # Once older than the 300s background floor, refresh_usage_if_stale fetches live.
                data["fetched_ts"] = time.time() - 360.0
                cache_file.write_text(json.dumps(data), encoding="utf-8")
                self.assertTrue(usage.refresh_usage_if_stale())
                mock_fetch.assert_called_once_with(force_refresh=True, timeout=12.0, ensure_running=False)

            # refresh_usage_if_stale skips without fetching when new-tab cooldown hasn't elapsed.
            with mock.patch.object(config, "USAGE_CACHE", cache_file), \
                 mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch("agy_gemini.browser.chrome.cdp_up", return_value=True), \
                 mock.patch("agy_gemini.browser.chrome.verification_active", return_value=False), \
                 mock.patch("agy_gemini.browser.chrome.new_tab_cooldown_remaining", return_value=3.0), \
                 mock.patch.object(usage, "fetch_usage") as mock_fetch:
                data = json.loads(cache_file.read_text(encoding="utf-8"))
                data["fetched_ts"] = 1.0
                cache_file.write_text(json.dumps(data), encoding="utf-8")
                self.assertFalse(usage.refresh_usage_if_stale())
                mock_fetch.assert_not_called()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
