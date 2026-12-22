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

    def test_thought_level_validation_and_env_default(self) -> None:
        self.assertEqual(config.VALID_THOUGHT_LEVELS, ("low", "medium", "high"))
        self.assertEqual(config.valid_thought_level("MEDIUM"), "medium")
        self.assertEqual(config.valid_thought_level(" high "), "high")
        self.assertEqual(config.valid_thought_level("invalid"), "low")
        self.assertEqual(config.valid_thought_level(None), "low")
        with mock.patch.object(config, "child_env", return_value={"AGY_GEMINI_THOUGHT_LEVEL": "high"}):
            self.assertEqual(config.current_default_thought_level(), "high")
        with mock.patch.object(config, "child_env", return_value={"AGY_GEMINI_THOUGHT_LEVEL": "bogus"}):
            self.assertEqual(config.current_default_thought_level(), "low")

    def test_dynamic_acp_models_task_chat_split_and_future_models(self) -> None:
        cache_file = self.tmp / "accounts.json"
        data = {
            "user@example.com": {
                "task_mode": True,
                "task_mode_ids": ["fast", "deep"],
                "thinking_levels": [
                    {"value": "low", "name": "Low", "description": "Fast"},
                    {"value": "medium", "name": "Medium", "description": "Balanced"},
                    {"value": "high", "name": "High", "description": "Deep"},
                    {"value": "extra_high", "name": "Extra High", "description": "Max"},
                ],
                "modes_catalog": [
                    {"id": "auto", "label": "Auto", "model_name": "", "display_name": "Auto", "locked": False},
                    {"id": "fast", "label": "Everyday help", "model_name": "Helium", "display_name": "Helium (Everyday help)", "locked": False},
                    {"id": "deep", "label": "Deeper analysis", "model_name": "Neon", "display_name": "Neon (Deeper analysis)", "locked": False},
                    {"id": "code", "label": "Code & complex work", "model_name": "Carbon", "display_name": "Carbon (Code & complex work)", "locked": True, "has_lock": True},
                ],
            }
        }
        cache_file.write_text(json.dumps(data), encoding="utf-8")
        with mock.patch.object(config, "ACCOUNT_CACHE", cache_file), \
             mock.patch.object(config, "effective_setting", return_value=("", "default")), \
             mock.patch.object(config, "child_env", return_value={}):
            models = config.acp_models_for_account()
            self.assertEqual(models, [
                {"modelId": "chat:auto", "name": "Auto (Chat)"},
                {"modelId": "chat:fast", "name": "Helium (Chat)"},
                {"modelId": "chat:deep", "name": "Neon (Chat)"},
                {"modelId": "task:fast", "name": "Helium (Task)"},
                {"modelId": "task:deep", "name": "Neon (Task)"},
            ])
            self.assertEqual(config.current_default_acp_model(), "chat:auto")
            with mock.patch.object(config, "child_env", return_value={"AGY_GEMINI_MODEL": "task:fast"}):
                self.assertEqual(config.current_default_acp_model(), "task:fast")
            with mock.patch.object(config, "child_env", return_value={"AGY_GEMINI_MODEL": "deep"}):
                self.assertEqual(config.current_default_acp_model(), "deep")
            self.assertEqual(config.valid_thought_level("extra_high"), "extra_high")
            self.assertFalse(config.model_supports_thought_level("task:deep"))
            self.assertTrue(config.model_supports_thought_level("chat:deep"))
            self.assertFalse(config.model_supports_thought_level("chat:auto"))

            data["user@example.com"]["modes_catalog"][3]["locked"] = False
            data["user@example.com"]["task_mode_ids"] = ["code", "fast", "deep"]
            cache_file.write_text(json.dumps(data), encoding="utf-8")
            ids_unlocked = [m["modelId"] for m in config.acp_models_for_account()]
            self.assertEqual(
                ids_unlocked,
                ["chat:auto", "chat:fast", "chat:deep", "chat:code", "task:code", "task:fast", "task:deep"],
            )

            data["user@example.com"]["task_mode"] = False
            data["user@example.com"].pop("thinking_levels")
            cache_file.write_text(json.dumps(data), encoding="utf-8")
            models_no_task = config.acp_models_for_account()
            self.assertTrue(all(m["modelId"].startswith("chat:") for m in models_no_task))
            self.assertEqual(models_no_task[0]["modelId"], "chat:auto")
            self.assertEqual(config.current_default_acp_model(), "chat:auto")
            self.assertEqual([x["value"] for x in config.cached_thinking_levels()], ["low", "medium", "high"])


if __name__ == "__main__":
    unittest.main()
