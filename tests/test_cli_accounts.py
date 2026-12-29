"""Phase 4 unit tests: CLI account management and --account flags."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
from agy_gemini.browser import chrome, usage
from agy_gemini.cli import browser_cmd, chats_cmd, info_cmd, settings_cmd
from agy_gemini.core import accounts, config
from agy_gemini.runtime import bridge, chats, pool


def _capture(fn, *args, **kwargs) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = fn(*args, **kwargs)
    return rc, out.getvalue(), err.getvalue()


class CliAccountsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.cache = self.root / "cache"
        self.home = self.root / "home"
        for d in (self.state, self.cache, self.home):
            d.mkdir(parents=True, exist_ok=True)
        self.patches = [
            mock.patch.object(config, "HOME", self.home),
            mock.patch.object(config, "STATE_DIR", self.state),
            mock.patch.object(config, "CACHE_DIR", self.cache),
            mock.patch.object(config, "SESS_DIR", self.state / "sessions"),
            mock.patch.object(config, "ACTIVE_DIR", self.state / "active"),
            mock.patch.object(config, "ACTIVE_TABS_DIR", self.state / "active-tabs"),
            mock.patch.object(config, "ACCOUNTS_REGISTRY", self.state / "accounts.json"),
            mock.patch.object(config, "ACCOUNT_CACHE", self.cache / "account-cache.json"),
            mock.patch.object(config, "USAGE_CACHE", self.cache / "usage-cache.json"),
            mock.patch.object(config, "DELETE_QUEUE_FILE", self.cache / "delete-queue.json"),
            mock.patch.object(config, "DELETE_FAILED_FILE", self.cache / "delete-failed.json"),
            mock.patch.object(config, "CONFIG", self.state / "config.env"),
            mock.patch.object(config, "SERVER_ENV", self.state / "server.env"),
            mock.patch.object(config, "BROWSER_PROFILE", self.state / "browser-profile"),
            mock.patch.object(config, "BROWSER_PID", self.cache / "browser.pid"),
            mock.patch.dict(os.environ, {}, clear=False),
        ]
        for p in self.patches:
            p.start()
        os.environ.pop("AGY_GEMINI_LB_STRATEGY", None)

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()
        self._tmp.cleanup()

    def test_account_lifecycle_add_list_enable_disable_strategy_remove(self) -> None:
        # Add without launching Chrome
        rc, out, err = _capture(
            settings_cmd.cmd_account,
            ["add", "work", "--email", "work@example.com", "--priority", "2", "--no-browser"],
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("Added account 'work'", out)

        # Invalid email rejected
        rc_bad, _, err_bad = _capture(settings_cmd.cmd_account, ["add", "bad", "--email", "not-an-email", "--no-browser"])
        self.assertEqual(rc_bad, 2)
        self.assertIn("invalid email", err_bad)

        # List text + JSON
        with mock.patch.object(chrome, "cdp_up", return_value=False):
            rc_l, out_l, _ = _capture(settings_cmd.cmd_account, ["list"])
            self.assertEqual(rc_l, 0)
            self.assertIn("primary", out_l)
            self.assertIn("work", out_l)
            self.assertIn("work@example.com", out_l)

            rc_j, out_j, _ = _capture(settings_cmd.cmd_account, ["list", "--json"])
            self.assertEqual(rc_j, 0)
            data = json.loads(out_j)
            self.assertEqual(data["strategy"], "least_used")
            self.assertEqual([a["id"] for a in data["accounts"]], ["primary", "work"])

        # Strategy set & get
        rc_s, out_s, _ = _capture(settings_cmd.cmd_account, ["strategy", "round_robin"])
        self.assertEqual(rc_s, 0)
        self.assertIn("round_robin", out_s)
        self.assertEqual(pool.effective_strategy(), "round_robin")

        rc_s2, out_s2, _ = _capture(settings_cmd.cmd_account, ["strategy"])
        self.assertEqual(rc_s2, 0)
        self.assertIn("Strategy: round_robin", out_s2)

        rc_sbad, _, _ = _capture(settings_cmd.cmd_account, ["strategy", "bogus"])
        self.assertEqual(rc_sbad, 2)

        # Disable & enable (enable clears cooldown)
        pool.mark_account_cooldown("work", reason="usage_limit", seconds=600)
        rc_dis, out_dis, _ = _capture(settings_cmd.cmd_account, ["disable", "work"])
        self.assertEqual(rc_dis, 0)
        self.assertIn("Disabled account 'work'", out_dis)
        self.assertFalse(accounts.resolve_account("work").enabled)

        rc_en, out_en, _ = _capture(settings_cmd.cmd_account, ["enable", "work"])
        self.assertEqual(rc_en, 0)
        self.assertIn("Enabled account 'work'", out_en)
        self.assertTrue(accounts.resolve_account("work").enabled)
        self.assertIsNone(pool.get_account_cooldown("work"))

        # Cannot remove primary
        rc_rp, _, err_rp = _capture(settings_cmd.cmd_account, ["remove", "primary"])
        self.assertEqual(rc_rp, 2)
        self.assertIn("primary", err_rp)

        # Remove secondary with --delete-profile
        work_ctx = accounts.resolve_account("work")
        work_ctx.profile_dir.mkdir(parents=True, exist_ok=True)
        (work_ctx.profile_dir / "marker.txt").write_text("x", encoding="utf-8")
        rc_rm, out_rm, _ = _capture(settings_cmd.cmd_account, ["remove", "work", "--delete-profile"])
        self.assertEqual(rc_rm, 0)
        self.assertIn("deleted profile directory", out_rm)
        self.assertFalse(work_ctx.profile_dir.exists())
        self.assertIsNone(accounts.find_account("work"))

    def test_account_add_launches_browser_and_probe_command(self) -> None:
        fake_proc = subprocess.CompletedProcess(["chrome"], 0, stdout="", stderr="")
        with mock.patch.object(chrome, "ensure_browser") as m_ensure, \
             mock.patch.object(chrome, "open_tab", return_value=fake_proc) as m_open, \
             mock.patch.object(settings_cmd, "server_info", return_value={"public_url": "https://example.ts.net"}):
            rc, out, err = _capture(settings_cmd.cmd_account, ["add", "team"])
        self.assertEqual(rc, 0, err)
        self.assertIn("Added account 'team'", out)
        self.assertIn("https://example.ts.net", out)
        m_ensure.assert_called_once()
        self.assertEqual(m_ensure.call_args.kwargs["acct"].id, "team")
        self.assertTrue(m_ensure.call_args.kwargs["visible"])
        m_open.assert_called_once()
        self.assertEqual(m_open.call_args.kwargs["acct"].id, "team")

        with mock.patch.object(
            bridge,
            "probe_account",
            return_value={"account": "team@example.com", "modes": {"helium": True, "neon": True}, "task_mode": True, "connector": True},
        ) as m_probe:
            rc_p, out_p, _ = _capture(settings_cmd.cmd_account, ["probe", "team"])
        self.assertEqual(rc_p, 0)
        self.assertIn("team@example.com", out_p)
        self.assertIn("connector: ok", out_p)
        self.assertEqual(m_probe.call_args.kwargs["acct"].id, "team")

    def test_browser_cmd_account_flag(self) -> None:
        accounts.add_account("work", email="work@example.com", priority=2)
        work = accounts.resolve_account("work")

        rc_bad, _, err_bad = _capture(browser_cmd.cmd_browser, ["status", "--account", "nope"])
        self.assertEqual(rc_bad, 2)
        self.assertIn("unknown account", err_bad)

        with mock.patch.object(chrome, "cdp_version", return_value=(False, "")) as m_ver, \
             mock.patch.object(chrome, "browser_binary", return_value="C:/chrome.exe"):
            rc, out, _ = _capture(browser_cmd.cmd_browser, ["--account", "work", "status"])
        self.assertEqual(rc, 0)
        self.assertIn("Account:  work (work@example.com)", out)
        self.assertIn(f"CDP port: {work.cdp_port}", out)
        self.assertEqual(m_ver.call_args.kwargs["acct"].id, "work")

        fake_proc = subprocess.CompletedProcess(["chrome"], 0, stdout="", stderr="")
        with mock.patch.object(chrome, "running_headless", return_value=False), \
             mock.patch.object(chrome, "ensure_browser") as m_ensure, \
             mock.patch.object(chrome, "open_tab", return_value=fake_proc) as m_open:
            rc_o, out_o, _ = _capture(browser_cmd.cmd_browser, ["open", "--account=work"])
        self.assertEqual(rc_o, 0)
        self.assertIn("(work)", out_o)
        self.assertEqual(m_ensure.call_args.kwargs["acct"].id, "work")
        self.assertEqual(m_open.call_args.kwargs["acct"].id, "work")

    def test_usage_and_status_account_flag_and_multi_account(self) -> None:
        accounts.add_account("work", email="work@example.com", priority=2)
        accounts.update_account("primary", email="primary@example.com")
        work = accounts.resolve_account("work")
        primary = accounts.resolve_account("primary")

        # usage --url --account work
        rc_u, out_u, _ = _capture(info_cmd.cmd_usage, ["--url", "--account", "work", "--provider-id", "agyg"])
        self.assertEqual(rc_u, 0)
        self.assertIn("account=work", out_u)
        self.assertIn("providerInstanceId=agyg", out_u)

        # usage --account work
        snap_w = usage.UsageSnapshot(
            plan=None,
            account="work@example.com",
            account_id="work",
            fetched_at=1700000000.0,
            windows=(usage.UsageWindow(id="session", kind="session", label="Session", used_percent=20.0),),
        )
        with mock.patch.object(usage, "fetch_usage", return_value=snap_w) as m_fu:
            rc_w, out_w, _ = _capture(info_cmd.cmd_usage, ["--account", "work", "--json"])
        self.assertEqual(rc_w, 0)
        self.assertEqual(json.loads(out_w)["account_id"], "work")
        self.assertEqual(m_fu.call_args.kwargs["acct"].id, "work")

        # usage multi-account (no --account)
        snap_p = usage.UsageSnapshot(
            plan=None,
            account="primary@example.com",
            account_id="primary",
            fetched_at=1700000000.0,
            windows=(usage.UsageWindow(id="session", kind="session", label="Session", used_percent=50.0),),
        )
        with mock.patch.object(usage, "fetch_all_usage", return_value=[(primary, snap_p, None), (work, snap_w, None)]):
            rc_m, out_m, _ = _capture(info_cmd.cmd_usage, ["--t3", "--provider-id", "agyg"])
        self.assertEqual(rc_m, 0)
        t3 = json.loads(out_m)
        self.assertEqual(len(t3["accounts"]), 2)

        # status --json (multi-account) and status --account work
        fake_srv = {
            "health": None, "pid": None, "port": 8765, "public_url": "https://x.ts.net",
            "access": "sandbox", "workspace": str(self.root), "allow_network": False, "log": "",
        }
        with mock.patch.object(info_cmd, "server_info", return_value=fake_srv), \
             mock.patch.object(chrome, "cdp_version", return_value=(False, "")), \
             mock.patch.object(chrome, "cdp_up", return_value=False), \
             mock.patch.object(chrome, "browser_binary", return_value="C:/chrome.exe"):
            rc_st, out_st, _ = _capture(info_cmd.cmd_status, ["--json"])
            self.assertEqual(rc_st, 0)
            st = json.loads(out_st)
            self.assertEqual(len(st["accounts"]), 2)
            self.assertEqual(st["lb_strategy"], "least_used")

            rc_stw, out_stw, _ = _capture(info_cmd.cmd_status, ["--account", "work", "--json"])
            self.assertEqual(rc_stw, 0)
            stw = json.loads(out_stw)
            self.assertEqual(stw["account_id"], "work")
            self.assertEqual(stw["browser"]["cdp_port"], work.cdp_port)

    def test_chats_cmd_account_flag(self) -> None:
        accounts.add_account("work", email="work@example.com", priority=2)
        chats.write_queue({
            "aaa1111111111111": {"url": "https://gemini.google.com/app/aaa1111111111111", "account_id": "primary", "reason": "ttl", "queued_at": 1.0},
            "bbb2222222222222": {"url": "https://gemini.google.com/app/bbb2222222222222", "account_id": "work", "reason": "ttl", "queued_at": 2.0},
        })
        chats.write_failed({
            "ccc3333333333333": {"url": "https://gemini.google.com/app/ccc3333333333333", "account_id": "primary", "last_error": "err", "failed_at": 1.0},
            "ddd4444444444444": {"url": "https://gemini.google.com/app/ddd4444444444444", "account_id": "work", "last_error": "err", "failed_at": 2.0},
        })

        rc_s, out_s, _ = _capture(chats_cmd.cmd_chats, ["status", "--account", "work"])
        self.assertEqual(rc_s, 0)
        self.assertIn("Account filter: work", out_s)
        self.assertIn("bbb2222222222222", out_s)
        self.assertNotIn("aaa1111111111111", out_s)

        # retry --account work --no-drain only requeues work's failed chat
        rc_r, out_r, _ = _capture(chats_cmd.cmd_chats, ["retry", "--account", "work", "--no-drain"])
        self.assertEqual(rc_r, 0)
        self.assertIn("Re-queued 1 failed chat(s)", out_r)
        self.assertIn("ddd4444444444444", chats.read_queue())
        self.assertIn("ccc3333333333333", chats.read_failed())
        self.assertNotIn("ddd4444444444444", chats.read_failed())

        # drain --account work passes account_id="work"
        fake_summary = {"deleted": 1, "already_gone": 0, "failed": 0, "dropped": 0, "remaining": 1, "yielded": False}
        with mock.patch.object(chats, "drain_delete_queue", return_value=fake_summary) as m_drain:
            rc_d, _, _ = _capture(chats_cmd.cmd_chats, ["drain", "--account", "work"])
        self.assertEqual(rc_d, 0)
        self.assertEqual(m_drain.call_args.kwargs["account_id"], "work")

    def test_phase4_review_regressions(self) -> None:
        accounts.add_account("work", email="work@example.com", priority=2)
        work = accounts.resolve_account("work")

        # 1. requeue_failed handles legacy failed entries without account_id
        chats.write_queue({})
        chats.write_failed({
            "eee5555555555555": {"url": "https://gemini.google.com/app/eee5555555555555", "last_error": "err", "failed_at": 1.0},
            "fff6666666666666": {"url": "https://gemini.google.com/app/fff6666666666666", "account": "work@example.com", "last_error": "err", "failed_at": 2.0},
        })
        rc_r, out_r, _ = _capture(chats_cmd.cmd_chats, ["retry", "--account", "work", "--no-drain"])
        self.assertEqual(rc_r, 0)
        self.assertIn("Re-queued 1 failed chat(s)", out_r)
        self.assertIn("fff6666666666666", chats.read_queue())
        self.assertIn("eee5555555555555", chats.read_failed())
        # Legacy entry without account_id routes to primary
        rc_rp, out_rp, _ = _capture(chats_cmd.cmd_chats, ["retry", "--account", "primary", "--no-drain"])
        self.assertEqual(rc_rp, 0)
        self.assertIn("Re-queued 1 failed chat(s)", out_rp)
        self.assertIn("eee5555555555555", chats.read_queue())

        # 2. status --account work with running browser calls detect_signed_in_account(acct=work)
        fake_srv = {
            "health": None, "pid": None, "port": 8765, "public_url": "https://x.ts.net",
            "access": "sandbox", "workspace": str(self.root), "allow_network": False, "log": "",
        }
        with mock.patch.object(info_cmd, "server_info", return_value=fake_srv), \
             mock.patch.object(chrome, "cdp_version", return_value=(True, "Chrome/130")), \
             mock.patch.object(chrome, "cdp_pages", return_value=[{"id": "t1", "url": "https://gemini.google.com/app"}]) as m_pages, \
             mock.patch.object(bridge, "_new_browser") as m_br:
            fake_br = mock.Mock()
            fake_br.eval.return_value = "Google Account: Work (work@example.com)"
            m_br.return_value = fake_br
            rc_st, out_st, _ = _capture(info_cmd.cmd_status, ["--account", "work", "--json"])
        self.assertEqual(rc_st, 0)
        st = json.loads(out_st)
        self.assertEqual(st["signed_in"], "work@example.com")
        self.assertEqual(m_pages.call_args.kwargs["acct"].id, "work")
        self.assertEqual(m_br.call_args.kwargs["acct"].id, "work")

        # 3. browser rejects --account on global subcommands (list, use, reset) & malformed --account=
        rc_bu, _, err_bu = _capture(browser_cmd.cmd_browser, ["use", "chrome", "--account", "work"])
        self.assertEqual(rc_bu, 2)
        self.assertIn("not supported", err_bu)
        rc_eq, _, err_eq = _capture(browser_cmd.cmd_browser, ["status", "--account="])
        self.assertEqual(rc_eq, 2)
        self.assertIn("requires", err_eq)

        # 4. account remove blocks when active tabs exist, and reports accurately when profile dir didn't exist
        config.register_active_tab("rk1", "tab1", account_id="work")
        rc_busy, _, err_busy = _capture(settings_cmd.cmd_account, ["remove", "work", "--delete-profile"])
        self.assertEqual(rc_busy, 1)
        self.assertIn("active turn", err_busy)
        config.unregister_active_tab("rk1")

        self.assertFalse(work.profile_dir.exists())
        rc_rm, out_rm, _ = _capture(settings_cmd.cmd_account, ["remove", "work", "--delete-profile"])
        self.assertEqual(rc_rm, 0)
        self.assertIn("no profile directory existed", out_rm)

    def test_doctor_multi_account_checks(self) -> None:
        from agy_gemini.cli import doctor as doctor_cmd

        accounts.add_account("work", email="work@example.com", priority=2)
        fake_srv = {
            "health": {"mode": "full", "workspace": "/", "network": True},
            "pid": 1234, "pid_alive": True, "port": 8791,
            "public_url": "http://127.0.0.1:8791", "log": "server.log",
        }
        fake_ts = {"exe": None, "backend": "", "dns_name": "", "funnel_ports": []}
        with (
            mock.patch.object(doctor_cmd.commands, "server_info", return_value=fake_srv),
            mock.patch.object(doctor_cmd.commands, "tailscale_status", return_value=fake_ts),
            mock.patch.object(doctor_cmd.chrome, "browser_binary", return_value="chrome.exe"),
            mock.patch.object(doctor_cmd.chrome, "cdp_version", side_effect=lambda acct=None: (True, f"Chrome/{acct.id if acct else 'single'}")),
            mock.patch.object(bridge, "detect_signed_in_account", side_effect=lambda acct=None: f"{acct.id}@example.com" if acct else "single@example.com"),
        ):
            results = doctor_cmd.run_checks(live=False)
        by_name = {r.name: r for r in results}
        self.assertIn("Accounts", by_name)
        self.assertTrue(by_name["Accounts"].ok)
        self.assertIn("2/2 enabled", by_name["Accounts"].detail)
        self.assertIn("Browser (primary)", by_name)
        self.assertIn("Browser (work)", by_name)
        self.assertIn("Google sign-in (primary)", by_name)
        self.assertIn("Google sign-in (work)", by_name)
        self.assertIn("work@example.com", by_name["Google sign-in (work)"].detail)


if __name__ == "__main__":
    unittest.main()
