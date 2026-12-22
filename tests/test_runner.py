"""Tests for agy_gemini.runtime.runner using tests/fake_bridge.py."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
from agy_gemini.browser import chrome
from agy_gemini.cli.main import TerminalSink
from agy_gemini.core import config
from agy_gemini.runtime import runner

FAKE_BRIDGE = [sys.executable, str(Path(__file__).with_name("fake_bridge.py"))]


class RecordingSink(runner.Sink):
    def __init__(self) -> None:
        self.progress_lines: list[str] = []
        self.starts: list[dict] = []
        self.ends: list[dict] = []
        self.answers: list[tuple[str, str | None]] = []
        self.failures: list[tuple[int, str, list[str], str]] = []

    async def progress(self, line: str) -> None:
        self.progress_lines.append(line)

    async def tool_start(self, rec: dict) -> None:
        self.starts.append(rec)

    async def tool_end(self, rec: dict) -> None:
        self.ends.append(rec)

    async def answer(self, text: str, chat: str | None) -> None:
        self.answers.append((text, chat))

    async def failed(self, code: int, hint: str, stderr_tail: list[str], partial: str) -> None:
        self.failures.append((code, hint, stderr_tail, partial))


class TestRunner(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agyg-run-"))
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.activity = self.tmp / "activity.jsonl"
        self.activity.write_text("", encoding="utf-8")
        # Avoid real 2s loopback TCP timeouts when runner.run_turn prewarms a tab in tests.
        prewarm_patch = mock.patch("agy_gemini.browser.chrome.prewarm_tab", return_value=False)
        prewarm_patch.start()
        self.addCleanup(prewarm_patch.stop)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_valid_sid_and_session_persistence(self) -> None:
        self.assertTrue(runner.valid_sid("agyg-abc123_XYZ"))
        self.assertFalse(runner.valid_sid("../evil"))
        self.assertFalse(runner.valid_sid(""))

        s = runner.Session(id="test-persist-1", cwd=str(self.ws), model="deep", started=True,
                           chat="https://gemini.google.com/app/1234", qids=["q1"])
        s.save()
        self.assertTrue(runner.Session.exists("test-persist-1"))
        loaded = runner.Session.load("test-persist-1")
        self.assertEqual(loaded.model, "deep")
        self.assertTrue(loaded.started)
        self.assertEqual(loaded.chat, "https://gemini.google.com/app/1234")
        self.assertEqual(loaded.qids, ["q1"])

    def test_run_turn_streams_activity_filters_plumbing_and_saves_history(self) -> None:
        sink = RecordingSink()
        cap = self.tmp / "capture.json"
        s = runner.Session(id="turn-ok-1", cwd=str(self.ws), model="fast", window="0")
        env_patch = {
            "AGY_FAKE_MODE": "answer",
            "AGY_FAKE_ACTIVITY": str(self.activity),
            "AGY_FAKE_CAPTURE": str(cap),
            "AGY_FAKE_QID": "q3",
            "AGY_GEMINI_ACTIVITY": str(self.activity),
        }
        with mock.patch.dict(os.environ, env_patch), \
             mock.patch.object(config, "BRIDGE_CMD", FAKE_BRIDGE), \
             mock.patch.object(config, "sandbox_root", return_value=str(self.ws)), \
             mock.patch.object(runner, "close_tab") as close_tab:
            reason = asyncio.run(runner.run_turn(s, "Hello Gemini", sink))

        self.assertEqual(reason, "end_turn")
        close_tab.assert_called_once()
        self.assertEqual(len(sink.answers), 1)
        self.assertIn("ANSWER from fake for: Hello Gemini", sink.answers[0][0])
        self.assertEqual(sink.answers[0][1], "https://gemini.google.com/app/abc123def456")
        # submit_answer and wait_for_question are filtered out; orphan end is ignored
        self.assertEqual([r["id"] for r in sink.starts], ["read1", "run1", "w1"])
        self.assertEqual([r["id"] for r in sink.ends], ["read1", "run1", "w1"])
        self.assertTrue(s.started)
        self.assertEqual(s.qids, ["q3"])
        captured = json.loads(cap.read_text(encoding="utf-8"))
        self.assertIn("--new", captured["argv"])
        self.assertEqual(captured["stdin"], "Hello Gemini")

    def test_run_turn_failure_reports_exit_code_and_hint(self) -> None:
        sink = RecordingSink()
        s = runner.Session(id="turn-fail-1", cwd=str(self.ws), model="deep", window="0")
        with mock.patch.dict(os.environ, {"AGY_FAKE_MODE": "fail", "AGY_FAKE_EXIT": "7",
                                          "AGY_GEMINI_ACTIVITY": str(self.activity)}), \
             mock.patch.object(config, "BRIDGE_CMD", FAKE_BRIDGE), \
             mock.patch.object(runner, "close_tab"):
            reason = asyncio.run(runner.run_turn(s, "Fail me", sink))

        self.assertEqual(reason, "end_turn")
        self.assertEqual(len(sink.failures), 1)
        code, hint, tail, partial = sink.failures[0]
        self.assertEqual(code, 7)
        self.assertIn("usage limit", hint)
        self.assertTrue(any("simulated failure" in line for line in tail))
        self.assertEqual(partial, "partial-out")

    def test_persistent_sessions_in_same_folder_resume_their_own_chat(self) -> None:
        first = runner.Session("persistent-first", str(self.ws))
        second = runner.Session("persistent-second", str(self.ws))
        capture = self.tmp / "resume.json"

        async def turns() -> None:
            await asyncio.gather(
                runner.run_turn(first, "First conversation", RecordingSink(), persistent_chat=True),
                runner.run_turn(second, "Second conversation", RecordingSink(), persistent_chat=True),
            )
            self.assertIsNotNone(first.chat)
            self.assertIsNotNone(second.chat)
            self.assertNotEqual(first.chat, second.chat)
            loaded = runner.Session.load(first.id, None)
            self.assertEqual(loaded.chat_account, "test@example.com")
            with mock.patch.dict(os.environ, {"AGY_FAKE_CAPTURE": str(capture)}):
                await runner.run_turn(loaded, "Follow-up", RecordingSink(), persistent_chat=True)
            self.assertEqual(loaded.chat, first.chat)

        with mock.patch.object(config, "BRIDGE_CMD", FAKE_BRIDGE), \
             mock.patch.dict(os.environ, {"AGY_GEMINI_ACTIVITY": str(self.activity)}), \
             mock.patch.object(runner, "close_tab"):
            asyncio.run(turns())
        data = json.loads(capture.read_text(encoding="utf-8"))
        argv = data["argv"]
        self.assertEqual(argv[argv.index("--resume-chat") + 1], first.chat)
        self.assertEqual(argv[argv.index("--account") + 1], "test@example.com")
        self.assertNotIn("--new", argv)
        self.assertNotIn("First conversation", data["stdin"])

    def test_persistent_chat_does_not_resume_unstarted_session(self) -> None:
        stale_url = "https://gemini.google.com/app/deadbeef00001111"
        s = runner.Session(
            id="persistent-unstarted",
            cwd=str(self.ws),
            started=False,
            chat=stale_url,
            chat_account="test@example.com",
        )
        s.save()
        capture = self.tmp / "unstarted.json"

        with mock.patch.object(config, "BRIDGE_CMD", FAKE_BRIDGE), \
             mock.patch.dict(os.environ, {"AGY_GEMINI_ACTIVITY": str(self.activity),
                                          "AGY_FAKE_CAPTURE": str(capture)}), \
             mock.patch.object(runner, "close_tab"):
            asyncio.run(runner.run_turn(s, "Retry after interrupted turn 1", RecordingSink(), persistent_chat=True))

        data = json.loads(capture.read_text(encoding="utf-8"))
        argv = data["argv"]
        self.assertNotIn("--resume-chat", argv)
        self.assertIn("--new", argv)
        loaded = runner.Session.load(s.id, None)
        self.assertTrue(loaded.started)
        self.assertNotEqual(loaded.chat, stale_url)
        self.assertEqual(loaded.chat_account, "test@example.com")

    def test_run_turn_cancel_stops_bridge(self) -> None:
        sink = RecordingSink()
        s = runner.Session(id="turn-cancel-1", cwd=str(self.ws), model="deep", window="0")

        async def scenario() -> str:
            task = asyncio.create_task(runner.run_turn(s, "Wait forever", sink))
            for _ in range(50):
                if s.proc is not None:
                    break
                await asyncio.sleep(0.05)
            runner.cancel(s)
            return await task

        with mock.patch.dict(os.environ, {"AGY_FAKE_MODE": "cancel",
                                          "AGY_GEMINI_ACTIVITY": str(self.activity)}), \
             mock.patch.object(config, "BRIDGE_CMD", FAKE_BRIDGE), \
             mock.patch.object(runner, "close_tab"):
            reason = asyncio.run(scenario())

        self.assertEqual(reason, "cancelled")

    def test_history_note_inlines_digest_and_respects_budget(self) -> None:
        d = self.ws / config.STATE_FOLDER
        (d / "questions").mkdir(parents=True)
        (d / "answers").mkdir(parents=True)
        (d / "questions" / "q1.md").write_text("First question " * 20, encoding="utf-8")
        (d / "answers" / "q1.md").write_text("First answer " * 40, encoding="utf-8")
        (d / "questions" / "q2.md").write_text("Second question", encoding="utf-8")
        (d / "answers" / "q2.md").write_text("Second answer", encoding="utf-8")
        s = runner.Session(id="hist-1", cwd=str(self.ws), model="deep", started=True, qids=["q1", "q2"])
        with mock.patch.object(config, "sandbox_roots", return_value=[("/workspace", str(self.ws))]), \
             mock.patch.object(config, "history_chars", return_value=200):
            note = runner.history_note(s)
        # Newest turn prioritized; older turn omitted with file reference
        self.assertIn("Second question", note)
        self.assertIn("Second answer", note)
        self.assertIn("q1.md", note)

        with mock.patch.object(config, "sandbox_roots", return_value=[("/workspace", str(self.ws))]), \
             mock.patch.object(config, "history_chars", return_value=0):
            paths_only = runner.history_note(s)
        self.assertNotIn("Second answer", paths_only)
        self.assertIn("questions/q2.md", paths_only)

    def test_belongs_to_exact_sid_and_no_untagged_broadcast(self) -> None:
        repo = str(self.ws)
        parent = str(self.tmp)
        runs = {"100-a": repo, "100-b": repo, "100-p": parent}
        tagged_a = {"sid": "a", "tool": "read_file", "args": {"path": str(self.ws / "a.py")}}
        tagged_b = {"sid": "b", "tool": "delegate_task", "args": {"task": "audit"}}
        untagged = {"tool": "read_file", "args": {"path": str(self.ws / "a.py")}}
        with mock.patch.object(runner, "active_runs", return_value=runs), \
             mock.patch.object(config, "sandbox_roots", return_value=[]):
            # Exact sid isolates parallel subagents on the exact same cwd
            self.assertTrue(runner.belongs_to(tagged_a, "100-a", repo, sid="a"))
            self.assertFalse(runner.belongs_to(tagged_a, "100-b", repo, sid="b"))
            self.assertFalse(runner.belongs_to(tagged_a, "100-p", parent, sid="p"))
            self.assertTrue(runner.belongs_to(tagged_b, "100-b", repo, sid="b"))
            self.assertFalse(runner.belongs_to(tagged_b, "100-a", repo, sid="a"))
            # Untagged records do NOT broadcast to tied siblings on the same cwd
            self.assertFalse(runner.belongs_to(untagged, "100-a", repo))
            self.assertFalse(runner.belongs_to(untagged, "100-b", repo))
            self.assertFalse(runner.belongs_to(untagged, "100-p", parent))
            # Unique longest cwd match still attributes untagged legacy records
            unique_runs = {"100-a": repo, "100-p": parent}
            self.assertTrue(runner.belongs_to(untagged, "100-a", repo, runs=unique_runs))
            self.assertFalse(runner.belongs_to(untagged, "100-p", parent, runs=unique_runs))

    def test_prune_idle_browser_restores_headless_after_verify_flag(self) -> None:
        flag = self.tmp / "verify-visible.flag"
        flag.write_text("123.0\n", encoding="utf-8")
        with mock.patch.object(config, "CACHE_DIR", self.tmp), \
             mock.patch.object(runner, "active_runs", return_value={}), \
             mock.patch.object(runner.chrome, "prune_idle_tabs"), \
             mock.patch.object(config, "headless_browser_enabled", return_value=True), \
             mock.patch.object(runner.chrome, "running_headless", return_value=False), \
             mock.patch.object(runner.chrome, "stop_browser") as m_stop:
            self.assertTrue(runner.prune_idle_browser())
        m_stop.assert_called_once()
        self.assertFalse(flag.exists())

    def test_runner_cancel_marks_cancelled_and_stops_web_ui(self) -> None:
        with mock.patch.object(config, "CANCEL_DIR", self.tmp / "cancelled"), \
             mock.patch.object(config, "ACTIVE_TABS_DIR", self.tmp / "active-tabs"):
            sess = runner.Session(id="agyg-runner-c1", cwd=str(self.ws))
            sess.chat = "https://gemini.google.com/app/1234567890ab"
            proc = mock.Mock(pid=999999, returncode=None)
            sess.proc = proc
            sess.run_key = "acp-run-c1"
            config.register_active_tab(sess.run_key, "TGT-1")

            stopped = threading.Event()

            def _fake_stop(chat_url, target_id=""):
                stopped.set()
                return 1

            with mock.patch.object(chrome, "stop_chat_tabs", side_effect=_fake_stop) as m_stop, \
                 mock.patch.object(runner.winplat, "kill_tree") as m_kill:
                runner.cancel(sess)
                stopped.wait(timeout=2.0)

            self.assertTrue(sess.cancelled)
            self.assertTrue(config.is_session_cancelled(sess.id))
            m_kill.assert_called_once_with(999999)
            m_stop.assert_called_once_with(chat_url=sess.chat, target_id="TGT-1")

            # Subsequent close_tab() must not issue a duplicate Stop CDP call
            with mock.patch.object(chrome, "stop_chat_tabs") as m_stop2, \
                 mock.patch.object(chrome, "close_chat_tabs", return_value=1):
                runner.close_tab(sess)
            m_stop2.assert_not_called()

    def test_extract_new_chat_command_and_terminal_sink_progress(self) -> None:
        self.assertEqual(runner.extract_new_chat_command("/new start fresh"), (True, "start fresh"))
        self.assertEqual(runner.extract_new_chat_command("  /new\npivot topic"), (True, "pivot topic"))
        self.assertEqual(runner.extract_new_chat_command("normal question"), (False, "normal question"))
        # TerminalSink must handle phase="progress" records from tail_activity without raising.
        asyncio.run(TerminalSink().tool_progress({"id": "t1", "tool": "run_command", "preview": "working..."}))

    def test_thought_level_and_chat_mode_persistence_and_cross_mode_notice(self) -> None:
        legacy_path = config.SESS_DIR / "legacy-no-tl.json"
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        legacy_path.write_text(json.dumps({"cwd": str(self.ws), "model": "fast", "started": True}), encoding="utf-8")
        with mock.patch.object(config, "current_default_thought_level", return_value="low"):
            legacy = runner.Session.load("legacy-no-tl")
        self.assertEqual(legacy.thought_level, "low")
        argv = runner._build_bridge_argv(legacy, "0", "300", persistent_chat=True, resume=None)
        self.assertEqual(argv[argv.index("--thought-level") + 1], "low")
        self.assertIn("--task", argv)
        chat_sess = runner.Session(id="chat-argv-1", cwd=str(self.ws), model="chat:fast", thought_level="high")
        self.assertFalse(chat_sess.task)
        chat_argv = runner._build_bridge_argv(chat_sess, "0", "300", persistent_chat=True, resume=None)
        self.assertNotIn("--task", chat_argv)
        self.assertEqual(chat_argv[chat_argv.index("--model") + 1], "chat:fast")

        chat_url = "https://gemini.google.com/app/abcdef0123456789"
        (config.SESS_DIR / "cm-legacy-task.json").write_text(
            json.dumps({"cwd": str(self.ws), "model": "fast", "started": True, "chat": chat_url}), encoding="utf-8",
        )
        self.assertEqual(runner.Session.load("cm-legacy-task").chat_mode, "task")
        (config.SESS_DIR / "cm-legacy-chat.json").write_text(
            json.dumps({"cwd": str(self.ws), "model": "chat:fast", "started": True, "chat": chat_url}), encoding="utf-8",
        )
        self.assertEqual(runner.Session.load("cm-legacy-chat").chat_mode, "chat")

        s = runner.Session(id="cm-persist", cwd=str(self.ws), model="chat:fast", started=True, chat=chat_url,
                           chat_mode="chat", chat_account="test@example.com")
        s.model = "task:deep"
        s.task = True
        s.save()
        self.assertEqual(runner.Session.load("cm-persist").chat_mode, "chat")

        def make_fake_bridge_script(name: str, stderr_lines: list[str]) -> list[str]:
            p = self.tmp / f"{name}.py"
            body = (
                "import sys\n"
                f"for ln in {stderr_lines!r}: print(ln, file=sys.stderr, flush=True)\n"
                f"print('[agy-gemini 12:00:01] chat: {chat_url}', file=sys.stderr, flush=True)\n"
                "print('[agy-gemini 12:00:01] chat account: test@example.com', file=sys.stderr, flush=True)\n"
                "print('ok')\n"
            )
            p.write_text(body, encoding="utf-8")
            return [sys.executable, str(p)]

        s_mode_log = runner.Session(id="cm-from-log", cwd=str(self.ws), model="task:deep")
        cmd_chat = make_fake_bridge_script("emit_chat", ["[agy-gemini 12:00:00] mode: Chat"])
        with mock.patch.object(config, "BRIDGE_CMD", cmd_chat), \
             mock.patch.dict(os.environ, {"AGY_GEMINI_ACTIVITY": str(self.activity)}), \
             mock.patch.object(runner, "close_tab"):
            asyncio.run(runner.run_turn(s_mode_log, "hi", RecordingSink(), persistent_chat=True))
        self.assertEqual(runner.Session.load("cm-from-log").chat_mode, "chat")

        s_fallback = runner.Session(id="cm-fallback", cwd=str(self.ws), model="task:fast")
        cmd_none = make_fake_bridge_script("emit_none", [])
        with mock.patch.object(config, "BRIDGE_CMD", cmd_none), \
             mock.patch.dict(os.environ, {"AGY_GEMINI_ACTIVITY": str(self.activity)}), \
             mock.patch.object(runner, "close_tab"):
            asyncio.run(runner.run_turn(s_fallback, "hi", RecordingSink(), persistent_chat=True))
        self.assertEqual(runner.Session.load("cm-fallback").chat_mode, "task")

        async def run_with_stub(sess: runner.Session, prompt: str = "follow-up") -> list[str]:
            sink = RecordingSink()
            async def fake_run(*_args, **_kwargs):
                return "end_turn", 0, [], "ok"
            with mock.patch.object(runner, "_run", side_effect=fake_run), \
                 mock.patch.object(runner, "_post_turn_housekeeping", return_value=None):
                await runner.run_turn(sess, prompt, sink, persistent_chat=True)
            return sink.progress_lines

        s_c2t = runner.Session(id="cm-c2t", cwd=str(self.ws), model="task:fast", started=True,
                               chat=chat_url, chat_mode="chat", chat_account="test@example.com")
        c2t_lines = asyncio.run(run_with_stub(s_c2t))
        self.assertTrue(any("Chat mode" in ln and "Task mode" in ln and "cannot switch" in ln for ln in c2t_lines))

        s_t2c = runner.Session(id="cm-t2c", cwd=str(self.ws), model="chat:deep", started=True,
                               chat=chat_url, chat_mode="task", chat_account="test@example.com")
        t2c_lines = asyncio.run(run_with_stub(s_t2c))
        self.assertTrue(any("Task mode" in ln and "Chat mode" in ln and "cannot switch" in ln for ln in t2c_lines))

        s_c2c = runner.Session(id="cm-c2c", cwd=str(self.ws), model="chat:deep", started=True,
                               chat=chat_url, chat_mode="chat", chat_account="test@example.com")
        self.assertEqual(asyncio.run(run_with_stub(s_c2c)), [])

        s_t2t = runner.Session(id="cm-t2t", cwd=str(self.ws), model="task:deep", started=True,
                               chat=chat_url, chat_mode="task", chat_account="test@example.com")
        self.assertEqual(asyncio.run(run_with_stub(s_t2t)), [])

        s_new = runner.Session(id="cm-new", cwd=str(self.ws), model="chat:fast", started=True,
                               chat=chat_url, chat_mode="chat", chat_account="test@example.com")
        asyncio.run(run_with_stub(s_new, "/new fresh"))
        self.assertEqual(s_new.chat_mode, "")

        s_max = runner.Session(id="cm-max", cwd=str(self.ws), model="task:fast", started=True,
                               chat=chat_url, chat_mode="task", chat_account="test@example.com", chat_turns=5)
        with mock.patch.object(config, "max_turns_per_chat", return_value=5):
            asyncio.run(run_with_stub(s_max))
        self.assertEqual(s_max.chat_mode, "")

        s_roll = runner.Session(id="cm-roll", cwd=str(self.ws), model="chat:fast", started=True,
                                chat=chat_url, chat_mode="chat", chat_account="test@example.com")
        roll_modes: list[str] = []
        async def fake_roll_run(sess, argv, *_args, **_kwargs):
            roll_modes.append(sess.chat_mode)
            return ("end_turn", 1, ["boom"], "") if len(roll_modes) == 1 else ("end_turn", 0, [], "ok")
        with mock.patch.object(runner, "_run", side_effect=fake_roll_run), \
             mock.patch.object(runner, "_post_turn_housekeeping", return_value=None):
            asyncio.run(runner.run_turn(s_roll, "retry", RecordingSink(), persistent_chat=True))
        self.assertEqual(roll_modes, ["chat", ""])
        self.assertEqual(s_roll.chat_mode, "")


if __name__ == "__main__":
    unittest.main()
