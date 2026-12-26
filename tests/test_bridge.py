"""Tests for agy_gemini.runtime.bridge and agy_gemini.browser.chrome tab/session management."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import tests  # noqa: F401
from agy_gemini.browser import chrome as browser
from agy_gemini.cli import commands
from agy_gemini.core import config
from agy_gemini.runtime import bridge, inbox


class TestBridge(unittest.TestCase):
    def test_quota_limited_mode_stays_listed_and_recovers_on_next_turn(self) -> None:
        account = "me@example.com"
        ready = {"label": "Deeper analysis", "sublabel": "Neon", "locked": False}
        limited = {**ready, "sublabel": "Limit resets 20 Dec, 4:38 pm", "locked": True}
        plan_locked = {"label": "Everyday help", "sublabel": "Upgrade for higher usage limits", "locked": True}
        snapshot = 'button "Selected model: Deeper analysis" [ref=e1]'
        br = mock.Mock()
        br.run.side_effect = lambda command, *_args, **_kwargs: snapshot if command == "snapshot" else ""
        br.eval.side_effect = [[limited, plan_locked], [ready, plan_locked]]

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(config, "ACCOUNT_CACHE", Path(tmp) / "accounts.json"):
            bridge._remember_picker_catalog(account, bridge.parse_picker_modes([ready, plan_locked]))
            # A quota entry can also be discovered by an account probe while Neon is already selected.
            bridge._remember_picker_catalog(account, bridge.parse_picker_modes([limited, plan_locked]))
            expected = [{"modelId": "neon", "name": "Neon"}]
            self.assertEqual(config.available_models_for_account(account), expected)
            self.assertEqual(config.available_models_for_account(account, include_quota=False), [{"modelId": "auto", "name": "Auto"}])

            with self.assertRaisesRegex(bridge.UsageLimitError, "Limit resets 20 Dec, 4:38 pm"):
                bridge._select_mode(br, "Deeper analysis", alias="Neon", account=account)
            self.assertEqual(config.available_models_for_account(account), expected)

            self.assertEqual(bridge._select_mode(br, "Deeper analysis", alias="Neon", account=account),
                             (True, "Deeper analysis", False))
            self.assertEqual(config.available_models_for_account(account, include_quota=False), expected)
            self.assertEqual(br.eval.call_count, 2)

    def test_quota_classification_upsell_and_prior_entitlement(self) -> None:
        account = "me@example.com"
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(config, "ACCOUNT_CACHE", Path(tmp) / "accounts.json"):
            # Initial unlocked snapshot for Neon & Helium; Code is plan-locked with lock icon.
            initial = [
                {"label": "Deeper analysis", "sublabel": "Neon", "locked": False},
                {"label": "Everyday help", "sublabel": "Helium", "locked": False},
                {"label": "Code & complex work", "sublabel": "Upgrade for higher usage limits",
                 "locked": True, "disabled": True, "has_lock": True},
            ]
            bridge._remember_picker_catalog(account, bridge.parse_picker_modes(initial))
            self.assertIsNotNone(config.cached_mode_entry("Code and complex work", account))

            # Neon shows reset + Upgrade upsell; Helium becomes disabled with non-English text (no lock icon).
            updated = [
                {"label": "Deeper analysis", "sublabel": "Limit resets 20 Dec, 4:38 pm · Upgrade for higher limits",
                 "locked": True, "disabled": True, "has_lock": False},
                {"label": "Everyday help", "sublabel": "Limite atteinte",
                 "locked": True, "disabled": True, "has_lock": False},
                {"label": "Code & complex work", "sublabel": "Upgrade for higher usage limits",
                 "locked": True, "disabled": True, "has_lock": True},
            ]
            bridge._remember_picker_catalog(account, bridge.parse_picker_modes(updated))
            ids = [m["modelId"] for m in config.available_models_for_account(account)]
            self.assertEqual(ids, ["neon", "helium"])
            self.assertIn("Limit resets", config.mode_quota_message(config.cached_mode_entry("neon", account) or {}))
            self.assertEqual(config.mode_quota_message(config.cached_mode_entry("helium", account) or {}), "Limite atteinte")

            # "Try again after ..." also classifies as quota even without prior unlock.
            try_again = bridge.parse_picker_modes([
                {"label": "Deeper analysis", "sublabel": "Try again after 4:38 pm", "locked": True, "disabled": True}
            ])
            self.assertEqual(config.mode_quota_message(try_again[0]), "Try again after 4:38 pm")

    def test_mark_mode_quota_limited_triggers_picker_recheck_on_retry(self) -> None:
        account = "me@example.com"
        ready = {"label": "Deeper analysis", "sublabel": "Neon", "locked": False}
        snapshot = 'button "Selected model: Deeper analysis" [ref=e1]'
        br = mock.Mock()
        br.run.side_effect = lambda command, *_args, **_kwargs: snapshot if command == "snapshot" else ""
        br.eval.return_value = [ready]

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(config, "ACCOUNT_CACHE", Path(tmp) / "accounts.json"):
            bridge._remember_picker_catalog(account, bridge.parse_picker_modes([ready]))
            bridge._mark_mode_quota_limited(account, "deep", "Limit resets 20 Dec, 4:38 pm")
            self.assertEqual(config.available_models_for_account(account, include_quota=False),
                             [{"modelId": "auto", "name": "Auto"}])
            # Even though Neon is already selected in the tab, _select_mode must open the picker and recover.
            self.assertEqual(bridge._select_mode(br, "Deeper analysis", alias="Neon", account=account, model_id="deep"),
                             (True, "Deeper analysis", False))
            self.assertEqual(br.eval.call_count, 1)
            self.assertEqual(config.available_models_for_account(account, include_quota=False),
                             [{"modelId": "neon", "name": "Neon"}])

    def test_reused_open_tab_does_not_retry_usage_limit_error(self) -> None:
        args = mock.Mock(
            window=0, model="deep", task=False, account="me@example.com",
            resume_chat="https://gemini.google.com/app/deadbeef1234",
            persistent_chat=True, session_id="agyg-1234",
        )
        fake_br = mock.Mock()
        with mock.patch.object(bridge.chrome, "find_open_chat_target", return_value="tab-1"), \
             mock.patch.object(bridge, "Browser", return_value=fake_br) as mock_browser, \
             mock.patch.object(bridge, "start_chat", side_effect=bridge.UsageLimitError("Limit resets 20 Dec, 4:38 pm")) as mock_start:
            with self.assertRaises(bridge.UsageLimitError):
                bridge._open_or_reuse_chat(Path("."), "q1", "hi", args, "owner", None)
            self.assertEqual(mock_start.call_count, 1)
            self.assertEqual(mock_browser.call_count, 1)
            fake_br.close.assert_called_once_with(close_target=False)

    def test_prompt_text_sandbox_and_full_modes(self) -> None:
        ws = Path(r"C:\fake\ws")
        proj = ws / "proj"
        with mock.patch.object(config, "sandbox_root", return_value=str(ws)), \
             mock.patch.object(config, "to_model_path", return_value="/workspace/proj"):
            one_shot = bridge.prompt_text(proj, "q1", "Check tests", window=0)
            self.assertEqual(one_shot, "[q1 | project: /workspace/proj | submit_answer]\n\nCheck tests")
            self.assertNotIn("window=", one_shot)

            windowed = bridge.prompt_text(proj, "q1", "Check tests", window=15)
            self.assertIn("window=15m", windowed)
            self.assertIn("submit_answer", windowed)

            tagged = bridge.prompt_text(proj, "q1", "Check tests", window=0, session_id="agyg-123")
            self.assertEqual(tagged, "[q1 | sid: agyg-123 | project: /workspace/proj | submit_answer]\n\nCheck tests")

        with mock.patch.object(config, "sandbox_root", return_value=None), \
             mock.patch.object(config, "to_model_path", return_value=str(proj)):
            full = bridge.prompt_text(proj, "q2", "Hi", window=0)
            self.assertIn(proj.as_posix(), full)
            self.assertNotIn("AppContainer", full)

    def test_picker_mode_and_matching(self) -> None:
        snap = 'button "Open mode picker, currently Gemini Pro" [ref=e12]'
        self.assertEqual(bridge._read_picker_mode(snap), "Gemini Pro")
        snap_new = 'button "Selected model: Pro" [ref=e12]'
        self.assertEqual(bridge._read_picker_mode(snap_new), "Pro")
        self.assertTrue(bridge._mode_matches("Gemini Pro", "Deeper analysis", "Pro"))
        self.assertTrue(bridge._mode_matches("Fast", "fast"))
        self.assertFalse(bridge._mode_matches("Auto", "Deeper analysis", "Pro"))
        self.assertFalse(bridge._mode_matches("", "Fast"))

    def test_detect_upgrade_modal(self) -> None:
        snap = 'heading "Unlock more with Google AI Pro" [ref=e1]\nbutton "Not now" [ref=e7]\nbutton "Upgrade" [ref=e8]'
        found, ref = bridge._detect_upgrade_modal(snap)
        self.assertTrue(found)
        self.assertEqual(ref, "@e7")

        found2, ref2 = bridge._detect_upgrade_modal("", {"heading": "Unlock Deep", "text": "Upgrade now"})
        self.assertTrue(found2)
        self.assertIsNone(ref2)

        found3, ref3 = bridge._detect_upgrade_modal('button "Send message" [ref=e3]', None)
        self.assertFalse(found3)
        self.assertIsNone(ref3)

    def test_extract_limit_message(self) -> None:
        msg = bridge.extract_limit_message("Banner: You've reached your limit until 5:00 PM. Other text.")
        self.assertIsNotNone(msg)
        self.assertIn("limit", msg.lower())

        msg_reply = bridge.extract_limit_message(reply="Sorry, you've reached your usage limit for today.")
        self.assertIsNotNone(msg_reply)

        self.assertIsNone(bridge.extract_limit_message("All systems operational."))
        self.assertIsNone(bridge.extract_limit_message(reply="Here is a very long normal answer. " * 30))

    def test_dismiss_apps_promo_with_not_now(self) -> None:
        br = mock.Mock()
        br.ref.return_value = "@e1"
        with mock.patch.object(bridge, "_visible_dialog", return_value={"text": "Upgrade your plan. Not now"}):
            bridge._dismiss_apps_promo(br)
        br.run.assert_not_called()
        with mock.patch.object(bridge, "_visible_dialog", return_value={
            "text": "Get quick info from your email, calendar and photos. Not now. Try it."
        }):
            bridge._dismiss_apps_promo(br)
        br.ref.assert_called_once_with(r'button "Not now"')
        br.run.assert_called_once_with("click", "@e1")

    def test_enter_task_mode_retries_with_fresh_button(self) -> None:
        br = mock.Mock()
        br.wait_fn.side_effect = [RuntimeError("first click did not select Task"), None]
        br.eval.return_value = False
        br.ref.return_value = "@e2"
        with mock.patch.object(bridge, "_dismiss_apps_promo") as dismiss:
            bridge._enter_task_mode(br, "@e1")
        self.assertEqual(
            br.run.call_args_list,
            [mock.call("click", "@e1"), mock.call("get", "url", check=False), mock.call("click", "@e2")],
        )
        self.assertEqual(br.wait_fn.call_args_list[0].kwargs.get("label"), "task_mode_selected")
        dismiss.assert_called_once_with(br)

        # Redirect to /sorry during task mode click raises GoogleVerificationError immediately
        br2 = mock.Mock()
        br2.wait_fn.side_effect = RuntimeError("timeout")
        br2.run.side_effect = ["", "https://www.google.com/sorry/index"]
        with self.assertRaises(bridge.GoogleVerificationError):
            bridge._enter_task_mode(br2, "@e1")

    def test_git_exclude_path_supports_worktree_git_file(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-wt-"))
        try:
            # Normal repo
            repo = tmp / "repo"
            (repo / ".git" / "info").mkdir(parents=True)
            self.assertEqual(bridge._git_exclude_path(repo), repo / ".git" / "info" / "exclude")

            # Git worktree where .git is a file pointing at gitdir
            wt = tmp / "wt"
            wt.mkdir()
            real_gitdir = repo / ".git" / "worktrees" / "wt"
            (real_gitdir / "info").mkdir(parents=True)
            (wt / ".git").write_text(f"gitdir: {real_gitdir}\n", encoding="utf-8")
            self.assertEqual(bridge._git_exclude_path(wt), real_gitdir / "info" / "exclude")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_health_check_requires_agy_gemini_app_id(self) -> None:
        with mock.patch.object(config, "http_get", return_value=(200, '{"ok": true, "workspace": "/mnt/c/dev"}')):
            self.assertFalse(config.http_health_ok("http://127.0.0.1:8791/health", 2.0,
                                                   use_proxy=False, expect_app="agy-gemini"))
            self.assertIsNone(commands.server_health(8791))
        with mock.patch.object(config, "http_get",
                               return_value=(200, '{"ok": true, "app": "agy-gemini", "mode": "sandbox"}')):
            self.assertTrue(config.http_health_ok("http://127.0.0.1:8791/health", 2.0,
                                                  use_proxy=False, expect_app="agy-gemini"))
            self.assertEqual(commands.server_health(8791)["app"], "agy-gemini")

    def test_parallel_same_repo_browser_sessions_and_state(self) -> None:
        proj = Path(r"C:\fake\repo")
        s1 = browser.browser_session(proj, run_key="100-a")
        s2 = browser.browser_session(proj, run_key="100-b")
        self.assertNotEqual(s1, s2)
        self.assertEqual(browser.browser_session(proj), browser.browser_session(proj))

        st: dict = {}
        bridge._save_turn_session(st, "q1", {"id": "id1", "chat": "https://gemini.google.com/app/111"}, update_shared=False)
        bridge._save_turn_session(st, "q2", {"id": "id2", "chat": "https://gemini.google.com/app/222"}, update_shared=False)
        self.assertEqual(bridge._turn_session(st, "q1")["chat"], "https://gemini.google.com/app/111")
        self.assertEqual(bridge._turn_session(st, "q2")["chat"], "https://gemini.google.com/app/222")

    def test_emit_progress_delta_buffers_until_boundary(self) -> None:
        cur, chunk = bridge._emit_progress_delta("", "Checking")
        self.assertEqual((cur, chunk), ("", ""))

        full = "Reading inbox.py and bridge.py to verify follow-up delivery."
        cur, chunk = bridge._emit_progress_delta("", full)
        self.assertEqual(cur, full)
        self.assertEqual(chunk, full)

        # Repeated poll with unchanged text emits nothing
        cur2, chunk2 = bridge._emit_progress_delta(cur, full)
        self.assertEqual(chunk2, "")

        # Flush emits short trailing fragments cleanly
        cur3, chunk3 = bridge._emit_progress_delta(cur2, full + " Done")
        self.assertEqual(chunk3, "")
        cur4, chunk4 = bridge._emit_progress_delta(cur2, full + " Done", flush=True)
        self.assertEqual(chunk4, "Done")

    def test_warm_tab_claim_contention_and_disable(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-warm-"))
        wt_file = tmp / "warm-tab.json"
        try:
            import time
            pages = [{"id": "T1", "type": "page", "url": "https://gemini.google.com/app"}]
            with mock.patch.object(config, "WARM_TAB_FILE", wt_file), \
                 mock.patch.object(browser, "cdp_up", return_value=True), \
                 mock.patch.object(browser, "cdp_pages", return_value=pages):
                browser.write_warm_state({
                    "session": browser.WARM_SESSION,
                    "target_id": "T1",
                    "account": "a@example.com",
                    "created": time.time(),
                    "busy": False,
                    "pid": 0,
                    "owner": "",
                })
                # Disabled via config
                with mock.patch.object(config, "warm_tab_enabled", return_value=False):
                    self.assertFalse(bridge.claim_warm_tab("a@example.com", owner="r1"))
                # Wrong account rejected
                self.assertFalse(bridge.claim_warm_tab("other@example.com", owner="r1"))
                # First matching claim succeeds; concurrent second claim sees busy=True
                self.assertTrue(bridge.claim_warm_tab("a@example.com", owner="r1"))
                self.assertFalse(bridge.claim_warm_tab("a@example.com", owner="r2"))
                # Release clears slot
                bridge.release_warm_tab(owner="r2", discard=False)
                self.assertTrue(wt_file.exists())
                bridge.release_warm_tab(owner="r1", discard=False)
                self.assertFalse(wt_file.exists())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_prune_idle_tabs_protects_warm_active_and_live_tabs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agyg-tabs-") as td:
            tmp = Path(td)
            old_ts = time.time() - 7200
            with mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch.object(config, "SESSION_TABS_FILE", tmp / "session-tabs.json"), \
                 mock.patch.object(config, "WARM_TAB_FILE", tmp / "warm-tab.json"), \
                 mock.patch.object(config, "ACTIVE_TABS_DIR", tmp / "active-tabs"), \
                 mock.patch.object(config, "read_pid", return_value=os.getpid()), \
                 mock.patch.object(browser.winplat, "pid_alive", return_value=True), \
                 mock.patch.object(config, "session_tab_ttl", return_value=60):
                config.register_active_tab("run-live", "TID-LIVE")
                config.register_active_tab("run-blank", "TID-ACTIVE-BLANK")
                browser.write_warm_state({"target_id": "TID-WARM", "busy": False, "pid": 0})
                browser.write_session_tabs({
                    "aaaa1111bbbb": {"target_id": "TID-LIVE", "url": "https://gemini.google.com/app/aaaa1111bbbb", "ts": old_ts},
                    "cccc2222dddd": {"target_id": "TID-IDLE", "url": "https://gemini.google.com/app/cccc2222dddd", "ts": old_ts},
                })
                pages = [
                    {"id": "TID-WARM", "url": "https://gemini.google.com/app"},
                    {"id": "TID-ACTIVE-BLANK", "url": "https://gemini.google.com/app"},
                    {"id": "TID-ORPHAN-BLANK", "url": "https://gemini.google.com/app"},
                    {"id": "TID-EMPTY", "url": "about:blank"},
                    {"id": "TID-LIVE", "url": "https://gemini.google.com/app/aaaa1111bbbb"},
                    {"id": "TID-IDLE", "url": "https://gemini.google.com/app/cccc2222dddd"},
                    {"id": "TID-UNTRACKED-CHAT", "url": "https://gemini.google.com/app/ffff0000eeee"},
                ]
                closed: list[str] = []
                verify_flag = tmp / "verify-visible.flag"
                verify_flag.write_text(str(time.time()), encoding="utf-8")
                with mock.patch.object(browser, "cdp_pages", return_value=pages), \
                     mock.patch.object(browser, "close_cdp_target", side_effect=lambda tid: closed.append(tid) or True):
                    # While verification is active, idle tabs are left untouched.
                    browser.prune_idle_tabs()
                    self.assertEqual(closed, [])
                    verify_flag.unlink()
                    # Once verification is inactive, idle tabs are pruned in headed mode too.
                    browser.prune_idle_tabs()
                self.assertEqual(set(closed), {"TID-ORPHAN-BLANK", "TID-EMPTY", "TID-IDLE"})
                remaining = browser.read_session_tabs()
                self.assertIn("aaaa1111bbbb", remaining)
                self.assertNotIn("cccc2222dddd", remaining)

    def test_parse_picker_modes_formats_names_and_filters_locked(self) -> None:
        raw = [
            {"label": "Auto", "sublabel": "Adapts to your needs", "locked": False},
            {"label": "Everyday help", "sublabel": "Flash", "locked": False},
            {"label": "Deeper analysis", "sublabel": "Pro", "locked": False},
            {"label": "Code and complex work", "sublabel": "Coder", "locked": True},
            {"label": "Ultra research", "sublabel": "Research", "locked": False},
        ]
        catalog = bridge.parse_picker_modes(raw)
        by_id = {m["id"]: m for m in catalog}
        self.assertEqual(by_id["auto"]["display_name"], "Auto")
        self.assertEqual(by_id["flash"]["display_name"], "Flash")
        self.assertEqual(by_id["pro"]["display_name"], "Pro")
        self.assertEqual(by_id["coder"]["display_name"], "Coder")
        self.assertTrue(by_id["coder"]["locked"])
        self.assertEqual(by_id["research"]["display_name"], "Research")

        tmp = Path(tempfile.mkdtemp(prefix="agyg-models-"))
        acct_file = tmp / "accounts.json"
        try:
            acct_file.write_text(json.dumps({
                "me@example.com": {"modes_catalog": catalog, "plan": "paid"}
            }), encoding="utf-8")
            with mock.patch.object(config, "ACCOUNT_CACHE", acct_file):
                models = config.available_models_for_account("me@example.com")
                ids = [m["modelId"] for m in models]
                names = {m["modelId"]: m["name"] for m in models}
                self.assertEqual(ids, ["auto", "flash", "pro", "research"])
                self.assertNotIn("best", ids)  # synthetic best removed
                self.assertNotIn("coder", ids)  # locked entry excluded
                self.assertEqual(names["pro"], "Pro")
                self.assertEqual(names["flash"], "Flash")
                self.assertEqual(names["auto"], "Auto")
                self.assertEqual(names["research"], "Research")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_parse_thinking_levels_and_select_thought_level(self) -> None:
        raw_levels = [
            {"label": "Low", "sublabel": "Fast and efficient", "checked": True, "disabled": False},
            {"label": "Medium", "sublabel": "Balanced depth", "checked": False, "disabled": False},
            {"label": "High", "sublabel": "Extra thorough", "checked": False, "disabled": False},
        ]
        parsed = bridge.parse_thinking_levels(raw_levels)
        self.assertEqual([x["value"] for x in parsed], ["low", "medium", "high"])
        self.assertEqual(parsed[1]["description"], "Balanced depth")

        br = mock.Mock()
        br.try_ref.return_value = "@e1"
        snaps = iter([
            'menuitem "Thinking level" [ref=e5]',
            'menuitemradio "Low Fast and efficient" [ref=e6]\nmenuitemradio "Medium Balanced depth" [ref=e7]',
        ])
        br.run.side_effect = lambda cmd, *_args, **_kwargs: next(snaps) if cmd == "snapshot" else ""
        br.eval.return_value = raw_levels
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(config, "ACCOUNT_CACHE", Path(tmp) / "accounts.json"):
            ok, picked = bridge._select_thought_level(br, "medium", account="me@example.com")
        self.assertTrue(ok)
        self.assertEqual(picked, "Medium")
        br.run.assert_any_call("click", "@e7")

    def test_submit_prompt_verifies_retries_send_and_reports_state(self) -> None:
        # 1. Accepted immediately on Enter -> does NOT click Send button.
        br = mock.Mock()
        states_ok = [
            {"url": "https://gemini.google.com/app", "composer": "=== Question q1 === hi",
             "generating": False, "canSend": True, "dialog": None, "banners": []},
            {"url": "https://gemini.google.com/app/deadbeef", "composer": "",
             "generating": True, "canSend": False, "dialog": None, "banners": []},
        ]
        br.eval.side_effect = states_ok
        with mock.patch.object(bridge.time, "sleep", return_value=None):
            url = bridge._submit_prompt(br, qid="q1", resume_chat=False, timeout_s=10)
        self.assertEqual(url, "https://gemini.google.com/app/deadbeef")
        br.run.assert_called_once_with("press", "Enter")

        # 2. Prompt stuck in composer -> retries once via real Send button click, then succeeds.
        br2 = mock.Mock()
        unsent = {"url": "https://gemini.google.com/app", "composer": "=== Question q2 === hi",
                  "generating": False, "canSend": True, "dialog": None, "banners": []}
        sent = {"url": "https://gemini.google.com/app/cafebabe", "composer": "",
                "generating": True, "canSend": False, "dialog": None, "banners": []}
        br2.eval.side_effect = [unsent, unsent, sent]
        br2.try_ref.return_value = "@e22"
        clock = {"t": 0.0}
        def fake_mono() -> float:
            clock["t"] += 4.0
            return clock["t"]
        with mock.patch.object(bridge.time, "sleep", return_value=None), \
             mock.patch.object(bridge.time, "monotonic", side_effect=fake_mono):
            url2 = bridge._submit_prompt(br2, qid="q2", resume_chat=False, timeout_s=20)
        self.assertEqual(url2, "https://gemini.google.com/app/cafebabe")
        self.assertIn(mock.call("click", "@e22"), br2.run.call_args_list)

        # 3. Cleared composer but Gemini never starts -> clear diagnostic BridgeError.
        br3 = mock.Mock()
        cleared = {"url": "https://gemini.google.com/app", "composer": "",
                   "generating": False, "canSend": False, "dialog": None, "banners": ["Something went wrong"]}
        br3.eval.side_effect = [unsent, cleared]
        clock3 = {"t": 0.0}
        def fake_mono3() -> float:
            clock3["t"] += 30.0
            return clock3["t"]
        with mock.patch.object(bridge.time, "sleep", return_value=None), \
             mock.patch.object(bridge.time, "monotonic", side_effect=fake_mono3):
            with self.assertRaises(bridge.BridgeError) as ctx:
                bridge._submit_prompt(br3, qid="q3", resume_chat=False, timeout_s=10)
        self.assertIn("Prompt cleared from composer", str(ctx.exception))
        self.assertIn("Something went wrong", str(ctx.exception))

        # 4. Usage limit banner -> fails immediately with UsageLimitError.
        br4 = mock.Mock()
        limited = {"url": "https://gemini.google.com/app", "composer": "",
                   "generating": False, "canSend": False, "dialog": None,
                   "banners": ["You've reached your usage limit for today."]}
        br4.eval.side_effect = [unsent, limited]
        with mock.patch.object(bridge.time, "sleep", return_value=None):
            with self.assertRaises(bridge.UsageLimitError):
                bridge._submit_prompt(br4, qid="q4", resume_chat=False, timeout_s=60)

        # 5. Coordinate Send click does not submit -> falls back once to DOM _CLICK_SEND_JS.
        br5 = mock.Mock()
        br5.eval.side_effect = [unsent, unsent, unsent, True, sent]
        br5.try_ref.return_value = "@e22"
        clock5 = {"t": 0.0}
        def fake_mono5() -> float:
            clock5["t"] += 4.0
            return clock5["t"]
        with mock.patch.object(bridge.time, "sleep", return_value=None), \
             mock.patch.object(bridge.time, "monotonic", side_effect=fake_mono5):
            url5 = bridge._submit_prompt(br5, qid="q5", resume_chat=False, timeout_s=40)
        self.assertEqual(url5, "https://gemini.google.com/app/cafebabe")
        br5.activate_composer.assert_called_once()
        self.assertIn(mock.call("click", "@e22"), br5.run.call_args_list)
        self.assertIn(mock.call(bridge._CLICK_SEND_JS), br5.eval.call_args_list)
        self.assertIn('aria-disabled', bridge._SUBMIT_STATE_JS)
        self.assertIn('aria-disabled', bridge._CLICK_SEND_JS)

    def test_selectors_connector_retry_paste_and_size_guard(self) -> None:
        # 1. _find_connector_item matches both menuitem and option roles.
        br = mock.Mock()
        br.run.return_value = '- option "AGY-Gemini" [ref=e12]'
        ref, _ = bridge._find_connector_item(br, "AGY-Gemini", tries=1, delay=0)
        self.assertEqual(ref, "@e12")

        # 2. _type_connector retries when fresh-tab mention menu is initially empty.
        br2 = mock.Mock()
        br2.run.side_effect = [
            "", "", "", "", "",                               # attempt 1: click, Ctrl+A, Backspace, type, snapshot (empty)
            "",                                               # Escape before retry
            "", "", "", "", '- option "AGY-Gemini" [ref=e9]',  # attempt 2 succeeds
        ]
        with mock.patch.object(bridge.time, "sleep", return_value=None):
            ref2, _ = bridge._type_connector(br2, "@e1", "AGY-Gemini", tries=1, delay=0)
        self.assertEqual(ref2, "@e9")

        # 2b. _type_connector preserves non-empty last_seen when a later retry returns empty.
        br2b = mock.Mock()
        br2b.run.side_effect = [
            "", "", "", "", '- option "Google Drive"',  # attempt 1: non-empty unrelated item
            "",                                          # Escape
            "", "", "", "", "",                          # attempt 2: empty
            "",                                          # Escape
            "", "", "", "", "",                          # attempt 3: empty
        ]
        with mock.patch.object(bridge.time, "sleep", return_value=None):
            ref2b, seen2b = bridge._type_connector(br2b, "@e1", "AGY-Gemini", tries=1, delay=0)
        self.assertIsNone(ref2b)
        self.assertEqual(seen2b, ["Google Drive"])

        # 3. _prepare_paste_text is compact and guards > 60KB prompts with a read_file pointer.
        proj = Path(r"C:\ws\demo")
        with mock.patch.object(config, "sandbox_root", return_value=r"C:\ws"), \
             mock.patch.object(config, "to_model_path", return_value="/workspace/demo"):
            small = bridge._prepare_paste_text(proj, "q7", "short", 0)
            self.assertIn("short", small)
            self.assertIn("[q7 | project: /workspace/demo | submit_answer]", small)
            self.assertLess(len(small), 120)
            big = bridge._prepare_paste_text(proj, "q7", "x" * 70_000, 0)
            self.assertLess(len(big.encode("utf-8")), 5_000)
            self.assertIn("questions/q7.md", big)
            self.assertIn("read_file", big)

        # 4. _paste_prompt uses ClipboardEvent paste cleanly and skips fallback when marker lands.
        br3 = mock.Mock()
        br3.eval.side_effect = [True, True]
        bridge._paste_prompt(br3, "line1\nline2\n=== End of question ===")
        self.assertEqual(br3.eval.call_count, 2)
        self.assertNotIn(mock.call("keyboard", "inserttext", mock.ANY), br3.run.call_args_list)

        # 5. _paste_prompt falls back to flattened inserttext when paste/marker check fails.
        br4 = mock.Mock()
        br4.eval.side_effect = [False, False]
        bridge._paste_prompt(br4, "line1\nline2\n=== End of question ===")
        insert_calls = [c for c in br4.run.call_args_list if c.args[:2] == ("keyboard", "inserttext")]
        self.assertGreaterEqual(len(insert_calls), 1)
        self.assertNotIn("\n", insert_calls[0].args[2])

    def test_queue_only_exits_4_when_session_dies(self) -> None:
        from agy_gemini.runtime import inbox

        tmp = Path(tempfile.mkdtemp(prefix="agyg-qo-"))
        try:
            inbox.ensure_state(tmp)
            # Open session that is barely alive (deadline = now + 50s -> alive margin is 45s)
            import time
            now = time.time()
            st = {
                "next": 2,
                "delivered": ["q1"],
                "session": {"id": "sess1", "started": now, "deadline": now + 46, "heartbeat": 0},
            }
            inbox.write_state(tmp, st)
            inbox.write_question(tmp, "q1", "First")
            # Pretend time jumped past deadline on the very first check inside the loop
            calls = {"n": 0}

            def fake_time() -> float:
                calls["n"] += 1
                # Early calls (fresh check) see the session alive; later loop checks see it expired.
                return now if calls["n"] <= 3 else now + 100

            with mock.patch.object(config, "sandbox_root", return_value=None), \
                 mock.patch.object(config, "to_model_path", return_value=str(tmp)), \
                 mock.patch.object(bridge.time, "time", side_effect=fake_time), \
                 mock.patch.object(bridge.time, "sleep", return_value=None):
                rc = bridge.main(["-C", str(tmp), "--queue-only", "--timeout", "120", "Follow up"])
            self.assertEqual(rc, 4)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_resume_chat_retries_url_check_and_reports_landed_url(self) -> None:
        proj = Path(r"C:\ws\demo")
        resume_url = "https://gemini.google.com/app/636cff02437b5c0e"
        br = mock.Mock()
        br.run.side_effect = [
            "",                                    # tab new
            "https://gemini.google.com/app",       # editor readiness check
            "https://gemini.google.com/app",       # first get url (still settling)
            "https://gemini.google.com/app",       # second get url (bounced)
        ]
        with mock.patch.object(bridge, "ensure_browser"), \
             mock.patch.object(bridge, "_pace_new_tab"), \
             mock.patch.object(config, "file_lock", return_value=mock.MagicMock()), \
             mock.patch.object(config, "register_active_tab"), \
             mock.patch.object(bridge, "wait_page_loaded"), \
             mock.patch.object(bridge, "check_account", return_value="owner@example.com"), \
             mock.patch.object(bridge, "_dismiss_apps_promo", return_value=None), \
             mock.patch.object(bridge.time, "sleep") as sleep_mock:
            with self.assertRaises(bridge.BridgeError) as ctx:
                bridge.start_chat(
                    br, proj, "q2", "hi", 0, None,
                    account="owner@example.com", connector="AGY-Gemini",
                    resume_chat=resume_url, persistent_chat=True,
                )
        self.assertIn("https://gemini.google.com/app", str(ctx.exception))
        sleep_mock.assert_called_with(1.5)

        br_ok = mock.Mock()
        br_ok.run.side_effect = [
            "",            # tab new
            resume_url,    # editor readiness check
            "about:blank", # first get url (transient)
            resume_url,    # second get url (settled!)
            "",            # click connector
        ]
        br_ok.eval.side_effect = [True, False]  # busy briefly, then clears cleanly
        br_ok.ref.return_value = "@e1"
        br_ok.poll_state.return_value = {"url": resume_url}
        with mock.patch.object(bridge, "ensure_browser"), \
             mock.patch.object(bridge, "_pace_new_tab"), \
             mock.patch.object(config, "file_lock", return_value=mock.MagicMock()), \
             mock.patch.object(config, "register_active_tab"), \
             mock.patch.object(bridge, "wait_page_loaded"), \
             mock.patch.object(bridge, "check_account", return_value="owner@example.com"), \
             mock.patch.object(bridge, "_dismiss_apps_promo", return_value=None), \
             mock.patch.object(bridge, "_type_connector", return_value=("@e2", [])), \
             mock.patch.object(bridge, "_prepare_paste_text", return_value="prompt"), \
             mock.patch.object(bridge, "_paste_prompt"), \
             mock.patch.object(bridge, "_submit_prompt", return_value=resume_url), \
             mock.patch.object(bridge.time, "sleep", return_value=None):
            url, _ = bridge.start_chat(
                br_ok, proj, "q2", "hi", 0, None,
                account="owner@example.com", connector="AGY-Gemini",
                resume_chat=resume_url, persistent_chat=True,
            )
        self.assertEqual(url, resume_url)

    def test_verification_redirect_stops_before_prompt_submission(self) -> None:
        challenge_url = "https://www.google.com/sorry/index?continue=https://gemini.google.com/app"
        regional_url = "https://www.google.co.in/sorry/index?continue=https://gemini.google.com/app"
        self.assertTrue(bridge._is_google_verification_url(challenge_url))
        self.assertTrue(bridge._is_google_verification_url(regional_url))
        self.assertFalse(bridge._is_google_verification_url("https://gemini.google.com/app"))
        resume_url = "https://gemini.google.com/app/636cff02437b5c0e"
        for resume_chat, reuse_tab in ((None, False), (resume_url, False), (resume_url, True)):
            with self.subTest(resume_chat=resume_chat, reuse_tab=reuse_tab):
                br = mock.Mock()
                br.run.return_value = challenge_url
                with mock.patch.object(bridge, "ensure_browser"), \
                     mock.patch.object(bridge, "_pace_new_tab"), \
                     mock.patch.object(config, "file_lock", return_value=mock.MagicMock()), \
                     mock.patch.object(config, "register_active_tab"), \
                     mock.patch.object(config, "auto_open_verify_enabled", return_value=False), \
                     mock.patch.object(bridge, "check_account") as check_account:
                    with self.assertRaisesRegex(bridge.GoogleVerificationError, "browser open"):
                        bridge.start_chat(
                            br, Path.cwd(), "q2", "hi", 0, None,
                            account="owner@example.com", connector="AGY-Gemini",
                            resume_chat=resume_chat, reuse_tab=reuse_tab,
                        )
                check_account.assert_not_called()
                if not reuse_tab:
                    self.assertIn("/sorry", br.wait_fn.call_args.args[0])

    def test_verification_auto_recovery_opens_visible_and_resumes(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-ver-"))
        try:
            br = mock.Mock()
            br.run.side_effect = [
                "https://www.google.com/sorry/index",  # initial re-check inside lock
                "",  # tab new target_url
                "https://www.google.com/sorry/index",  # first poll still on /sorry
                "https://gemini.google.com/app",  # second poll cleared!
            ]
            br.eval.return_value = True
            with mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch.object(config, "auto_open_verify_enabled", return_value=True), \
                 mock.patch.object(config, "verify_wait_seconds", return_value=30), \
                 mock.patch.object(browser, "running_headless", return_value=True), \
                 mock.patch.object(browser, "stop_browser") as m_stop, \
                 mock.patch.object(browser, "ensure_browser") as m_ensure, \
                 mock.patch.object(bridge.time, "sleep", return_value=None):
                ok = bridge._recover_google_verification(br, "https://gemini.google.com/app")
            self.assertTrue(ok)
            m_stop.assert_called_once()
            m_ensure.assert_called_once_with(visible=True)
            self.assertTrue((tmp / "verify-visible.flag").exists())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_verification_interactive_confirm_keeps_visible_browser_and_handles_reprompt(self) -> None:
        from agy_gemini.mcp import client_proxy

        tmp = Path(tempfile.mkdtemp(prefix="agyg-ver-int-"))
        try:
            br = mock.Mock(target_id="tab-vis")
            br.run.side_effect = [
                "https://www.google.com/sorry/index",  # initial re-check inside lock
                "",  # tab new target_url in visible Chrome
                "https://www.google.com/sorry/index",  # _settle_visible_tab sees /sorry
                "https://www.google.com/sorry/index",  # first Yes clicked too early
                "",  # fresh probe tab new target_url
                "https://www.google.com/sorry/index",  # probe tab still on /sorry
                "",  # close probe tab
                "https://gemini.google.com/app",  # second Yes after completing check
            ]
            br.eval.return_value = True
            running_states = iter([True, False])
            with mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch.object(config, "ACTIVE_TABS_DIR", tmp / "active-tabs"), \
                 mock.patch.object(config, "auto_open_verify_enabled", return_value=True), \
                 mock.patch.object(config, "verify_wait_seconds", return_value=30), \
                 mock.patch.object(config, "headless_browser_enabled", return_value=True), \
                 mock.patch.object(client_proxy, "resolve_bridge", return_value={"sid": "agyg-1", "rpc_url": "http://127.0.0.1:9999"}), \
                 mock.patch.object(client_proxy, "confirm_with_client", side_effect=[True, True]) as m_confirm, \
                 mock.patch.object(bridge, "_log_progress") as m_prog, \
                 mock.patch.object(browser, "cdp_pages", return_value=[]), \
                 mock.patch.object(browser, "running_headless", side_effect=lambda: next(running_states, False)), \
                 mock.patch.object(browser, "stop_browser") as m_stop, \
                 mock.patch.object(browser, "ensure_browser") as m_ensure, \
                 mock.patch.object(config, "register_active_tab") as m_reg:
                ok = bridge._recover_google_verification(
                    br, "https://gemini.google.com/app", project=tmp, session_id="agyg-1", run_owner="123-agyg-1",
                )
            self.assertTrue(ok)
            self.assertEqual(m_confirm.call_count, 2)
            m_prog.assert_not_called()
            # Keeps verified visible Chrome for the active turn; prune_idle_browser() restores headless later.
            m_stop.assert_called_once()
            m_ensure.assert_called_once_with(visible=True)
            m_reg.assert_called_with("123-agyg-1", "tab-vis")
            self.assertTrue((tmp / "verify-visible.flag").exists())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_verification_skips_modal_when_visible_chrome_loads_cleanly(self) -> None:
        from agy_gemini.mcp import client_proxy

        tmp = Path(tempfile.mkdtemp(prefix="agyg-ver-clean-"))
        try:
            br = mock.Mock(target_id="tab-vis")
            br.run.side_effect = [
                "https://www.google.com/sorry/index",  # initial re-check inside lock
                "",  # tab new target_url in visible Chrome
                "https://gemini.google.com/app",  # _settle_visible_tab sees clean Gemini!
            ]
            br.eval.return_value = True
            with mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch.object(config, "ACTIVE_TABS_DIR", tmp / "active-tabs"), \
                 mock.patch.object(config, "auto_open_verify_enabled", return_value=True), \
                 mock.patch.object(config, "verify_wait_seconds", return_value=30), \
                 mock.patch.object(client_proxy, "resolve_bridge", return_value={"sid": "agyg-1", "rpc_url": "http://127.0.0.1:9999"}), \
                 mock.patch.object(client_proxy, "confirm_with_client") as m_confirm, \
                 mock.patch.object(browser, "running_headless", return_value=True), \
                 mock.patch.object(browser, "stop_browser") as m_stop, \
                 mock.patch.object(browser, "ensure_browser") as m_ensure, \
                 mock.patch.object(config, "register_active_tab") as m_reg:
                ok = bridge._recover_google_verification(
                    br, "https://gemini.google.com/app", project=tmp, session_id="agyg-1", run_owner="123-agyg-1",
                )
            self.assertTrue(ok)
            m_confirm.assert_not_called()
            m_stop.assert_called_once()
            m_ensure.assert_called_once_with(visible=True)
            m_reg.assert_called_once_with("123-agyg-1", "tab-vis")
            self.assertTrue((tmp / "verify-visible.flag").exists())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_verification_reports_closed_chrome_without_retry_and_clears_stale_pid(self) -> None:
        from agy_gemini.mcp import client_proxy

        tmp = Path(tempfile.mkdtemp(prefix="agyg-ver-closed-"))
        try:
            pid_file = tmp / "browser.pid"
            pid_file.write_text("999999", encoding="utf-8")
            br = mock.Mock(target_id="tab-vis")
            br.run.side_effect = [
                "https://www.google.com/sorry/index",  # initial re-check inside lock
                "",  # tab new target_url in visible Chrome
                "https://www.google.com/sorry/index",  # _settle_visible_tab sees /sorry
                "",  # Chrome closed before user clicked Yes
            ]
            br.eval.return_value = False
            running_states = iter([True, None, None])
            with mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch.object(config, "BROWSER_PID", pid_file), \
                 mock.patch.object(config, "ACTIVE_TABS_DIR", tmp / "active-tabs"), \
                 mock.patch.object(config, "auto_open_verify_enabled", return_value=True), \
                 mock.patch.object(config, "verify_wait_seconds", return_value=30), \
                 mock.patch.object(config, "headless_browser_enabled", return_value=True), \
                 mock.patch.object(client_proxy, "resolve_bridge", return_value={"sid": "agyg-1", "rpc_url": "http://127.0.0.1:9999"}), \
                 mock.patch.object(client_proxy, "confirm_with_client", return_value=True) as m_confirm, \
                 mock.patch.object(browser, "running_headless", side_effect=lambda: next(running_states, None)), \
                 mock.patch.object(browser.winplat, "pid_alive", return_value=False), \
                 mock.patch.object(browser, "stop_browser"), \
                 mock.patch.object(browser, "ensure_browser"), \
                 mock.patch.object(config, "register_active_tab"):
                with self.assertRaisesRegex(bridge.GoogleVerificationError, "closed or disconnected"):
                    bridge._recover_google_verification(
                        br, "https://gemini.google.com/app", project=tmp, session_id="agyg-1", run_owner="123-agyg-1",
                    )
            self.assertEqual(m_confirm.call_count, 1)
            self.assertFalse((tmp / "verify-visible.flag").exists())
            self.assertFalse(pid_file.exists())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_check_verification_state_waits_for_loading_and_probes_tabs(self) -> None:
        # 1. Waits briefly when tab already navigated to Gemini and editor is still mounting.
        br = mock.Mock(target_id="t1")
        br.run.return_value = "https://gemini.google.com/app"
        br.eval.side_effect = [False, True]
        with mock.patch.object(bridge.time, "sleep", return_value=None):
            status = bridge._check_verification_state(br, "https://gemini.google.com/app", wait_s=5.0)
        self.assertEqual(status, "ready")

        # 2. Finds and attaches to another open Gemini tab where user completed verification.
        br2 = mock.Mock(target_id="t-sorry")
        br2.run.side_effect = [
            "https://www.google.com/sorry/index",  # original tab still on /sorry
            "https://gemini.google.com/app",       # attached tab url check
        ]
        br2.eval.return_value = True
        br2.attach_target.return_value = True
        pages = [
            {"id": "t-sorry", "url": "https://www.google.com/sorry/index"},
            {"id": "t-ready", "url": "https://gemini.google.com/app"},
        ]
        with mock.patch.object(browser, "cdp_pages", return_value=pages), \
             mock.patch.object(config, "register_active_tab") as m_reg:
            status2 = bridge._check_verification_state(
                br2, "https://gemini.google.com/app", wait_s=2.0, run_owner="run-1",
            )
        self.assertEqual(status2, "ready")
        br2.attach_target.assert_called_once_with("t-ready")
        m_reg.assert_called_once_with("run-1", "t-ready")

        # 3. Fresh probe tab succeeds -> registers new tab and closes the old /sorry tab.
        br3 = mock.Mock(target_id="t-sorry")

        def _fake_run(*args, **kwargs):
            if args[:2] == ("tab", "new"):
                br3.target_id = "t-fresh"
                return ""
            return "https://www.google.com/sorry/index" if br3.target_id == "t-sorry" else "https://gemini.google.com/app"

        br3.run.side_effect = _fake_run
        br3.eval.return_value = True
        with mock.patch.object(browser, "cdp_pages", return_value=[]), \
             mock.patch.object(browser, "close_cdp_target") as m_close, \
             mock.patch.object(config, "register_active_tab") as m_reg3:
            status3 = bridge._check_verification_state(
                br3, "https://gemini.google.com/app", wait_s=2.0, run_owner="run-1",
            )
        self.assertEqual(status3, "ready")
        m_reg3.assert_called_once_with("run-1", "t-fresh")
        m_close.assert_called_once_with("t-sorry")

    def test_verification_interactive_skips_headless_restart_when_other_run_active(self) -> None:
        from agy_gemini.mcp import client_proxy

        tmp = Path(tempfile.mkdtemp(prefix="agyg-ver-busy-"))
        try:
            br = mock.Mock(target_id="tab-vis")
            br.run.side_effect = [
                "https://www.google.com/sorry/index",  # initial re-check inside lock
            ]
            br.eval.return_value = False
            with mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch.object(config, "ACTIVE_TABS_DIR", tmp / "active-tabs"), \
                 mock.patch.object(config, "auto_open_verify_enabled", return_value=True), \
                 mock.patch.object(config, "verify_wait_seconds", return_value=30), \
                 mock.patch.object(config, "headless_browser_enabled", return_value=True), \
                 mock.patch.object(client_proxy, "resolve_bridge", return_value={"sid": "agyg-1", "rpc_url": "http://127.0.0.1:9999"}), \
                 mock.patch.object(client_proxy, "confirm_with_client") as m_confirm, \
                 mock.patch.object(browser, "running_headless", return_value=True), \
                 mock.patch.object(browser, "stop_browser") as m_stop, \
                 mock.patch.object(browser, "ensure_browser") as m_ensure, \
                 mock.patch.object(bridge.runner, "active_runs", return_value={"123-agyg-1": str(tmp), "456-agyg-2": str(tmp)}):
                with self.assertRaises(bridge.GoogleVerificationError):
                    bridge._recover_google_verification(
                        br, "https://gemini.google.com/app", project=tmp, session_id="agyg-1", run_owner="123-agyg-1",
                    )
            m_stop.assert_not_called()
            m_ensure.assert_not_called()
            m_confirm.assert_not_called()

            # Held browser-probe.lock (BlockingIOError) also raises GoogleVerificationError cleanly.
            br_lock = mock.Mock(target_id="tab-vis")
            br_lock.run.side_effect = ["https://www.google.com/sorry/index"]
            br_lock.eval.return_value = False
            orig_lock = config.file_lock

            def _busy_probe(path, *a, **kw):
                if Path(path).name == "browser-probe.lock":
                    raise BlockingIOError("probe held")
                return orig_lock(path, *a, **kw)

            with mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch.object(config, "ACTIVE_TABS_DIR", tmp / "active-tabs"), \
                 mock.patch.object(config, "auto_open_verify_enabled", return_value=True), \
                 mock.patch.object(config, "verify_wait_seconds", return_value=30), \
                 mock.patch.object(config, "headless_browser_enabled", return_value=True), \
                 mock.patch.object(config, "file_lock", side_effect=_busy_probe), \
                 mock.patch.object(client_proxy, "resolve_bridge", return_value={"sid": "agyg-1", "rpc_url": "http://127.0.0.1:9999"}), \
                 mock.patch.object(client_proxy, "confirm_with_client") as m_confirm2, \
                 mock.patch.object(browser, "running_headless", return_value=True), \
                 mock.patch.object(browser, "stop_browser") as m_stop2, \
                 mock.patch.object(browser, "ensure_browser") as m_ensure2, \
                 mock.patch.object(bridge.runner, "active_runs", return_value={"123-agyg-1": str(tmp)}):
                with self.assertRaises(bridge.GoogleVerificationError):
                    bridge._recover_google_verification(
                        br_lock, "https://gemini.google.com/app", project=tmp, session_id="agyg-1", run_owner="123-agyg-1",
                    )
            m_stop2.assert_not_called()
            m_ensure2.assert_not_called()
            m_confirm2.assert_not_called()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_verification_interactive_modal_timeout_does_not_double_wait(self) -> None:
        from agy_gemini.mcp import client_proxy

        tmp = Path(tempfile.mkdtemp(prefix="agyg-ver-to-"))
        try:
            br = mock.Mock(target_id="tab-vis")
            br.run.side_effect = [
                "https://www.google.com/sorry/index",  # initial re-check inside lock
                "",  # tab new target_url in visible Chrome
                "https://www.google.com/sorry/index",  # _settle_visible_tab sees /sorry
                "https://www.google.com/sorry/index",  # single post-timeout check
            ]
            br.eval.return_value = False
            with mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch.object(config, "ACTIVE_TABS_DIR", tmp / "active-tabs"), \
                 mock.patch.object(config, "auto_open_verify_enabled", return_value=True), \
                 mock.patch.object(config, "verify_wait_seconds", return_value=180), \
                 mock.patch.object(config, "headless_browser_enabled", return_value=False), \
                 mock.patch.object(client_proxy, "resolve_bridge", return_value={"sid": "agyg-1", "rpc_url": "http://127.0.0.1:9999"}), \
                 mock.patch.object(client_proxy, "confirm_with_client", return_value=None) as m_confirm, \
                 mock.patch.object(browser, "running_headless", return_value=False), \
                 mock.patch.object(browser, "cdp_pages", return_value=[]), \
                 mock.patch.object(bridge.time, "sleep") as m_sleep:
                ok = bridge._recover_google_verification(
                    br, "https://gemini.google.com/app", project=tmp, session_id="agyg-1", run_owner="123-agyg-1",
                )
            self.assertFalse(ok)
            m_confirm.assert_called_once()
            # Must not enter the secondary 180s polling loop (1.5s sleeps)
            for call in m_sleep.call_args_list:
                self.assertNotEqual(call.args, (1.5,))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_verification_interactive_decline_and_session_cancel_raise(self) -> None:
        from agy_gemini.mcp import client_proxy

        for effect in (False, client_proxy.SessionCancelledError("cancelled")):
            with self.subTest(effect=effect):
                tmp = Path(tempfile.mkdtemp(prefix="agyg-ver-no-"))
                try:
                    br = mock.Mock(target_id="tab-vis")
                    br.run.side_effect = [
                        "https://www.google.com/sorry/index",  # initial re-check inside lock
                        "",  # tab new target_url in visible Chrome
                        "https://www.google.com/sorry/index",  # _settle_visible_tab sees /sorry
                    ]
                    br.eval.return_value = False
                    running_states = iter([True, False, None])
                    confirm_kw = {"side_effect": effect} if isinstance(effect, BaseException) else {"return_value": effect}
                    with mock.patch.object(config, "CACHE_DIR", tmp), \
                         mock.patch.object(config, "ACTIVE_TABS_DIR", tmp / "active-tabs"), \
                         mock.patch.object(config, "auto_open_verify_enabled", return_value=True), \
                         mock.patch.object(config, "verify_wait_seconds", return_value=30), \
                         mock.patch.object(config, "headless_browser_enabled", return_value=True), \
                         mock.patch.object(client_proxy, "resolve_bridge", return_value={"sid": "agyg-1", "rpc_url": "http://127.0.0.1:9999"}), \
                         mock.patch.object(client_proxy, "confirm_with_client", **confirm_kw), \
                         mock.patch.object(browser, "running_headless", side_effect=lambda states=running_states: next(states, None)), \
                         mock.patch.object(browser, "stop_browser") as m_stop, \
                         mock.patch.object(browser, "ensure_browser") as m_ensure, \
                         mock.patch.object(config, "register_active_tab"), \
                         mock.patch.object(bridge.runner, "active_runs", return_value={"123-agyg-1": str(tmp)}):
                        with self.assertRaisesRegex(bridge.GoogleVerificationError, "cancelled"):
                            bridge._recover_google_verification(
                                br, "https://gemini.google.com/app", project=tmp, session_id="agyg-1", run_owner="123-agyg-1",
                            )
                    self.assertEqual(m_stop.call_count, 2)
                    m_ensure.assert_called_once_with(visible=True)
                    self.assertFalse((tmp / "verify-visible.flag").exists())
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)

    def test_restore_headless_guards_flag_direct_tabs_probe_lock_and_stop_failure(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-ver-guard-"))
        try:
            br = mock.Mock()
            br.target_id = "tab-1"
            flag = tmp / "verify-visible.flag"
            with mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch.object(config, "ACTIVE_TABS_DIR", tmp / "active-tabs"), \
                 mock.patch.object(config, "headless_browser_enabled", return_value=True), \
                 mock.patch.object(bridge.runner, "active_runs", return_value={}), \
                 mock.patch.object(browser, "running_headless", return_value=False), \
                 mock.patch.object(browser, "stop_browser") as m_stop, \
                 mock.patch.object(browser, "ensure_browser") as m_ensure:
                # 1. Without verify-visible.flag (operator-opened visible Chrome), do not stop Chrome.
                self.assertFalse(bridge._restore_headless_if_safe(br, "https://gemini.google.com/app", run_owner="run-1"))
                m_stop.assert_not_called()

                flag.write_text("1.0\n", encoding="utf-8")

                # 2. Direct bridge turn with an active tab blocks restoration.
                with mock.patch.object(config, "active_tab_targets", return_value={"target-other"}):
                    self.assertFalse(bridge._restore_headless_if_safe(br, "https://gemini.google.com/app", run_owner="run-1"))
                m_stop.assert_not_called()
                self.assertTrue(flag.exists())

                # 3. Busy browser-probe.lock defers restoration cleanly.
                with config.file_lock(tmp / "browser-probe.lock"):
                    self.assertFalse(bridge._restore_headless_if_safe(br, "https://gemini.google.com/app", run_owner="run-1"))
                m_stop.assert_not_called()
                self.assertTrue(flag.exists())

                # 4. If stop_browser leaves Chrome running, preserve flag, reattach tab, and report incomplete.
                self.assertFalse(bridge._restore_headless_if_safe(br, "https://gemini.google.com/app", run_owner="run-1"))
                m_stop.assert_called_once()
                m_ensure.assert_not_called()
                br.attach_target.assert_called_once_with("tab-1")
                self.assertTrue(flag.exists())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_verification_without_session_id_does_not_delegate_to_unrelated_acp_bridge(self) -> None:
        from agy_gemini.mcp import client_proxy

        tmp = Path(tempfile.mkdtemp(prefix="agyg-ver-nosid-"))
        try:
            br = mock.Mock()
            br.run.return_value = "https://gemini.google.com/app"
            br.eval.return_value = True
            with mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch.object(config, "auto_open_verify_enabled", return_value=True), \
                 mock.patch.object(config, "verify_wait_seconds", return_value=1), \
                 mock.patch.object(client_proxy, "resolve_bridge") as m_resolve, \
                 mock.patch.object(client_proxy, "confirm_with_client") as m_confirm:
                ok = bridge._recover_google_verification(
                    br, "https://gemini.google.com/app", project=tmp, session_id="", run_owner="pid-1",
                )
            self.assertTrue(ok)
            m_resolve.assert_not_called()
            m_confirm.assert_not_called()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_recent_mcp_activity_detects_active_tools(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-act-"))
        try:
            act = tmp / "activity.jsonl"
            self.assertFalse(bridge._recent_mcp_activity(act, 1000.0))
            act.write_text('{"id": 1}\n', encoding="utf-8")
            mtime = act.stat().st_mtime
            self.assertTrue(bridge._recent_mcp_activity(act, mtime + 5.0, window_s=30.0))
            self.assertFalse(bridge._recent_mcp_activity(act, mtime + 45.0, window_s=30.0))

            # Per-session isolation: activity on s2 does not keep s1 alive
            ts_s2 = config.activity_ts_path("agyg-s2", act)
            assert ts_s2 is not None
            ts_s2.parent.mkdir(parents=True, exist_ok=True)
            ts_s2.write_text("1.0\n", encoding="utf-8")
            s2_mtime = ts_s2.stat().st_mtime
            self.assertTrue(bridge._recent_mcp_activity(act, s2_mtime + 5.0, window_s=30.0, sid="agyg-s2"))
            self.assertFalse(bridge._recent_mcp_activity(act, s2_mtime + 5.0, window_s=30.0, sid="agyg-s1"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_pace_new_tab_enforces_cooldown(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-pace-"))
        try:
            sleeps: list[float] = []
            with mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch.object(config, "new_tab_cooldown", return_value=2.0), \
                 mock.patch.object(bridge.time, "sleep", side_effect=sleeps.append):
                bridge._pace_new_tab()
                bridge._pace_new_tab()
            self.assertEqual(len(sleeps), 1)
            self.assertGreater(sleeps[0], 0.0)
            self.assertLessEqual(sleeps[0], 2.0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_extract_attached_images_finds_existing_only(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-img-"))
        try:
            img = tmp / "shot.png"
            img.write_bytes(b"\x89PNG\r\n")
            img2 = tmp / "uri shot.webp"
            img2.write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
            missing = tmp / "gone.png"
            q = (
                f'Please inspect\n[Attached image "shot.png" is saved at: {img}]\n'
                f'(attached: {img2.as_uri()})\n'
                f'(see {img2.as_uri()})\n'
                f'[Attached image "gone.png" is saved at: {missing}]\n'
            )
            found = bridge._extract_attached_images(q)
            self.assertEqual(found, [str(img.resolve()), str(img2.resolve())])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_poll_until_done_captures_missing_url_and_escapes_off_chat_deadlock(self) -> None:
        import argparse
        import time
        from agy_gemini.runtime import inbox

        tmp = Path(tempfile.mkdtemp(prefix="agyg-poll-"))
        try:
            inbox.ensure_state(tmp)
            st = {"next": 2, "delivered": ["q1"], "sessions": {"q1": {"id": "s1", "started": 1.0, "deadline": 1.0, "chat": "https://gemini.google.com/app"}}}
            inbox.write_state(tmp, st)
            inbox.write_answer(tmp, "q1", "fast answer\n")

            args = argparse.Namespace(timeout=30, queue_only=False, model="", window=0, resume_chat=None, persistent_chat=True)
            br = mock.Mock()
            br.target_id = "T1"
            br.run.return_value = "https://gemini.google.com/app/abcdef123456"
            with mock.patch.object(browser, "record_session_tab") as m_rec, \
                 mock.patch.object(config, "keep_session_tab_enabled", return_value=True):
                code = bridge._poll_until_done(tmp, "q1", "hi", args, br, False, "r1", "r1", time.time(), {})
            self.assertEqual(code, 0)
            self.assertEqual(inbox.read_state(tmp)["sessions"]["q1"]["chat"], "https://gemini.google.com/app/abcdef123456")
            m_rec.assert_called_once_with("https://gemini.google.com/app/abcdef123456", "T1")

            # Off-chat / empty-URL deadlock escape: 6 polls with empty URL raises BridgeError instead of hanging
            st2 = {"next": 3, "delivered": ["q2"], "sessions": {"q2": {"id": "s2", "started": 1.0, "deadline": 1.0, "chat": "https://gemini.google.com/app"}}}
            inbox.write_state(tmp, st2)
            br2 = mock.Mock()
            br2.poll_state.return_value = {"url": "", "allowed": "", "generating": False, "thought": "", "reply": "", "banners": []}
            clock = [100.0]
            def fake_time() -> float:
                clock[0] += 12.0
                return clock[0]
            with mock.patch.object(bridge.time, "time", side_effect=fake_time), \
                 mock.patch.object(bridge.time, "sleep", return_value=None), \
                 mock.patch.object(bridge, "_recent_mcp_activity", return_value=False):
                args2 = argparse.Namespace(timeout=900, queue_only=False, model="", window=0, resume_chat=None, persistent_chat=True)
                with self.assertRaises(bridge.BridgeError) as cm:
                    bridge._poll_until_done(tmp, "q2", "hi", args2, br2, False, "r2", "r2", 100.0, {})
            self.assertIn("Lost contact", str(cm.exception))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_warm_tab_retries_fresh_under_persistent_chat_except_deterministic_errors(self) -> None:
        import argparse

        proj = Path(r"C:\ws\demo")
        args = argparse.Namespace(
            resume_chat=None, account="owner@example.com", window=0, model="deep",
            task=False, persistent_chat=True,
        )
        warm_br = mock.Mock(target_id="W1")
        warm_br.attach_target.return_value = True
        fresh_br = mock.Mock(target_id="F1")
        with mock.patch.object(bridge, "claim_warm_tab", return_value=True), \
             mock.patch.object(browser, "claimed_warm_target_id", return_value="W1"), \
             mock.patch.object(bridge, "Browser", side_effect=[warm_br, fresh_br]), \
             mock.patch.object(bridge, "release_warm_tab") as m_rel, \
             mock.patch.object(bridge, "_record_chat_url"), \
             mock.patch.object(browser, "record_session_tab"), \
             mock.patch.object(bridge, "start_chat", side_effect=[
                 bridge.BridgeError("Prompt stayed in composer"),
                 ("https://gemini.google.com/app/deadbeef1234", {}),
             ]) as m_start:
            br_out, used_warm, _ = bridge._open_or_reuse_chat(proj, "q9", "hi", args, "owner1", "s1")
        self.assertIs(br_out, fresh_br)
        self.assertFalse(used_warm)
        m_rel.assert_called_once_with(owner="owner1", discard=True)
        self.assertEqual(m_start.call_count, 2)

        # Deterministic errors (e.g. PlanError) do NOT retry on a fresh tab.
        warm_br2 = mock.Mock(target_id="W2")
        warm_br2.attach_target.return_value = True
        with mock.patch.object(bridge, "claim_warm_tab", return_value=True), \
             mock.patch.object(browser, "claimed_warm_target_id", return_value="W2"), \
             mock.patch.object(bridge, "Browser", return_value=warm_br2), \
             mock.patch.object(bridge, "release_warm_tab") as m_rel2, \
             mock.patch.object(bridge, "start_chat", side_effect=bridge.PlanError("upgrade")) as m_start2:
            with self.assertRaises(bridge.PlanError):
                bridge._open_or_reuse_chat(proj, "q10", "hi", args, "owner2", "s2")
        m_rel2.assert_called_once_with(owner="owner2", discard=True)
        self.assertEqual(m_start2.call_count, 1)

    def test_stop_chat_tabs_and_active_tab_eviction_guard(self) -> None:
        pages = [
            {"id": "T1", "url": "https://gemini.google.com/app/aaaa1111bbbb"},
            {"id": "T2", "url": "https://gemini.google.com/app/cccc2222dddd"},
        ]
        with mock.patch.object(browser, "cdp_up", return_value=True), \
             mock.patch.object(browser, "cdp_pages", return_value=pages), \
             mock.patch.object(browser, "stop_generation_on_target", return_value=True) as m_stop:
            self.assertEqual(browser.stop_chat_tabs("https://gemini.google.com/app/cccc2222dddd"), 1)
        m_stop.assert_called_once_with("T2")

        # stop_generation_on_target clicks Stop and polls until _IS_GENERATING_JS clears
        eval_returns = [True, True, False]
        fake_sess = mock.Mock()
        fake_sess.eval.side_effect = lambda *_a, **_kw: eval_returns.pop(0) if eval_returns else False
        with mock.patch.object(browser, "cdp_up", return_value=True), \
             mock.patch.object(browser.cdp, "find_target_ws", return_value="ws://127.0.0.1/t1"), \
             mock.patch.object(browser.cdp, "CDPSession", return_value=fake_sess), \
             mock.patch.object(browser.time, "sleep"):
            self.assertTrue(browser.stop_generation_on_target("T1", settle_timeout=1.0))
        self.assertEqual(fake_sess.eval.call_count, 3)

        # Abort event short-circuits stop_generation_on_target before touching CDP
        import threading
        aborted = threading.Event()
        aborted.set()
        with mock.patch.object(browser, "cdp_up") as m_cdp_up:
            self.assertFalse(browser.stop_generation_on_target("T1", abort=aborted))
            m_cdp_up.assert_not_called()

    def test_resume_chat_stop_if_busy_clicks_stop_instead_of_waiting_30s(self) -> None:
        br = mock.Mock(target_id="T-BUSY")
        br.run.return_value = "https://gemini.google.com/app/aaaa1111bbbb"
        seen_evals: list[str] = []
        # Includes None (transient CDPError) before False to verify None does not break early
        gen_checks = [True, None, False]

        def _fake_eval(expr: str, **_kw):
            seen_evals.append(expr)
            if expr == browser._IS_GENERATING_JS:
                return gen_checks.pop(0) if gen_checks else False
            if expr == browser._STOP_GENERATION_JS:
                return True
            return None

        br.eval.side_effect = _fake_eval
        br.ref.return_value = "@box"
        br.poll_state.return_value = {"url": "https://gemini.google.com/app/aaaa1111bbbb"}
        with mock.patch.object(bridge, "check_account", return_value="u@example.com"), \
             mock.patch.object(bridge, "_dismiss_apps_promo", return_value=None), \
             mock.patch.object(bridge, "_type_connector", return_value=("@conn", [])), \
             mock.patch.object(bridge, "_paste_prompt"), \
             mock.patch.object(bridge, "_prepare_paste_text", return_value="Steered prompt"), \
             mock.patch.object(bridge, "_extract_attached_images", return_value=[]), \
             mock.patch.object(bridge, "_submit_prompt", return_value="https://gemini.google.com/app/aaaa1111bbbb"), \
             mock.patch.object(bridge.time, "sleep"):
            url, _ = bridge._start_chat_in_tab(
                br, Path("."), "q2", "Steered prompt", 0, None,
                task=False, account="u@example.com", connector="AGY-Gemini",
                target_url="https://gemini.google.com/app/aaaa1111bbbb",
                reuse_tab=True, resume_chat="https://gemini.google.com/app/aaaa1111bbbb",
                persistent_chat=True, stop_if_busy=True,
            )
        self.assertEqual(url, "https://gemini.google.com/app/aaaa1111bbbb")
        self.assertIn(browser._STOP_GENERATION_JS, seen_evals)
        self.assertEqual(seen_evals.count(browser._IS_GENERATING_JS), 3)

        # ChatBusyError on reused_open tab must NOT spawn a duplicate tab retry
        ns = mock.Mock(
            resume_chat="https://gemini.google.com/app/aaaa1111bbbb",
            window=0, model=None, mode="chat", task=False, account="u@example.com",
            persistent_chat=True, session_id="agyg-1", thought_level=None, stop_if_busy=True,
        )
        fake_br = mock.Mock(target_id="T-BUSY")
        fake_br.attach_target.return_value = True
        with mock.patch.object(bridge, "Browser", return_value=fake_br), \
             mock.patch.object(browser, "find_open_chat_target", return_value="T-BUSY"), \
             mock.patch.object(bridge, "start_chat", side_effect=bridge.ChatBusyError("still responding")) as m_sc:
            with self.assertRaises(bridge.ChatBusyError):
                bridge._open_or_reuse_chat(Path("."), "q3", "Steer", ns, "owner1", None)
        self.assertEqual(m_sc.call_count, 1)
        self.assertIs(m_sc.call_args.kwargs.get("stop_if_busy"), True)

        with tempfile.TemporaryDirectory(prefix="agyg-evict-") as td:
            tmp = Path(td)
            with mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch.object(config, "SESSION_TABS_FILE", tmp / "session-tabs.json"), \
                 mock.patch.object(config, "ACTIVE_TABS_DIR", tmp / "active-tabs"):
                for i in range(5):
                    config.register_active_tab(f"run-{i}", f"TID-{i}")
                closed: list[str] = []
                with mock.patch.object(browser, "close_cdp_target", side_effect=lambda tid: closed.append(tid) or True):
                    for i in range(6):
                        browser.record_session_tab(f"https://gemini.google.com/app/{i:012x}", f"TID-{i}")
                for i in range(5):
                    self.assertNotIn(f"TID-{i}", closed)

    def test_start_chat_releases_browser_probe_lock_before_in_tab_setup(self) -> None:
        lock_held = {"value": False}
        seen_lock_in_tab = {"value": None}

        class _FakeLock:
            def __enter__(self):
                lock_held["value"] = True
                return self

            def __exit__(self, *a):
                lock_held["value"] = False

        def _fake_in_tab(*args, **kwargs):
            seen_lock_in_tab["value"] = lock_held["value"]
            return ("https://gemini.google.com/app/abcd1234", "")

        br = mock.Mock(target_id="T-NEW")
        br.run.return_value = ""
        with mock.patch.object(config, "file_lock", return_value=_FakeLock()), \
             mock.patch.object(config, "register_active_tab"), \
             mock.patch.object(bridge, "ensure_browser"), \
             mock.patch.object(bridge, "_pace_new_tab"), \
             mock.patch.object(bridge, "_start_chat_in_tab", side_effect=_fake_in_tab):
            url, _ = bridge.start_chat(br, Path.cwd(), "q1", "hi", 0, None)
        self.assertEqual(url, "https://gemini.google.com/app/abcd1234")
        self.assertFalse(seen_lock_in_tab["value"])

    def test_poll_until_done_survives_lost_tab_and_ignores_stale_resumed_reply(self) -> None:
        # 1. Survives lost tab when MCP activity is still fresh and answer lands shortly after.
        with tempfile.TemporaryDirectory(prefix="agyg-losttab-") as td:
            tmp = Path(td)
            inbox.write_state(tmp, {"delivered": ["q1"], "sessions": []})
            br = mock.Mock()
            br.run.return_value = ""
            br.poll_state.return_value = {"url": "", "busy": False, "no_tools": False, "thought": "", "reply": ""}
            args = SimpleNamespace(
                timeout=10, window=0, model=None, task=None, account=None, queue_only=False,
                resume_chat="https://gemini.google.com/app/1234567890ab", persistent_chat=True, session_id="sid1",
            )

            def _deliver_late() -> None:
                time.sleep(0.2)
                inbox.write_answer(tmp, "q1", "late answer after tab eviction")

            t = threading.Thread(target=_deliver_late, daemon=True)
            t.start()
            with mock.patch.object(bridge, "_recent_mcp_activity", return_value=True):
                rc = bridge._poll_until_done(tmp, "q1", "hello", args, br, False, "own1", "s1", time.time(), {})
            t.join(timeout=2.0)
            self.assertEqual(rc, 0)

        # 2. Resumed turn ignores previous turn's reply/thought until DOM replyCount grows.
        with tempfile.TemporaryDirectory(prefix="agyg-resumed-") as td:
            tmp = Path(td)
            chat_url = "https://gemini.google.com/app/abcdef123456"
            qdir = inbox.state_dir(tmp) / "questions"
            qdir.mkdir(parents=True, exist_ok=True)
            (qdir / "q2.md").write_text("follow up", encoding="utf-8")
            with inbox.lock(tmp):
                inbox.write_state(tmp, {
                    "delivered": ["q2"],
                    "session": {"id": "s1", "chat": chat_url, "started": time.time(), "hb": time.time()},
                })
            br2 = mock.Mock(target_id="T1")
            polls = [{
                "url": chat_url, "allowed": "", "generating": True, "thought": "old thought changed",
                "reply": "Submitted the full analysis of q1 " + "x" * 140,
                "thoughtCount": 1, "replyCount": 1, "banners": [],
            }]
            progress_lines: list[str] = []

            def _poll():
                if polls:
                    return polls.pop(0)
                inbox.submit_answer(tmp, "q2", "clean answer for q2")
                return {"url": chat_url, "allowed": "", "generating": False, "thought": "", "reply": "",
                        "thoughtCount": 2, "replyCount": 2, "banners": []}

            br2.poll_state.side_effect = _poll
            args2 = SimpleNamespace(queue_only=False, timeout=30.0, window=0.0, session_id="agyg-res1", persistent_chat=True, model="deep", account="")
            prev = {"url": chat_url, "thought": "old thought", "reply": "Submitted the full analysis of q1", "thoughtCount": 1, "replyCount": 1}
            t_now = [1000.0]

            def _fake_sleep(_s):
                t_now[0] += 4.0

            with mock.patch.object(bridge, "_log_progress", side_effect=progress_lines.append), \
                 mock.patch.object(bridge.time, "time", side_effect=lambda: t_now[0]), \
                 mock.patch.object(bridge.time, "sleep", side_effect=_fake_sleep):
                code = bridge._poll_until_done(tmp, "q2", "follow up", args2, br2, False, "own1", "s1", t_now[0], prev)
            self.assertEqual(code, 0)
            self.assertEqual(progress_lines, [])

    def test_select_mode_update_cache_false_and_resume_skips_cache_write(self) -> None:
        proj = Path(r"C:\ws\demo")
        fake_br = mock.Mock(target_id="T1")
        resume_url = "https://gemini.google.com/app/deadbeef12345678"
        fake_br.run.return_value = resume_url
        fake_br.eval.return_value = False
        fake_br.ref.return_value = "@box"
        fake_br.poll_state.return_value = {"url": resume_url}
        with mock.patch.object(bridge, "_wait_for_gemini_editor"), \
             mock.patch.object(bridge, "check_account", return_value="me@example.com"), \
             mock.patch.object(bridge, "_dismiss_apps_promo", return_value=None), \
             mock.patch.object(bridge, "_resolve_mode_target", return_value=("Auto", None)), \
             mock.patch.object(bridge, "_select_mode", return_value=(True, "Auto", False)) as m_sel, \
             mock.patch.object(bridge, "_type_connector", return_value=("@conn", [])), \
             mock.patch.object(bridge, "_paste_prompt"), \
             mock.patch.object(bridge, "_prepare_paste_text", return_value="hi"), \
             mock.patch.object(bridge, "_extract_attached_images", return_value=[]), \
             mock.patch.object(bridge, "_submit_prompt", return_value=resume_url):
            bridge._start_chat_in_tab(
                fake_br, proj, "q1", "hi", 0, "auto",
                account="me@example.com", resume_chat=resume_url,
            )
            self.assertIs(m_sel.call_args.kwargs.get("update_cache"), False)
            bridge._start_chat_in_tab(
                fake_br, proj, "q2", "hi", 0, "auto",
                account="me@example.com", resume_chat=None,
            )
            self.assertIs(m_sel.call_args.kwargs.get("update_cache"), True)

        br_menu = mock.Mock()
        snaps = iter([
            'button "Open mode picker, currently Gemini Fast" [ref=e1]',
            'menuitemradio "Everyday help Fast" [ref=e2]',
        ])

        def fake_run(cmd: str, *_args, **_kwargs) -> str:
            if cmd == "snapshot":
                return next(snaps)
            if cmd == "find":
                raise RuntimeError("not found")
            return ""

        br_menu.run.side_effect = fake_run
        br_menu.eval.return_value = [{"label": "Everyday help", "sublabel": "Fast", "locked": False}]
        with mock.patch.object(bridge, "_remember_picker_catalog") as m_rem:
            ok, cur, upg = bridge._select_mode(
                br_menu, "Auto", account="me@example.com", model_id="auto", update_cache=False,
            )
        self.assertFalse(ok)
        self.assertFalse(upg)
        self.assertEqual(cur, "Gemini Fast")
        m_rem.assert_not_called()

    def test_resume_submit_rejects_empty_composer_without_new_user_query(self) -> None:
        self.assertIn("userQueryCount", bridge._SUBMIT_STATE_JS)
        chat_url = "https://gemini.google.com/app/deadbeef12345678"
        before = {"url": chat_url, "composer": "@connector [q2] hi",
                  "generating": False, "canSend": True, "userQueryCount": 1, "dialog": None, "banners": []}
        cleared_no_turn = {"url": chat_url, "composer": "",
                           "generating": False, "canSend": False, "userQueryCount": 1, "dialog": None, "banners": []}
        eval_failed = {"url": "", "composer": "", "generating": False, "canSend": False,
                       "userQueryCount": None, "dialog": None, "banners": []}
        added_turn = {"url": chat_url, "composer": "",
                      "generating": False, "canSend": False, "userQueryCount": 2, "dialog": None, "banners": []}

        self.assertFalse(bridge._accepted(cleared_no_turn, resume_chat=True,
                                          before_composer=before["composer"], before_user_queries=1))
        self.assertFalse(bridge._accepted(eval_failed, resume_chat=True,
                                          before_composer=before["composer"], before_user_queries=1))
        self.assertFalse(bridge._accepted(eval_failed, resume_chat=True,
                                          before_composer=before["composer"], before_user_queries=None))
        self.assertTrue(bridge._accepted(added_turn, resume_chat=True,
                                         before_composer=before["composer"], before_user_queries=1))

        legacy_cleared = {"url": chat_url, "composer": "",
                          "generating": False, "canSend": False, "userQueryCount": None, "dialog": None, "banners": []}
        self.assertTrue(bridge._accepted(legacy_cleared, resume_chat=True,
                                         before_composer=before["composer"], before_user_queries=None))

        br_drop = mock.Mock()
        br_drop.eval.side_effect = [before, cleared_no_turn]
        clock = {"t": 0.0}
        def fake_mono() -> float:
            clock["t"] += 20.0
            return clock["t"]
        with mock.patch.object(bridge.time, "sleep", return_value=None), \
             mock.patch.object(bridge.time, "monotonic", side_effect=fake_mono):
            with self.assertRaises(bridge.BridgeError) as ctx:
                bridge._submit_prompt(br_drop, qid="q2", resume_chat=True, timeout_s=10)
        self.assertIn("Prompt cleared from composer", str(ctx.exception))
        self.assertIn("add a user turn", str(ctx.exception))
        self.assertIn("user_queries=1->1", str(ctx.exception))

        br_ok = mock.Mock()
        br_ok.eval.side_effect = [before, cleared_no_turn, added_turn]
        with mock.patch.object(bridge.time, "sleep", return_value=None):
            url = bridge._submit_prompt(br_ok, qid="q2", resume_chat=True, timeout_s=10)
        self.assertEqual(url, chat_url)

    def test_mark_mode_quota_limited_matches_legacy_id_and_retries_preserve_settings(self) -> None:
        import argparse

        tmp = Path(tempfile.mkdtemp(prefix="agyg-quota-"))
        try:
            cache = tmp / "accounts.json"
            cache.write_text(json.dumps({
                "me@example.com": {
                    "modes_catalog": [
                        {"id": "deep", "label": "Deeper analysis", "model_name": "", "locked": False},
                    ]
                }
            }), encoding="utf-8")
            with mock.patch.object(config, "ACCOUNT_CACHE", cache):
                bridge._mark_mode_quota_limited("me@example.com", "neon", "Limit resets tomorrow")
            saved = json.loads(cache.read_text(encoding="utf-8"))
            entry = saved["me@example.com"]["modes_catalog"][0]
            self.assertTrue(entry["locked"])
            self.assertEqual(entry["quota_message"], "Limit resets tomorrow")

            # Retry on warm-tab failure preserves resolved use_task and thought_level.
            args = argparse.Namespace(
                resume_chat=None, account="me@example.com", session_id="agyg-1",
                mode="chat", task=False, model="helium", thought_level="high",
                window=0.0, persistent_chat=True,
            )
            calls: list[tuple[tuple, dict]] = []

            def fake_start_chat(*c_args, **c_kwargs):
                calls.append((c_args, c_kwargs))
                if len(calls) == 1:
                    raise RuntimeError("warm tab hiccup")
                return "https://gemini.google.com/app/1111222233334444", {}

            fake_br = mock.Mock(target_id="t1")
            fake_br.attach_target.return_value = True
            with mock.patch.object(bridge, "claim_warm_tab", return_value=True), \
                 mock.patch.object(bridge.chrome, "claimed_warm_target_id", return_value="w1"), \
                 mock.patch.object(bridge, "release_warm_tab"), \
                 mock.patch.object(bridge, "Browser", return_value=fake_br), \
                 mock.patch.object(bridge, "start_chat", side_effect=fake_start_chat), \
                 mock.patch.object(bridge, "_record_chat_url"), \
                 mock.patch.object(bridge.chrome, "record_session_tab"):
                bridge._open_or_reuse_chat(tmp, "q1", "hi", args, "owner1", "agyg-1")
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][1].get("thought_level"), "high")
            self.assertFalse(calls[1][0][6])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_poll_status_stall_notice_and_fresh_persistent_inline_reply(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agyg-status-") as td:
            tmp = Path(td)
            app_url = "https://gemini.google.com/app"
            qdir = inbox.state_dir(tmp) / "questions"
            qdir.mkdir(parents=True, exist_ok=True)
            (qdir / "q1.md").write_text("hi", encoding="utf-8")
            with inbox.lock(tmp):
                inbox.write_state(tmp, {
                    "delivered": [],
                    "session": {"id": "s1", "chat": app_url, "started": 900.0, "hb": 900.0},
                })
            t_now = [1000.0]
            polls = [
                {"url": app_url, "allowed": "", "generating": True, "thought": "", "reply": "",
                 "status": "Thinking it through...", "thoughtCount": 0, "replyCount": 0, "responseCount": 1, "banners": []},
                {"url": app_url, "allowed": "", "generating": True, "thought": "", "reply": "",
                 "status": "Thinking", "thoughtCount": 0, "replyCount": 0, "responseCount": 1, "banners": []},
                {"url": app_url, "allowed": "", "generating": True, "thought": "", "reply": "",
                 "status": "Connecting to AGY-Gemini", "thoughtCount": 0, "replyCount": 0, "responseCount": 1, "banners": []},
                {"url": app_url, "allowed": "", "generating": True, "thought": "short", "reply": "",
                 "status": "short", "thoughtCount": 1, "replyCount": 0, "responseCount": 1, "banners": []},
                {"url": app_url, "allowed": "", "generating": True, "thought": "", "reply": "",
                 "status": "Connecting to AGY-Gemini", "thoughtCount": 0, "replyCount": 0, "responseCount": 1, "banners": []},
                {"url": app_url, "allowed": "", "generating": False, "thought": "", "reply": "Hello from inline chat",
                 "status": "", "thoughtCount": 0, "replyCount": 1, "responseCount": 1, "banners": []},
            ]
            br = mock.Mock(target_id="T1")
            br.run.return_value = app_url
            br.poll_state.side_effect = lambda: polls.pop(0) if len(polls) > 1 else polls[0]
            args = SimpleNamespace(
                queue_only=False, timeout=300.0, window=0.0, session_id="agyg-st1",
                persistent_chat=True, resume_chat=None, mode="chat", task=False, model="helium", account="",
            )
            progress_lines: list[str] = []

            def _fake_sleep(_s):
                t_now[0] += 35.0

            with mock.patch.object(bridge, "_log_progress", side_effect=progress_lines.append), \
                 mock.patch.object(bridge, "_recent_mcp_activity", return_value=False), \
                 mock.patch.object(bridge.time, "time", side_effect=lambda: t_now[0]), \
                 mock.patch.object(bridge.time, "sleep", side_effect=_fake_sleep):
                code = bridge._poll_until_done(tmp, "q1", "hi", args, br, False, "own1", "s1", 1000.0, {})

            self.assertEqual(code, 0)
            self.assertEqual(inbox.read_answer(tmp, "q1"), "Hello from inline chat\n")
            self.assertEqual(progress_lines.count("Connecting to AGY-Gemini"), 1)
            self.assertNotIn("Thinking it through...", progress_lines)
            self.assertNotIn("Thinking", progress_lines)
            self.assertNotIn("short", progress_lines)
            stall_msgs = [p for p in progress_lines if "still connecting to AGY-Gemini" in p]
            self.assertEqual(len(stall_msgs), 1)
            self.assertIn("chat/auto", stall_msgs[0])

            # Inline fallback still rejects "no tools" replies on fresh persistent_chat turns.
            (qdir / "q2.md").write_text("hi", encoding="utf-8")
            with inbox.lock(tmp):
                inbox.write_state(tmp, {
                    "delivered": [],
                    "session": {"id": "s2", "chat": app_url, "started": 900.0, "hb": 900.0},
                })
            br_nt = mock.Mock(target_id="T2")
            br_nt.run.return_value = app_url
            br_nt.poll_state.return_value = {
                "url": app_url, "allowed": "", "generating": False, "thought": "",
                "reply": "I don't have access to tools in this chat.",
                "status": "", "thoughtCount": 0, "replyCount": 1, "responseCount": 1, "banners": [],
            }
            t_now2 = [1000.0]
            with mock.patch.object(bridge, "_recent_mcp_activity", return_value=False), \
                 mock.patch.object(bridge.time, "time", side_effect=lambda: t_now2[0]), \
                 mock.patch.object(bridge.time, "sleep", side_effect=lambda _s: t_now2.__setitem__(0, t_now2[0] + 10.0)):
                with self.assertRaises(bridge.BridgeError):
                    bridge._poll_until_done(tmp, "q2", "hi", args, br_nt, False, "own1", "s2", 1000.0, {})

    def test_permission_prompt_share_info_not_treated_as_reply(self) -> None:
        card = (
            "AGY-Gemini\n\n"
            "Let Gemini share info to complete your task?\n\n"
            "Tool: Mcp call\nName: agent_browser_press\n\n"
            "Review actions and info you may consider sensitive. Review risks\n\n"
            "Don't allow\nAllow"
        )
        self.assertTrue(bridge._is_permission_prompt_reply(card))
        self.assertTrue(bridge._is_permission_prompt_reply("Let Gemini use AGY-Gemini?"))
        self.assertFalse(bridge._is_permission_prompt_reply("Transfer completed and verified."))

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            qdir = inbox.state_dir(tmp) / "questions"
            qdir.mkdir(parents=True, exist_ok=True)
            (qdir / "q1.md").write_text("hi", encoding="utf-8")
            app_url = "https://gemini.google.com/app/deadbeef1234"
            with inbox.lock(tmp):
                inbox.write_state(tmp, {
                    "delivered": ["q1"],
                    "session": {"id": "s1", "chat": app_url, "started": 900.0, "hb": 900.0},
                })
            br = mock.Mock(target_id="T1")
            br.run.return_value = app_url
            br.poll_state.return_value = {
                "url": app_url, "allowed": "", "generating": False, "thought": "",
                "reply": card, "status": "", "thoughtCount": 0, "replyCount": 1, "responseCount": 1, "banners": [],
            }
            args = SimpleNamespace(
                queue_only=False, timeout=300.0, window=0.0, session_id="agyg-p1",
                persistent_chat=True, resume_chat=None, mode="task", task=True, model="neon", account="",
            )
            t_now = [1000.0]
            with mock.patch.object(bridge, "_recent_mcp_activity", return_value=False), \
                 mock.patch.object(bridge.time, "time", side_effect=lambda: t_now[0]), \
                 mock.patch.object(bridge.time, "sleep", side_effect=lambda _s: t_now.__setitem__(0, t_now[0] + 15.0)):
                with self.assertRaises(bridge.BridgeError):
                    bridge._poll_until_done(tmp, "q1", "hi", args, br, False, "own1", "s1", 1000.0, {})
            self.assertIsNone(inbox.read_answer(tmp, "q1"))

    def test_select_mode_resume_detects_quota_when_update_cache_false(self) -> None:
        account = "me@example.com"
        ready = {"label": "Deeper analysis", "sublabel": "Neon", "locked": False}
        limited_no_text = {"label": "Deeper analysis", "sublabel": "Neon", "locked": True, "disabled": True, "has_lock": False}
        snap_helium = 'button "Selected model: Gemini Helium" [ref=e1]'
        br = mock.Mock()
        br.run.side_effect = lambda command, *_args, **_kwargs: snap_helium if command == "snapshot" else ""
        br.eval.return_value = [limited_no_text]

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(config, "ACCOUNT_CACHE", Path(tmp) / "accounts.json"):
            bridge._remember_picker_catalog(account, bridge.parse_picker_modes([ready]))
            with self.assertRaisesRegex(bridge.UsageLimitError, r"Gemini usage limit reached\."):
                bridge._select_mode(br, "Deeper analysis", alias="Neon", account=account, model_id="neon", update_cache=False)

        # Also detects quota for a task-mode-only cached model when mode="task".
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(config, "ACCOUNT_CACHE", Path(tmp) / "accounts.json"):
            bridge._update_account_info(account, task_modes_catalog=bridge.parse_picker_modes([ready]))
            with self.assertRaisesRegex(bridge.UsageLimitError, r"Gemini usage limit reached\."):
                bridge._select_mode(br, "Deeper analysis", alias="Neon", account=account, model_id="neon", update_cache=False, mode="task")

        # Also catches a quota banner when the mode stayed on Helium after click (even when update_cache=True).
        snap_menu = 'button "Selected model: Gemini Helium" [ref=e1]\nmenuitemradio "Deeper analysis Neon" [ref=e2]'
        br2 = mock.Mock()
        br2.run.side_effect = lambda command, *_args, **_kwargs: snap_menu if command == "snapshot" else ""

        def _br2_eval(js: str, **_kw):
            if "menuitemradio" in js:
                return [ready]
            if "banners" in js:
                return ["Deeper analysis has reached its usage limit. Limit resets 25 Dec, 9:38 pm"]
            return None

        br2.eval.side_effect = _br2_eval
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(config, "ACCOUNT_CACHE", Path(tmp) / "accounts.json"):
            bridge._remember_picker_catalog(account, bridge.parse_picker_modes([ready]))
            with self.assertRaisesRegex(bridge.UsageLimitError, "usage limit"):
                bridge._select_mode(br2, "Deeper analysis", alias="Neon", account=account, model_id="neon", update_cache=True)

    def test_poll_until_done_reattaches_and_fails_fast_when_chrome_exits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app_url = "https://gemini.google.com/app/deadbeef5678"
            with inbox.lock(tmp):
                inbox.write_state(tmp, {
                    "delivered": ["q1"],
                    "session": {"id": "s1", "chat": app_url, "started": 900.0, "hb": 900.0},
                })
            args = SimpleNamespace(
                queue_only=False, timeout=300.0, window=0.0, session_id="agyg-r1",
                persistent_chat=True, resume_chat=None, mode="task", task=True, model="neon", account="",
            )
            br = mock.Mock(target_id="OLD", last_cdp_error="CDP recv timed out")
            br.attach_target.return_value = True
            lost_state = {
                "url": "", "allowed": "", "generating": False, "thought": "", "reply": "", "status": "",
                "thoughtCount": 0, "replyCount": 0, "responseCount": 0, "banners": [],
            }
            recovered_state = {
                "url": app_url, "allowed": "", "generating": False, "thought": "", "reply": "Recovered",
                "status": "", "thoughtCount": 0, "replyCount": 1, "responseCount": 1, "banners": [],
            }
            poll_seq = [lost_state]
            br.poll_state.side_effect = lambda: poll_seq.pop(0) if poll_seq else recovered_state
            t_now = [1000.0]
            with mock.patch.object(bridge.chrome, "find_open_chat_target", return_value="NEW"), \
                 mock.patch.object(bridge, "_browser_pid_dead", return_value=False), \
                 mock.patch.object(bridge, "_recent_mcp_activity", return_value=False), \
                 mock.patch.object(bridge.time, "time", side_effect=lambda: t_now[0]), \
                 mock.patch.object(bridge.time, "sleep", side_effect=lambda _s: t_now.__setitem__(0, t_now[0] + 15.0)):
                code = bridge._poll_until_done(tmp, "q1", "hi", args, br, False, "own1", "s1", 1000.0, {})
            self.assertEqual(code, 0)
            br.attach_target.assert_called_once_with("NEW")
            self.assertEqual(inbox.read_answer(tmp, "q1"), "Recovered\n")

            # Dead Chrome PID fails fast instead of waiting 300s.
            with inbox.lock(tmp):
                inbox.write_state(tmp, {
                    "delivered": ["q2"],
                    "session": {"id": "s2", "chat": app_url, "started": 900.0, "hb": 900.0},
                })
            br2 = mock.Mock(target_id="OLD", last_cdp_error="CDP session is closed")
            br2.poll_state.return_value = {
                "url": "", "allowed": "", "generating": False, "thought": "", "reply": "", "status": "",
                "thoughtCount": 0, "replyCount": 0, "responseCount": 0, "banners": [],
            }
            t_now2 = [1000.0]
            with mock.patch.object(bridge.chrome, "find_open_chat_target", return_value=None), \
                 mock.patch.object(bridge, "_browser_pid_dead", return_value=True), \
                 mock.patch.object(bridge, "_recent_mcp_activity", return_value=False), \
                 mock.patch.object(bridge.time, "time", side_effect=lambda: t_now2[0]), \
                 mock.patch.object(bridge.time, "sleep", side_effect=lambda _s: t_now2.__setitem__(0, t_now2[0] + 11.0)):
                with self.assertRaisesRegex(bridge.BridgeError, "Dedicated Chrome exited"):
                    bridge._poll_until_done(tmp, "q2", "hi", args, br2, False, "own1", "s2", 1000.0, {})

    def test_fresh_tab_retries_once_on_transient_setup_error(self) -> None:
        args = SimpleNamespace(
            window=0, model="neon", task=True, mode="task", account="me@example.com",
            resume_chat=None, persistent_chat=True, session_id="agyg-t1", thought_level="medium",
        )
        br1, br2 = mock.Mock(target_id="T1"), mock.Mock(target_id="T2")
        with mock.patch.object(bridge, "claim_warm_tab", return_value=False), \
             mock.patch.object(bridge, "Browser", side_effect=[br1, br2]), \
             mock.patch.object(bridge, "_record_chat_url"), \
             mock.patch.object(bridge.chrome, "record_session_tab"), \
             mock.patch.object(bridge, "start_chat", side_effect=[
                 RuntimeError("CDP wait_fn timed out after 15s (task_mode_selected)"),
                 ("https://gemini.google.com/app/abcdef123456", {}),
             ]) as m_start:
            out_br, used_warm, _ = bridge._open_or_reuse_chat(Path("."), "q1", "hi", args, "own1", None)
        self.assertIs(out_br, br2)
        self.assertFalse(used_warm)
        self.assertEqual(m_start.call_count, 2)
        br1.close.assert_called_once_with(close_target=True)

    def test_consuming_warm_tab_releases_slot_and_replenishes_async(self) -> None:
        args = SimpleNamespace(
            window=0, model="neon", task=True, mode="task", account="me@example.com",
            resume_chat=None, persistent_chat=True, session_id="agyg-w1", thought_level="medium",
        )
        br = mock.Mock(target_id="WARM1")
        br.attach_target.return_value = True
        with mock.patch.object(bridge, "claim_warm_tab", return_value=True), \
             mock.patch.object(bridge.chrome, "claimed_warm_target_id", return_value="WARM1"), \
             mock.patch.object(bridge, "Browser", return_value=br), \
             mock.patch.object(bridge, "_record_chat_url"), \
             mock.patch.object(bridge.chrome, "record_session_tab"), \
             mock.patch.object(bridge.chrome, "verification_active", return_value=False), \
             mock.patch.object(bridge.config, "warm_tab_enabled", return_value=True), \
             mock.patch.object(bridge, "release_warm_tab") as m_release, \
             mock.patch.object(bridge, "prewarm_tab") as m_prewarm, \
             mock.patch.object(bridge, "start_chat", return_value=("https://gemini.google.com/app/abcdef123456", {})):
            out_br, used_warm, _ = bridge._open_or_reuse_chat(Path("."), "q1", "hi", args, "own-warm", None)
        self.assertIs(out_br, br)
        self.assertFalse(used_warm)
        m_release.assert_called_once_with(owner="own-warm", discard=False)
        m_prewarm.assert_called_once_with(account="me@example.com", sync=False)

    def test_prewarm_tab_lifecycle_verification_active_pace_abort_and_prune_guard(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-prewarm-"))
        try:
            warm_file = tmp / "warm-tab.json"
            with mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch.object(config, "WARM_TAB_FILE", warm_file), \
                 mock.patch.object(config, "SESSION_TABS_FILE", tmp / "session-tabs.json"), \
                 mock.patch.object(config, "ACTIVE_TABS_DIR", tmp / "active-tabs"), \
                 mock.patch.object(config, "warm_tab_enabled", return_value=True), \
                 mock.patch.object(config, "new_tab_cooldown", return_value=5.0):
                # 1. verification_active() detects held verification.lock and /sorry tabs.
                with mock.patch.object(bridge.chrome, "cdp_up", return_value=False):
                    self.assertFalse(bridge.chrome.verification_active())
                    with config.file_lock(tmp / "verification.lock", blocking=False):
                        self.assertTrue(bridge.chrome.verification_active())
                with mock.patch.object(bridge.chrome, "cdp_up", return_value=True), \
                     mock.patch.object(bridge.chrome, "cdp_pages", return_value=[{"id": "v1", "url": "https://www.google.com/sorry/index"}]):
                    self.assertTrue(bridge.chrome.verification_active())

                # 2. pace_new_tab() abort_fn returns False without overwriting last-new-tab.ts.
                stamp = tmp / "last-new-tab.ts"
                stamp.write_text(f"{bridge.time.time():.3f}\n", encoding="utf-8")
                orig_stamp = stamp.read_text(encoding="utf-8")
                self.assertFalse(bridge.chrome.pace_new_tab(abort_fn=lambda: True))
                self.assertEqual(stamp.read_text(encoding="utf-8"), orig_stamp)

                # 3. prewarm_tab(sync=True) closes target on /sorry redirect (never leaks tab).
                br_sorry = mock.Mock(target_id="T_SORRY")
                br_sorry.run.side_effect = ["", "https://www.google.com/sorry/index"]
                with mock.patch.object(bridge.chrome, "cdp_up", return_value=True), \
                     mock.patch.object(bridge.chrome, "verification_active", return_value=False), \
                     mock.patch.object(bridge.chrome, "pace_new_tab", return_value=True), \
                     mock.patch.object(bridge.chrome, "cdp_pages", return_value=[]), \
                     mock.patch.object(bridge.chrome, "Browser", return_value=br_sorry):
                    self.assertFalse(bridge.chrome.prewarm_tab(account="me@example.com", sync=True))
                br_sorry.close.assert_called_once_with(close_target=True)
                self.assertFalse(warm_file.exists())

                # 4. prewarm_tab(sync=True) closes target on wait_fn error and deduplicates when warm-prewarm.lock is held.
                br_err = mock.Mock(target_id="T_ERR")
                br_err.wait_fn.side_effect = TimeoutError("timed out")
                with mock.patch.object(bridge.chrome, "cdp_up", return_value=True), \
                     mock.patch.object(bridge.chrome, "verification_active", return_value=False), \
                     mock.patch.object(bridge.chrome, "pace_new_tab", return_value=True), \
                     mock.patch.object(bridge.chrome, "cdp_pages", return_value=[]), \
                     mock.patch.object(bridge.chrome, "Browser", return_value=br_err):
                    self.assertFalse(bridge.chrome.prewarm_tab(account="me@example.com", sync=True))
                br_err.close.assert_called_once_with(close_target=True)

                with config.file_lock(tmp / "warm-prewarm.lock", blocking=False), \
                     mock.patch.object(bridge.chrome, "cdp_up", return_value=True), \
                     mock.patch.object(bridge.chrome, "verification_active", return_value=False):
                    self.assertFalse(bridge.chrome.prewarm_tab(account="me@example.com", sync=True))

                    # 5. prune_idle_tabs() skips blank Gemini tabs while warm-prewarm.lock is held.
                    with mock.patch.object(bridge.chrome, "cdp_pages", return_value=[
                        {"id": "B1", "url": "https://gemini.google.com/app"},
                        {"id": "C1", "url": "https://gemini.google.com/app/1234567890abcdef"},
                    ]), mock.patch.object(bridge.chrome, "close_cdp_target") as m_close:
                        bridge.chrome.prune_idle_tabs()
                    m_close.assert_not_called()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_internal_compact_requires_valid_summary_for_early_exit(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agy-bridge-compact-floor-"))
        try:
            qdir = tmp / config.STATE_FOLDER / "questions"
            qdir.mkdir(parents=True, exist_ok=True)
            app_url = "https://gemini.google.com/app/compact11112222"
            args = SimpleNamespace(
                queue_only=False, timeout=300.0, window=0.0, session_id="agyg-cmp1",
                persistent_chat=True, resume_chat=app_url, mode="task", task=True, model="neon", account="",
            )

            # 1. Non-summary reply before 60s elapsed does NOT abort early; waits for submit_answer.
            (qdir / "q1.md").write_text("compact", encoding="utf-8")
            with inbox.lock(tmp):
                inbox.write_state(tmp, {
                    "delivered": [],
                    "session": {"id": "s1", "chat": app_url, "started": 1000.0, "hb": 1000.0},
                })
            t_now = [1010.0]
            poll_count = [0]

            def _poll_then_submit():
                poll_count[0] += 1
                if poll_count[0] == 5:
                    inbox.write_answer(tmp, "q1", "<summary>\n## Completed Work\nSaved via submit_answer.\n</summary>\n")
                return {
                    "url": app_url, "allowed": "", "generating": False, "thought": "",
                    "reply": "Preparing checkpoint summary...",
                    "status": "", "thoughtCount": 0, "replyCount": 1, "responseCount": 1, "banners": [],
                }

            br1 = mock.Mock(target_id="T1")
            br1.run.return_value = app_url
            br1.poll_state.side_effect = _poll_then_submit
            with mock.patch.dict(os.environ, {"AGY_GEMINI_INTERNAL_COMPACT": "1"}), \
                 mock.patch.object(bridge, "_recent_mcp_activity", return_value=False), \
                 mock.patch.object(bridge.time, "time", side_effect=lambda: t_now[0]), \
                 mock.patch.object(bridge.time, "sleep", side_effect=lambda s: t_now.__setitem__(0, t_now[0] + s)):
                code1 = bridge._poll_until_done(tmp, "q1", "compact", args, br1, False, "own1", "s1", 1000.0, {})
            self.assertEqual(code1, 0)
            self.assertGreaterEqual(poll_count[0], 5)
            self.assertIn("Saved via submit_answer.", inbox.read_answer(tmp, "q1") or "")

            # 2. Valid <summary> reply before 60s elapsed DOES allow early exit once idle threshold is met.
            (qdir / "q2.md").write_text("compact", encoding="utf-8")
            with inbox.lock(tmp):
                inbox.write_state(tmp, {
                    "delivered": [],
                    "session": {"id": "s2", "chat": app_url, "started": 2000.0, "hb": 2000.0},
                })
            t_now2 = [2005.0]
            br2 = mock.Mock(target_id="T2")
            br2.run.return_value = app_url
            br2.poll_state.return_value = {
                "url": app_url, "allowed": "", "generating": False, "thought": "",
                "reply": "<summary>\n## Completed Work\nInline compaction summary completed cleanly.\n</summary>",
                "status": "", "thoughtCount": 0, "replyCount": 1, "responseCount": 1, "banners": [],
            }
            with mock.patch.dict(os.environ, {"AGY_GEMINI_INTERNAL_COMPACT": "1"}), \
                 mock.patch.object(bridge, "_recent_mcp_activity", return_value=False), \
                 mock.patch.object(bridge.time, "time", side_effect=lambda: t_now2[0]), \
                 mock.patch.object(bridge.time, "sleep", side_effect=lambda s: t_now2.__setitem__(0, t_now2[0] + s)):
                code2 = bridge._poll_until_done(tmp, "q2", "compact", args, br2, False, "own1", "s2", 2000.0, {})
            self.assertEqual(code2, 0)
            self.assertLess(t_now2[0] - 2000.0, 60.0)
            self.assertIn("Inline compaction summary completed cleanly.", inbox.read_answer(tmp, "q2") or "")

            # 3. Non-summary reply after 60s elapsed on internal_compact returns 1 without writing an answer.
            (qdir / "q3.md").write_text("compact", encoding="utf-8")
            with inbox.lock(tmp):
                inbox.write_state(tmp, {
                    "delivered": [],
                    "session": {"id": "s3", "chat": app_url, "started": 3000.0, "hb": 3000.0},
                })
            t_now3 = [3070.0]
            br3 = mock.Mock(target_id="T3")
            br3.run.return_value = app_url
            br3.poll_state.return_value = {
                "url": app_url, "allowed": "", "generating": False, "thought": "",
                "reply": "Still preparing checkpoint...",
                "status": "", "thoughtCount": 0, "replyCount": 1, "responseCount": 1, "banners": [],
            }
            with mock.patch.dict(os.environ, {"AGY_GEMINI_INTERNAL_COMPACT": "1"}), \
                 mock.patch.object(bridge, "_recent_mcp_activity", return_value=False), \
                 mock.patch.object(bridge.time, "time", side_effect=lambda: t_now3[0]), \
                 mock.patch.object(bridge.time, "sleep", side_effect=lambda s: t_now3.__setitem__(0, t_now3[0] + s)):
                code3 = bridge._poll_until_done(tmp, "q3", "compact", args, br3, False, "own1", "s3", 3000.0, {})
            self.assertEqual(code3, 1)
            self.assertIsNone(inbox.read_answer(tmp, "q3"))

            # 4. Rendered Gemini DOM innerText summary (stripped tags & `## ` prefixes) exits early cleanly.
            (qdir / "q4.md").write_text("compact", encoding="utf-8")
            with inbox.lock(tmp):
                inbox.write_state(tmp, {
                    "delivered": [],
                    "session": {"id": "s4", "chat": app_url, "started": 4000.0, "hb": 4000.0},
                })
            t_now4 = [4005.0]
            br4 = mock.Mock(target_id="T4")
            br4.run.return_value = app_url
            br4.poll_state.return_value = {
                "url": app_url, "allowed": "", "generating": False, "thought": "",
                "reply": (
                    "Primary Request, User Goals & Stopping Criteria\n"
                    "Ship v1.1.16.\n\n"
                    "Completed Work, Files & Repo State\n"
                    "Updated compaction.py and bridge.py cleanly."
                ),
                "status": "", "thoughtCount": 0, "replyCount": 1, "responseCount": 1, "banners": [],
            }
            with mock.patch.dict(os.environ, {"AGY_GEMINI_INTERNAL_COMPACT": "1"}), \
                 mock.patch.object(bridge, "_recent_mcp_activity", return_value=False), \
                 mock.patch.object(bridge.time, "time", side_effect=lambda: t_now4[0]), \
                 mock.patch.object(bridge.time, "sleep", side_effect=lambda s: t_now4.__setitem__(0, t_now4[0] + s)):
                code4 = bridge._poll_until_done(tmp, "q4", "compact", args, br4, False, "own1", "s4", 4000.0, {})
            self.assertEqual(code4, 0)
            self.assertLess(t_now4[0] - 4000.0, 60.0)
            self.assertIn("Updated compaction.py and bridge.py cleanly.", inbox.read_answer(tmp, "q4") or "")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_no_tools_re_detects_terminated_mcp_session_and_triggers_rollover(self) -> None:
        pat = bridge.no_tools_re("AGY-Gemini")
        # Direct session-state phrasings
        self.assertIsNotNone(pat.search("MCP session with server terminated."))
        self.assertIsNotNone(pat.search("MCP session expired while running the tool."))
        self.assertIsNotNone(pat.search("MCP session disconnected unexpectedly."))
        # Passive/past-tense session loss phrasings
        self.assertIsNotNone(pat.search("The AGY-Gemini session was closed unexpectedly."))
        self.assertIsNotNone(pat.search("The MCP session has been lost after restart."))
        # Active-verb phrasing tested independently (without parenthetical error string)
        self.assertIsNotNone(pat.search("Restarting agy-gemini serve terminated this thread's active MCP session."))
        # Negative cases: normal replies discussing MCP sessions must not false-positive
        self.assertIsNone(pat.search("All tests passed and the server is healthy."))
        self.assertIsNone(pat.search("Fixed the terminated MCP session bug and all tests passed."))
        self.assertIsNone(pat.search("Added tests for when the AGY-Gemini session is closed."))

        tmp = Path(tempfile.mkdtemp(prefix="agy-bridge-mcp-term-"))
        try:
            qdir = tmp / config.STATE_FOLDER / "questions"
            qdir.mkdir(parents=True, exist_ok=True)
            app_url = "https://gemini.google.com/app/deadmcp11223344"
            (qdir / "q1.md").write_text("check thread", encoding="utf-8")
            with inbox.lock(tmp):
                inbox.write_state(tmp, {
                    "delivered": [],
                    "session": {"id": "s1", "chat": app_url, "started": 1000.0, "hb": 1000.0},
                })
            args = SimpleNamespace(
                queue_only=False, timeout=300.0, window=0.0, session_id="agyg-mcp1",
                persistent_chat=True, resume_chat=app_url, mode="task", task=True, model="neon", account="",
            )
            br = mock.Mock(target_id="T1")
            br.run.return_value = app_url
            br.poll_state.return_value = {
                "url": app_url, "allowed": "", "generating": False, "thought": "",
                "reply": "I can't check the logs because restarting agy-gemini serve terminated this thread's active MCP session (MCP session with server terminated).",
                "status": "", "thoughtCount": 0, "replyCount": 1, "responseCount": 1, "banners": [],
            }
            t_now = [1070.0]
            with mock.patch.object(bridge, "_recent_mcp_activity", return_value=False), \
                 mock.patch.object(bridge.time, "time", side_effect=lambda: t_now[0]), \
                 mock.patch.object(bridge.time, "sleep", side_effect=lambda s: t_now.__setitem__(0, t_now[0] + s)):
                with self.assertRaises(bridge.BridgeError):
                    bridge._poll_until_done(tmp, "q1", "check thread", args, br, False, "own1", "s1", 1000.0, {})
            self.assertIsNone(inbox.read_answer(tmp, "q1"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_verification_headed_chrome_repositions_without_minimizing(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-ver-headed-"))
        try:
            br = mock.Mock(target_id="tab-headed")
            br.run.side_effect = [
                "https://www.google.com/sorry/index",  # initial re-check inside lock
                "",  # tab new target_url
                "https://www.google.com/sorry/index",  # _settle_visible_tab still on /sorry
                "https://gemini.google.com/app",  # polling loop sees cleared
            ]
            br.eval.return_value = True
            with mock.patch.object(config, "CACHE_DIR", tmp), \
                 mock.patch.object(config, "ACTIVE_TABS_DIR", tmp / "active-tabs"), \
                 mock.patch.object(config, "auto_open_verify_enabled", return_value=True), \
                 mock.patch.object(config, "verify_wait_seconds", return_value=30), \
                 mock.patch.object(browser, "running_headless", return_value=False), \
                 mock.patch.object(browser, "restore_window", return_value=True) as m_restore, \
                 mock.patch.object(browser, "position_window_bottom_left", return_value=True) as m_pos, \
                 mock.patch.object(browser, "minimize_window", return_value=True) as m_min, \
                 mock.patch.object(config, "register_active_tab"), \
                 mock.patch.object(bridge.time, "sleep", return_value=None):
                ok = bridge._recover_google_verification(br, "https://gemini.google.com/app", run_owner="run-h1")
            self.assertTrue(ok)
            m_restore.assert_called_once_with("tab-headed")
            m_pos.assert_called_once_with("tab-headed")
            m_min.assert_not_called()
            self.assertFalse((tmp / "verify-visible.flag").exists())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_terminated_mcp_session_detected_beyond_600_chars(self) -> None:
        for prefix_len in (800, 4500):
            with self.subTest(prefix_len=prefix_len):
                tmp = Path(tempfile.mkdtemp(prefix="agy-bridge-mcp-long-"))
                try:
                    qdir = tmp / config.STATE_FOLDER / "questions"
                    qdir.mkdir(parents=True, exist_ok=True)
                    app_url = "https://gemini.google.com/app/deadmcp55667788"
                    (qdir / "q1.md").write_text("check thread", encoding="utf-8")
                    with inbox.lock(tmp):
                        inbox.write_state(tmp, {
                            "delivered": [],
                            "session": {"id": "s1", "chat": app_url, "started": 1000.0, "hb": 1000.0},
                        })
                    args = SimpleNamespace(
                        queue_only=False, timeout=300.0, window=0.0, session_id="agyg-mcp2",
                        persistent_chat=True, resume_chat=app_url, mode="task", task=True, model="neon", account="",
                    )
                    long_reply = ("A" * prefix_len) + "\n\nMCP session with server terminated."
                    br = mock.Mock(target_id="T1")
                    br.run.return_value = app_url
                    br.poll_state.return_value = {
                        "url": app_url, "allowed": "", "generating": False, "thought": "",
                        "reply": long_reply,
                        "status": "", "thoughtCount": 0, "replyCount": 1, "responseCount": 1, "banners": [],
                    }
                    t_now = [1070.0]
                    with mock.patch.object(bridge, "_recent_mcp_activity", return_value=False), \
                         mock.patch.object(bridge.time, "time", side_effect=lambda tn=t_now: tn[0]), \
                         mock.patch.object(bridge.time, "sleep", side_effect=lambda s, tn=t_now: tn.__setitem__(0, tn[0] + s)):
                        with self.assertRaises(bridge.BridgeError):
                            bridge._poll_until_done(tmp, "q1", "check thread", args, br, False, "own1", "s1", 1000.0, {})
                    self.assertIsNone(inbox.read_answer(tmp, "q1"))
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
