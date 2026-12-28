"""Tests for agy_gemini.config and agy_gemini.winplat."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401 - isolates AGY_GEMINI_HOME
from agy_gemini.core import config, winplat
from tests.helpers import sample_accounts_catalog


class TestConfigAndWinplat(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agyg-cfg-"))

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_read_env_file_handles_comments_quotes_export_and_equals(self) -> None:
        p = self.tmp / "sample.env"
        p.write_text(
            "# comment\n"
            "\n"
            "export FOO='bar=baz'\n"
            'QUOTED="hello world"\n'
            "PLAIN = value123 \n"
            "BAD-KEY=nope\n",
            encoding="utf-8",
        )
        got = config.read_env_file(p)
        self.assertEqual(got, {"FOO": "bar=baz", "QUOTED": "hello world", "PLAIN": "value123"})

    def test_set_and_unset_config_value_preserves_comments_and_dedups(self) -> None:
        p = self.tmp / "config.env"
        p.write_text("# header\nAGY_GEMINI_MODEL=fast\nOTHER=1\nAGY_GEMINI_MODEL=deep\n", encoding="utf-8")
        config.set_config_value("AGY_GEMINI_MODEL", "code", path=p, update_env=False)
        text = p.read_text(encoding="utf-8")
        self.assertIn("# header", text)
        self.assertIn("OTHER=1", text)
        self.assertEqual(text.count("AGY_GEMINI_MODEL="), 1)
        self.assertIn("AGY_GEMINI_MODEL=code", text)

        self.assertTrue(config.unset_config_value("AGY_GEMINI_MODEL", path=p, update_env=False))
        self.assertFalse(config.unset_config_value("AGY_GEMINI_MODEL", path=p, update_env=False))
        self.assertNotIn("AGY_GEMINI_MODEL", p.read_text(encoding="utf-8"))
        with self.assertRaises(ValueError):
            config.set_config_value("NOT_ALLOWED", "1", path=p, update_env=False)

    def test_server_settings_defaults_and_full_mode(self) -> None:
        s = config.server_settings({})
        self.assertEqual(s["PORT"], config.DEFAULT_PORT)
        self.assertEqual(s["ACCESS"], "sandbox")
        self.assertEqual(s["ALLOW_NETWORK"], "1")
        self.assertEqual(s["PUBLIC_URL"], f"http://127.0.0.1:{config.DEFAULT_PORT}")

        s2 = config.server_settings({
            "PORT": "9001",
            "ACCESS": "FULL",
            "ALLOW_NETWORK": "1",
            "PUBLIC_URL": "https://example.ts.net:8443/",
            "WORKSPACE": str(self.tmp),
        })
        self.assertEqual(s2["PORT"], 9001)
        self.assertEqual(s2["ACCESS"], "full")
        self.assertEqual(s2["ALLOW_NETWORK"], "1")
        self.assertEqual(s2["PUBLIC_URL"], "https://example.ts.net:8443")

    def test_model_and_host_path_mapping_in_sandbox(self) -> None:
        root = str(self.tmp.resolve())
        wt = str((self.tmp.parent / f"{self.tmp.name}-wt").resolve())
        with mock.patch.object(config, "sandbox_roots", return_value=[("/workspace", root), ("/t3-worktrees", wt)]):
            self.assertEqual(config.to_model_path(root), "/workspace")
            self.assertEqual(config.to_model_path(os.path.join(root, "sub", "a.txt")), "/workspace/sub/a.txt")
            self.assertEqual(config.to_model_path(wt), "/t3-worktrees")
            self.assertEqual(config.to_model_path(os.path.join(wt, "repo", "f.py")), "/t3-worktrees/repo/f.py")
            self.assertIsNone(config.to_model_path(str(self.tmp.parent)))
            self.assertEqual(config.to_host_path("/workspace"), root)
            self.assertEqual(config.to_host_path("/workspace/sub/a.txt"), os.path.join(root, "sub", "a.txt"))
            self.assertEqual(config.to_host_path("/t3-worktrees/repo/f.py"), os.path.join(wt, "repo", "f.py"))
            self.assertEqual(config.to_host_path("sub/a.txt"), os.path.join(root, "sub/a.txt"))

    def test_file_lock_serializes_threads(self) -> None:
        lock_file = self.tmp / "lck" / ".lock"
        active = 0
        max_active = 0
        errors: list[BaseException] = []
        guard = threading.Lock()

        def worker() -> None:
            nonlocal active, max_active
            try:
                with config.file_lock(lock_file):
                    with guard:
                        active += 1
                        max_active = max(max_active, active)
                    time.sleep(0.05)
                    with guard:
                        active -= 1
            except BaseException as exc:
                with guard:
                    errors.append(exc)

        ts = [threading.Thread(target=worker) for _ in range(3)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(max_active, 1)

    def test_winplat_split_args_and_pid_alive(self) -> None:
        args = winplat.split_args(r'"C:\Program Files\App\bin.exe" --flag C:\foo\bar')
        self.assertEqual(args, [r"C:\Program Files\App\bin.exe", "--flag", r"C:\foo\bar"])
        self.assertEqual(winplat.split_args(""), [])
        self.assertTrue(winplat.pid_alive(os.getpid()))
        self.assertFalse(winplat.pid_alive(0))
        self.assertFalse(winplat.pid_alive(-5))

    def test_sandbox_extra_roots_and_shared_helpers(self) -> None:
        extra1 = self.tmp / "shared-libs"
        extra2 = self.tmp / "other-wt"
        extra1.mkdir()
        extra2.mkdir()
        s = config.server_settings({
            "WORKSPACE": str(self.tmp),
            "T3_WORKTREES": "0",
            "SANDBOX_EXTRA_ROOTS": f"/libs={extra1};{extra2}",
        })
        self.assertEqual(
            s["SANDBOX_EXTRA_ROOTS"],
            [("/libs", os.path.realpath(str(extra1))), ("/other-wt", os.path.realpath(str(extra2)))],
        )
        self.assertTrue(config.is_loopback_url("http://127.0.0.1:8791/mcp"))
        self.assertTrue(config.is_loopback_url("http://localhost:9333/json"))
        self.assertFalse(config.is_loopback_url("https://example.com/mcp"))

        jpath = self.tmp / "sample.json"
        config.write_json(jpath, {"a": 1})
        self.assertEqual(config.read_json(jpath), {"a": 1})
        self.assertEqual(config.read_json(self.tmp / "missing.json", {"d": 2}), {"d": 2})
        self.assertTrue(config.file_uri_to_path("file:///C:/Users/demo/pic.png").lower().endswith("pic.png"))

    def test_popen_detached_uses_no_window_and_hidden_startupinfo(self) -> None:
        with mock.patch("subprocess.Popen") as mock_popen:
            winplat.popen_detached(["echo", "hi"])
            kwargs = mock_popen.call_args.kwargs
            if winplat.IS_WINDOWS:
                self.assertEqual(kwargs["creationflags"], winplat.CREATE_NO_WINDOW | winplat.CREATE_NEW_PROCESS_GROUP)
                self.assertEqual(kwargs["creationflags"] & winplat.DETACHED_PROCESS, 0)
                self.assertIsNotNone(kwargs["startupinfo"])
                self.assertEqual(kwargs["startupinfo"].wShowWindow, 0)

    def test_popen_detached_breakaway_and_fallback(self) -> None:
        base_flags = winplat.CREATE_NO_WINDOW | winplat.CREATE_NEW_PROCESS_GROUP
        with mock.patch.object(winplat, "IS_WINDOWS", True):
            with mock.patch("subprocess.Popen") as mock_popen:
                winplat.popen_detached(["chrome.exe"], breakaway=True)
                self.assertEqual(
                    mock_popen.call_args.kwargs["creationflags"],
                    base_flags | winplat.CREATE_BREAKAWAY_FROM_JOB,
                )
            seen_flags: list[int] = []

            def _flaky_popen(*_a, **kw):
                seen_flags.append(kw["creationflags"])
                if kw["creationflags"] & winplat.CREATE_BREAKAWAY_FROM_JOB:
                    raise PermissionError("Access is denied")
                return mock.Mock(pid=42)

            with mock.patch("subprocess.Popen", side_effect=_flaky_popen):
                proc = winplat.popen_detached(["chrome.exe"], breakaway=True)
            self.assertEqual(proc.pid, 42)
            self.assertEqual(seen_flags, [base_flags | winplat.CREATE_BREAKAWAY_FROM_JOB, base_flags])
            with mock.patch("subprocess.Popen", side_effect=FileNotFoundError("missing")) as m_missing:
                with self.assertRaises(FileNotFoundError):
                    winplat.popen_detached(["missing.exe"], breakaway=True)
            self.assertEqual(m_missing.call_count, 1)

    def test_pythonw_executable_prefers_sibling_pythonw(self) -> None:
        fake_py = self.tmp / "python.exe"
        fake_pyw = self.tmp / "pythonw.exe"
        fake_py.write_bytes(b"")
        fake_pyw.write_bytes(b"")
        with mock.patch.object(winplat, "IS_WINDOWS", True):
            self.assertEqual(Path(winplat.pythonw_executable(str(fake_py))), fake_pyw)
            self.assertEqual(winplat.pythonw_executable(str(self.tmp / "chrome.exe")), str(self.tmp / "chrome.exe"))
        fake_pyw.unlink()
        with mock.patch.object(winplat, "IS_WINDOWS", True):
            self.assertEqual(winplat.pythonw_executable(str(fake_py)), str(fake_py))

    def test_with_ui_lang(self) -> None:
        from agy_gemini.browser import chrome

        with mock.patch.dict(os.environ, {"AGY_GEMINI_UI_LANG": ""}, clear=False):
            self.assertEqual(chrome.with_ui_lang("https://gemini.google.com/app"), "https://gemini.google.com/app")
            self.assertEqual(chrome.gemini_chat_url("user@example.com"),
                             "https://gemini.google.com/app?authuser=user%40example.com")
        with mock.patch.dict(os.environ, {"AGY_GEMINI_UI_LANG": "en"}, clear=False):
            self.assertEqual(chrome.with_ui_lang("https://gemini.google.com/app"),
                             "https://gemini.google.com/app?hl=en")
            self.assertEqual(chrome.with_ui_lang("https://gemini.google.com/app?authuser=u%40example.com"),
                             "https://gemini.google.com/app?authuser=u%40example.com&hl=en")
            self.assertEqual(chrome.with_ui_lang("https://gemini.google.com/app?hl=fr"),
                             "https://gemini.google.com/app?hl=fr")

    def test_pick_account_entry_skips_empty_default_catalog(self) -> None:
        cache_file = self.tmp / "accounts.json"
        real_catalog = [{"id": "auto", "label": "Auto", "display_name": "Auto", "locked": False}]
        cache_file.write_text(json.dumps({
            "default": {"task_mode": False},
            "user@example.com": {"task_mode": True, "modes_catalog": real_catalog},
        }), encoding="utf-8")
        with mock.patch.object(config, "ACCOUNT_CACHE", cache_file), \
             mock.patch.object(config, "effective_setting", return_value=("", "default")):
            self.assertEqual(config.cached_modes_catalog(), real_catalog)

        default_catalog = [{"id": "helium", "label": "Everyday help", "display_name": "Helium", "locked": False}]
        cache_file.write_text(json.dumps({
            "default": {"modes_catalog": default_catalog},
            "user@example.com": {"modes_catalog": real_catalog},
        }), encoding="utf-8")
        with mock.patch.object(config, "ACCOUNT_CACHE", cache_file), \
             mock.patch.object(config, "effective_setting", return_value=("", "default")):
            self.assertEqual(config.cached_modes_catalog(), default_catalog)

        cache_file.write_text(json.dumps({
            "default": {"task_mode": True},
            "a@example.com": {"modes_catalog": real_catalog},
            "b@example.com": {"modes_catalog": default_catalog},
        }), encoding="utf-8")
        with mock.patch.object(config, "ACCOUNT_CACHE", cache_file), \
             mock.patch.object(config, "effective_setting", return_value=("", "default")):
            self.assertEqual(config.cached_modes_catalog(), [])

    def test_model_name_ids_legacy_aliases_per_mode_and_thinking_levels(self) -> None:
        cache_file = self.tmp / "accounts.json"
        data = sample_accounts_catalog()
        cache_file.write_text(json.dumps(data), encoding="utf-8")
        with mock.patch.object(config, "ACCOUNT_CACHE", cache_file), \
             mock.patch.object(config, "effective_setting", return_value=("", "default")), \
             mock.patch.object(config, "child_env", return_value={}):
            # Legacy cached IDs normalize transparently to model names.
            self.assertEqual(
                config.available_models_for_mode("chat"),
                [
                    {"modelId": "auto", "name": "Auto"},
                    {"modelId": "helium", "name": "Helium"},
                    {"modelId": "neon", "name": "Neon"},
                ],
            )
            self.assertEqual(
                config.available_models_for_mode("task"),
                [
                    {"modelId": "helium", "name": "Helium"},
                    {"modelId": "neon", "name": "Neon"},
                ],
            )
            self.assertEqual(config.current_default_mode(), "chat")
            self.assertEqual(config.current_default_model(), "auto")
            self.assertEqual(config.normalize_model_id("fast"), "helium")
            self.assertEqual(config.normalize_model_id("deep"), "neon")
            self.assertEqual(config.normalize_model_id("code"), "carbon")
            self.assertFalse(config.model_supports_thought_level("chat", "auto"))
            self.assertTrue(config.model_supports_thought_level("chat", "helium"))
            self.assertFalse(config.model_supports_thought_level("task", "helium"))
            self.assertEqual(config.valid_thought_level("extra_high"), "extra_high")
            self.assertEqual(config.valid_thought_level("bogus"), "medium")
            self.assertEqual(config.current_default_thought_level(), "medium")
            self.assertEqual([m["value"] for m in config.available_modes_for_account()], ["chat", "task"])

            # When task_mode is False, only chat mode is advertised.
            data["user@example.com"]["task_mode"] = False
            cache_file.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual([m["value"] for m in config.available_modes_for_account()], ["chat"])
            self.assertEqual(config.valid_mode("task"), "chat")

            # Legacy cached ID with custom model_name resolves via cache before fixed aliases.
            data["user@example.com"]["task_mode"] = True
            data["user@example.com"]["modes_catalog"] = [
                {"id": "auto", "label": "Auto", "model_name": "", "display_name": "Auto", "locked": False},
                {"id": "deep", "label": "Thinking", "model_name": "Pro", "display_name": "Pro", "locked": False},
            ]
            # Task-specific catalog preserves Task lock status and Task-only models.
            data["user@example.com"]["task_modes_catalog"] = [
                {"id": "pro", "label": "Thinking", "model_name": "Pro", "display_name": "Pro", "locked": True, "has_lock": True},
                {"id": "task-only", "label": "Task Only", "model_name": "TaskOnly", "display_name": "TaskOnly", "locked": False},
            ]
            cache_file.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(config.normalize_model_id("deep"), "pro")
            self.assertEqual(
                config.available_models_for_mode("task"),
                [{"modelId": "taskonly", "name": "TaskOnly"}],
            )
            self.assertIsNotNone(config.cached_mode_entry("taskonly", mode="task"))
            self.assertIsNone(config.cached_mode_entry("taskonly", mode="chat"))

    def test_headed_minimized_and_concurrency_defaults(self) -> None:
        from agy_gemini.browser import chrome

        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in ("AGY_GEMINI_HEADLESS", "AGY_GEMINI_MAX_CONCURRENT", "AGY_GEMINI_NEW_TAB_COOLDOWN")
        }
        with mock.patch.dict(os.environ, clean_env, clear=True), \
             mock.patch.object(config, "CONFIG", self.tmp / "nonexistent.env"):
            self.assertFalse(config.headless_browser_enabled())
            self.assertEqual(config.max_concurrent_turns(), 5)
            self.assertEqual(config.new_tab_cooldown(), 6.0)

        # documented_keys() must not have duplicate keys
        doc_keys = [k for k, _ in config.documented_keys()]
        self.assertEqual(len(doc_keys), len(set(doc_keys)))

        # _launch_browser uses SW_SHOWNOACTIVATE + bottom-left position + anti-throttling flags by default
        # (never minimizing, so Windows DWM keeps document.visibilityState == "visible"),
        # omits SW_SHOWNOACTIVATE when visible=True, and never passes bogus --start-minimized.
        self.assertEqual(chrome.winplat.bottom_left_window_position(800, 600, area=(0, 0, 1920, 1040)), (0, 440))
        for vis, expect_no_activate in ((None, True), (True, False)):
            launched: list[tuple[list[str], dict]] = []
            with mock.patch.object(chrome, "browser_binary", return_value="chrome.exe"), \
                 mock.patch.object(chrome, "profile_dir", return_value=self.tmp / "prof"), \
                 mock.patch.object(chrome, "browser_args", return_value=[]), \
                 mock.patch.object(chrome.config, "headless_browser_enabled", return_value=False), \
                 mock.patch.object(chrome.config, "BROWSER_LOG", self.tmp / "browser.log"), \
                 mock.patch.object(chrome.config, "BROWSER_PID", self.tmp / "browser.pid"), \
                 mock.patch.object(chrome, "cdp_up", return_value=True), \
                 mock.patch.object(chrome, "minimize_window", return_value=True) as m_min, \
                 mock.patch.object(chrome.winplat, "work_area", return_value=(0, 0, 1920, 1040)), \
                 mock.patch.object(chrome.winplat, "popen_detached", side_effect=lambda cmd, _launched=launched, **kw: _launched.append((cmd, kw)) or mock.Mock(pid=1234)):
                chrome._launch_browser(visible=vis)
            self.assertEqual(len(launched), 1)
            cmd, kw = launched[0]
            self.assertNotIn("--headless", cmd)
            self.assertNotIn("--start-minimized", cmd)
            self.assertIn("--window-position=0,440", cmd)
            self.assertIn("--window-size=800,600", cmd)
            self.assertIn("--disable-backgrounding-occluded-windows", cmd)
            self.assertIn("--disable-renderer-backgrounding", cmd)
            self.assertIn("--disable-background-timer-throttling", cmd)
            self.assertIs(kw.get("hide_window"), False)
            self.assertEqual(kw.get("show_window"), chrome.winplat.SW_SHOWNOACTIVATE if expect_no_activate else None)
            self.assertIs(kw.get("breakaway"), True)
            self.assertEqual(m_min.call_count, 0)

    def test_mode_quota_message_detects_strong_quota_even_when_unlocked(self) -> None:
        self.assertEqual(
            config.mode_quota_message({"locked": False, "sublabel": "Limit resets 25 Dec, 9:38 pm"}),
            "Limit resets 25 Dec, 9:38 pm",
        )
        # Weak quota keywords still require locked=True to avoid false positives.
        self.assertEqual(
            config.mode_quota_message({"locked": False, "sublabel": "Higher usage limits"}),
            "",
        )
        self.assertEqual(
            config.mode_quota_message({"locked": True, "sublabel": "Session limit"}),
            "Session limit",
        )

    def test_config_env_settings_honored_without_os_environ_mutation(self) -> None:
        from agy_gemini.mcp import confinement, lifecycle, routes

        ro_dir = self.tmp / "protected-ro"
        ro_dir.mkdir()
        extra_bin = self.tmp / "extra-bin"
        extra_bin.mkdir()
        cfg_file = self.tmp / "config.env"
        srv_file = self.tmp / "server.env"
        cfg_file.write_text(
            f"AGY_GEMINI_READONLY={ro_dir}\n"
            "AGY_GEMINI_ALLOWED_HOSTS=cfg.example.test\n"
            f"AGY_GEMINI_PATH={extra_bin}\n",
            encoding="utf-8",
        )
        srv_file.write_text("", encoding="utf-8")

        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("AGY_GEMINI_READONLY", "AGY_GEMINI_ALLOWED_HOSTS", "AGY_GEMINI_PATH")
        }
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.object(config, "CONFIG", cfg_file),
            mock.patch.object(config, "SERVER_ENV", srv_file),
        ):
            self.assertEqual(config.setting("AGY_GEMINI_READONLY"), str(ro_dir))
            self.assertNotIn("AGY_GEMINI_READONLY", os.environ)

            _, _, readonly, _ = confinement.build_protection_lists(
                here=self.tmp / "app",
                state_dir=self.tmp / "state",
                full=True,
                client_profile="",
            )
            self.assertIn(os.path.normcase(os.path.realpath(str(ro_dir))), readonly)

            self.assertEqual(routes._route_setting("AGY_GEMINI_ALLOWED_HOSTS"), "cfg.example.test")
            srv_file.write_text("AGY_GEMINI_ALLOWED_HOSTS=srv.example.test\n", encoding="utf-8")
            self.assertEqual(routes._route_setting("AGY_GEMINI_ALLOWED_HOSTS"), "srv.example.test")
            with mock.patch.dict(os.environ, {"AGY_GEMINI_ALLOWED_HOSTS": "env.example.test"}):
                self.assertEqual(routes._route_setting("AGY_GEMINI_ALLOWED_HOSTS"), "env.example.test")

            child = lifecycle.server_env_for_child()
            self.assertEqual(child.get("AGY_GEMINI_PATH"), str(extra_bin))
            self.assertTrue(
                child.get("PATH", "").startswith(str(extra_bin) + os.pathsep)
                or child.get("PATH") == str(extra_bin)
            )
            self.assertNotIn("AGY_GEMINI_PATH", os.environ)

    def test_open_log_file_appends_for_inherited_child_process(self) -> None:
        import subprocess
        import sys

        log_path = self.tmp / "logs" / "child.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("existing-line-1\nexisting-line-2\n", encoding="utf-8")

        fd = config.open_log_file(log_path, 1024 * 1024)
        try:
            subprocess.run(
                [sys.executable, "-c", "print('child-appended-line')"],
                stdout=fd,
                stderr=fd,
                check=True,
            )
        finally:
            os.close(fd)

        content = log_path.read_text(encoding="utf-8")
        lines = [line.strip() for line in content.splitlines()]
        self.assertEqual(lines, ["existing-line-1", "existing-line-2", "child-appended-line"])

    def test_activity_ts_path_rejects_malformed_session_ids(self) -> None:
        act = self.tmp / "activity.jsonl"
        self.assertEqual(config.activity_ts_path("agyg-f9dab6ed920e", act), self.tmp / "activity-ts" / "agyg-f9dab6ed920e.ts")
        self.assertEqual(config.activity_ts_path("agyg-sub2", act), self.tmp / "activity-ts" / "agyg-sub2.ts")
        self.assertIsNone(config.activity_ts_path("agyg-0bdefeb11eb7c600066300dac22530052e0f141111506c:read_file", act))
        self.assertIsNone(config.activity_ts_path("../escape", act))
        self.assertIsNone(config.activity_ts_path("agyg-" + "a" * 40, act))
        self.assertIsNone(config.activity_ts_path("", act))


if __name__ == "__main__":
    unittest.main()
