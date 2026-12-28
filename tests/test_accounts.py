"""Tests for Phase 1 multi-account registry, AccountContext isolation, and CDP/route plumbing."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import tests  # noqa: F401
from agy_gemini.browser import chrome, tab_pool
from agy_gemini.core import accounts, config
from agy_gemini.mcp import routes


class AccountsRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.cache = self.home / "cache"
        self.state = self.home / "state"
        self.home.mkdir(parents=True, exist_ok=True)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.state.mkdir(parents=True, exist_ok=True)

        self._patches = [
            mock.patch.object(config, "HOME", self.home),
            mock.patch.object(config, "CACHE_DIR", self.cache),
            mock.patch.object(config, "STATE_DIR", self.state),
            mock.patch.object(config, "ACTIVE_TABS_DIR", self.state / "active-tabs"),
            mock.patch.object(config, "BROWSER_PROFILE", self.home / "browser-profile"),
            mock.patch.object(config, "BROWSER_PID", self.cache / "browser.pid"),
            mock.patch.object(config, "BROWSER_LOG", self.home / "logs" / "browser.log"),
            mock.patch.object(config, "WARM_TAB_FILE", self.cache / "warm-tab.json"),
            mock.patch.object(config, "SESSION_TABS_FILE", self.cache / "session-tabs.json"),
            mock.patch.object(config, "USAGE_CACHE", self.cache / "usage.json"),
            mock.patch.object(config, "ACCOUNTS_REGISTRY", self.home / "accounts.json"),
            mock.patch.object(config, "setting", side_effect=self._fake_setting),
            mock.patch.object(config, "cdp_port", return_value=9333),
            mock.patch.object(accounts, "_port_in_use", return_value=False),
        ]
        self._env_vals: dict[str, str] = {"AGY_GEMINI_ACCOUNT": "primary@example.com"}
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _fake_setting(self, key: str, default: str = "") -> str:
        return self._env_vals.get(key, default)

    def test_slugify_account_id(self) -> None:
        self.assertEqual(accounts.slugify_account_id("Work Account!"), "work-account")
        self.assertEqual(accounts.slugify_account_id("  dev_2 "), "dev_2")
        self.assertEqual(accounts.slugify_account_id("!!!"), "")
        self.assertEqual(accounts.slugify_account_id("CON"), "")
        self.assertEqual(accounts.slugify_account_id("nul"), "")
        self.assertEqual(accounts.slugify_account_id("com1"), "")
        self.assertFalse(accounts.slugify_account_id("a" * 31 + "-b").endswith("-"))

    def test_remove_account_delete_profile_strict_containment(self) -> None:
        accounts.add_account("work", email="work@example.com")
        other_dir = self.home / "accounts" / "other"
        other_dir.mkdir(parents=True, exist_ok=True)
        # Hand-edit work's profile_dir to equal HOME/accounts (must NOT be deleted!)
        raw = accounts.load_registry_raw()
        for item in raw["accounts"]:
            if item["id"] == "work":
                item["profile_dir"] = str(self.home / "accounts")
                item["enabled"] = "false"
        accounts.save_registry_raw(raw)
        loaded = accounts.find_account("work")
        self.assertFalse(loaded.enabled)
        accounts.remove_account("work", delete_profile=True)
        self.assertTrue(other_dir.exists())

    def test_default_primary_synthesis_when_no_registry(self) -> None:
        self.assertFalse(config.ACCOUNTS_REGISTRY.exists())
        listed = accounts.list_accounts()
        self.assertEqual(len(listed), 1)
        primary = listed[0]
        self.assertEqual(primary.id, accounts.PRIMARY_ACCOUNT_ID)
        self.assertTrue(primary.is_primary)
        self.assertEqual(primary.email, "primary@example.com")
        self.assertEqual(primary.cdp_port, 9333)
        self.assertEqual(primary.profile_dir, self.home / "browser-profile")
        self.assertEqual(primary.browser_pid, self.cache / "browser.pid")
        self.assertEqual(primary.warm_tab_file, self.cache / "warm-tab.json")
        self.assertEqual(primary.session_tabs_file, self.cache / "session-tabs.json")
        self.assertEqual(primary.usage_cache, self.cache / "usage.json")
        self.assertFalse(accounts.is_multi_account())

    def test_add_update_remove_accounts_and_isolated_paths(self) -> None:
        work = accounts.add_account("work", email="work@example.com", priority=2, weight=3)
        self.assertTrue(config.ACCOUNTS_REGISTRY.exists())
        self.assertEqual(work.id, "work")
        self.assertFalse(work.is_primary)
        self.assertEqual(work.email, "work@example.com")
        self.assertEqual(work.cdp_port, 9334)
        self.assertEqual(work.profile_dir, self.home / "accounts" / "work" / "browser-profile")
        self.assertEqual(work.cache_dir, self.cache / "accounts" / "work")
        self.assertEqual(work.browser_pid, self.cache / "accounts" / "work" / "browser.pid")
        self.assertEqual(work.warm_tab_file, self.cache / "accounts" / "work" / "warm-tab.json")
        self.assertEqual(work.usage_cache, self.cache / "accounts" / "work" / "usage.json")
        self.assertTrue(accounts.is_multi_account())

        # Primary was bootstrapped into registry automatically
        all_accts = accounts.list_accounts()
        self.assertEqual([a.id for a in all_accts], ["primary", "work"])

        # Find by id or email
        self.assertEqual(accounts.find_account("work").cdp_port, 9334)
        self.assertEqual(accounts.find_account("WORK@EXAMPLE.COM").id, "work")
        self.assertIsNone(accounts.find_account("missing"))

        # Update
        updated = accounts.update_account("work", enabled=False, priority=5)
        self.assertFalse(updated.enabled)
        self.assertEqual(updated.priority, 5)
        self.assertEqual([a.id for a in accounts.list_accounts(enabled_only=True)], ["primary"])

        # Duplicate id or port rejected
        with self.assertRaises(ValueError):
            accounts.add_account("work", email="other@example.com")
        with self.assertRaises(ValueError):
            accounts.add_account("third", cdp_port=9334)

        # Remove non-primary succeeds; removing primary fails
        with self.assertRaises(ValueError):
            accounts.remove_account("primary")
        removed = accounts.remove_account("work")
        self.assertEqual(removed.id, "work")
        self.assertEqual([a.id for a in accounts.list_accounts()], ["primary"])

    def test_browser_uses_account_port(self) -> None:
        work = accounts.add_account("work", email="work@example.com", cdp_port=9340)
        br_default = chrome.Browser(session="s1")
        br_work = chrome.Browser(session="s2", acct=work)
        br_explicit = chrome.Browser(session="s3", acct=work, port=9999)
        self.assertEqual(br_default.port, 9333)
        self.assertIsNone(br_default.acct)
        self.assertEqual(br_work.port, 9340)
        self.assertEqual(br_work.acct.id, "work")
        self.assertEqual(br_explicit.port, 9999)

    def test_active_tab_targets_scoped_by_account(self) -> None:
        config.register_active_tab("run-a", "TID-A", account_id="primary")
        config.register_active_tab("run-b", "TID-B", account_id="work")
        config.register_active_tab("run-legacy", "TID-L")

        self.assertEqual(config.active_tab_targets(), {"TID-A", "TID-B", "TID-L"})
        self.assertEqual(config.active_tab_targets(account_id="primary"), {"TID-A", "TID-L"})
        self.assertEqual(config.active_tab_targets(account_id="work"), {"TID-B"})
        self.assertEqual(config.active_tab_targets(exclude_run_key="run-a", account_id="primary"), {"TID-L"})
        self.assertEqual(config.active_tab_for_run("run-b"), "TID-B")

        config.unregister_active_tab("run-a")
        config.unregister_active_tab("run-b")
        config.unregister_active_tab("run-legacy")

    def test_tab_pool_per_account_state_isolation(self) -> None:
        work = accounts.add_account("work", email="work@example.com", cdp_port=9341)
        tab_pool.write_warm_state({"target_id": "T-PRIMARY"})
        tab_pool.write_warm_state({"target_id": "T-WORK"}, acct=work)
        self.assertEqual(tab_pool.read_warm_state()["target_id"], "T-PRIMARY")
        self.assertEqual(tab_pool.read_warm_state(acct=work)["target_id"], "T-WORK")

        tab_pool.write_session_tabs({"c1": {"target_id": "S1"}})
        tab_pool.write_session_tabs({"c2": {"target_id": "S2"}}, acct=work)
        self.assertIn("c1", tab_pool.read_session_tabs())
        self.assertNotIn("c2", tab_pool.read_session_tabs())
        self.assertIn("c2", tab_pool.read_session_tabs(acct=work))

    def test_browser_ensure_route_passes_account_and_rejects_unknown(self) -> None:
        work = accounts.add_account("work", email="work@example.com", cdp_port=9342)
        work.cache_dir.mkdir(parents=True, exist_ok=True)
        work.browser_pid.write_text("4242\n", encoding="utf-8")

        def _fake_request(query_params: dict[str, str]):
            return SimpleNamespace(
                client=SimpleNamespace(host="127.0.0.1"),
                headers={"host": "127.0.0.1:8765", "x-agy-browser-token": "secret-tok"},
                query_params=query_params,
            )

        with mock.patch.object(routes, "_BROWSER_ENSURE_TOKEN", "secret-tok"), \
             mock.patch.object(routes, "_cfg", side_effect=lambda name, default=None: "secret-tok" if name == "_BROWSER_ENSURE_TOKEN" else default), \
             mock.patch.object(chrome, "ensure_browser") as mock_ensure:
            # Unknown account -> 404
            resp_404 = asyncio.run(routes.browser_ensure_endpoint(_fake_request({"account": "nope"})))
            self.assertEqual(resp_404.status_code, 404)
            mock_ensure.assert_not_called()

            # Known account -> 200 and passes acct
            resp_ok = asyncio.run(routes.browser_ensure_endpoint(_fake_request({"account": "work", "visible": "1"})))
            self.assertEqual(resp_ok.status_code, 200)
            body = json.loads(resp_ok.body.decode("utf-8"))
            self.assertTrue(body["ok"])
            self.assertEqual(body["account"], "work")
            self.assertEqual(body["pid"], 4242)
            mock_ensure.assert_called_once()
            _, kwargs = mock_ensure.call_args
            self.assertEqual(kwargs["visible"], True)
            self.assertEqual(kwargs["via_server"], False)
            self.assertEqual(kwargs["acct"].id, "work")


if __name__ == "__main__":
    unittest.main()
