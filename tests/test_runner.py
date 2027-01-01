"""Tests for agy_gemini.runtime.runner using tests/fake_bridge.py."""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
from agy_gemini.browser import chrome
from agy_gemini.cli.main import TerminalSink
from agy_gemini.core import config
from agy_gemini.runtime import runner
from tests.helpers import FAKE_BRIDGE, FakeProc, RecordingSink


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
        # Keep runner tests isolated from skills installed in the host user profile.
        skills_patch = mock.patch("agy_gemini.runtime.skills.discover_skills", return_value=[])
        skills_patch.start()
        self.addCleanup(skills_patch.stop)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_valid_sid_and_session_persistence(self) -> None:
        self.assertTrue(runner.valid_sid("agyg-abc123_XYZ"))
        self.assertFalse(runner.valid_sid("../evil"))
        self.assertFalse(runner.valid_sid(""))

        s = runner.Session(id="test-persist-1", cwd=str(self.ws), model="deep", mode="chat", thought_level="high",
                           started=True, chat="https://gemini.google.com/app/1234", qids=["q1"])
        s.save()
        self.assertTrue(runner.Session.exists("test-persist-1"))
        loaded = runner.Session.load("test-persist-1")
        self.assertEqual(loaded.model, "neon")
        self.assertEqual(loaded.mode, "chat")
        self.assertEqual(loaded.thought_level, "high")
        self.assertFalse(loaded.task)
        self.assertTrue(loaded.started)
        self.assertEqual(loaded.chat, "https://gemini.google.com/app/1234")
        self.assertEqual(loaded.qids, ["q1"])

        chat_argv = runner._build_bridge_argv(loaded, "0", "300", persistent_chat=True, resume=None)
        self.assertIn("--mode", chat_argv)
        self.assertEqual(chat_argv[chat_argv.index("--mode") + 1], "chat")
        self.assertEqual(chat_argv[chat_argv.index("--thought-level") + 1], "high")
        self.assertNotIn("--task", chat_argv)

        task_sess = runner.Session(id="test-persist-2", cwd=str(self.ws), model="helium", mode="task", thought_level="high")
        task_argv = runner._build_bridge_argv(task_sess, "0", "300", persistent_chat=True, resume=None)
        self.assertEqual(task_argv[task_argv.index("--mode") + 1], "task")
        self.assertIn("--task", task_argv)
        self.assertNotIn("--thought-level", task_argv)

        # Legacy session file without a 'mode' key maps to Task (when Task mode is enabled).
        legacy_path = config.SESS_DIR / "test-legacy-1.json"
        legacy_path.write_text(json.dumps({"cwd": str(self.ws), "model": "fast", "started": True}), encoding="utf-8")
        try:
            with mock.patch.object(config, "task_mode_enabled", return_value=True):
                legacy = runner.Session.load("test-legacy-1")
            self.assertEqual(legacy.mode, "task")
            self.assertTrue(legacy.task)
        finally:
            legacy_path.unlink(missing_ok=True)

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

    def test_run_turn_injects_available_skills_preamble_on_fresh_chat(self) -> None:
        from agy_gemini.runtime import skills

        sink = RecordingSink()
        cap = self.tmp / "capture-skills.json"
        sk_dir = self.ws / ".agents" / "skills" / "demo"
        sk_dir.mkdir(parents=True)
        sk_file = sk_dir / "SKILL.md"
        sk_file.write_text("---\nname: demo\ndescription: Demo skill\n---\nBody\n", encoding="utf-8")
        fake_skill = skills.Skill(
            name="demo",
            description="Demo skill",
            skill_file=sk_file,
            root_dir=sk_dir,
            scope="project",
            source_root=sk_dir.parent,
        )
        s = runner.Session(id="turn-sk-1", cwd=str(self.ws), model="fast", window="0")
        env_patch = {
            "AGY_FAKE_MODE": "answer",
            "AGY_FAKE_ACTIVITY": str(self.activity),
            "AGY_FAKE_CAPTURE": str(cap),
            "AGY_FAKE_QID": "q1",
            "AGY_GEMINI_ACTIVITY": str(self.activity),
        }
        with mock.patch.dict(os.environ, env_patch), \
             mock.patch.object(config, "BRIDGE_CMD", FAKE_BRIDGE), \
             mock.patch.object(config, "sandbox_root", return_value=str(self.ws)), \
             mock.patch("agy_gemini.runtime.skills.discover_skills", return_value=[fake_skill]), \
             mock.patch.object(runner, "close_tab"):
            reason = asyncio.run(runner.run_turn(s, "Hello with skills", sink))

        self.assertEqual(reason, "end_turn")
        captured = json.loads(cap.read_text(encoding="utf-8"))
        self.assertIn("[Available Skills]", captured["stdin"])
        self.assertIn("demo: Demo skill", captured["stdin"])
        self.assertIn("[Current User Request]\nHello with skills", captured["stdin"])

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
        import time

        flag = self.tmp / "verify-visible.flag"
        # 1. Recent verification stays visible during cooldown window.
        flag.write_text(f"{time.time():.3f}\n", encoding="utf-8")
        with mock.patch.object(config, "CACHE_DIR", self.tmp), \
             mock.patch.object(config, "verify_visible_cooldown_seconds", return_value=900), \
             mock.patch.object(runner, "active_runs", return_value={}), \
             mock.patch.object(runner.chrome, "prune_idle_tabs"), \
             mock.patch.object(config, "headless_browser_enabled", return_value=True), \
             mock.patch.object(runner.chrome, "running_headless", return_value=False), \
             mock.patch.object(runner.chrome, "stop_browser") as m_stop_recent:
            self.assertTrue(runner.prune_idle_browser())
        m_stop_recent.assert_not_called()
        self.assertTrue(flag.exists())

        # 2. Expired cooldown stops visible Chrome and removes the flag.
        flag.write_text("123.0\n", encoding="utf-8")
        with mock.patch.object(config, "CACHE_DIR", self.tmp), \
             mock.patch.object(config, "verify_visible_cooldown_seconds", return_value=900), \
             mock.patch.object(runner, "active_runs", return_value={}), \
             mock.patch.object(runner.chrome, "prune_idle_tabs"), \
             mock.patch.object(config, "headless_browser_enabled", return_value=True), \
             mock.patch.object(runner.chrome, "running_headless", return_value=False), \
             mock.patch.object(runner.chrome, "stop_browser") as m_stop:
            self.assertTrue(runner.prune_idle_browser())
        m_stop.assert_called_once()
        self.assertFalse(flag.exists())

        # 3. Dead Chrome (running_headless is None) clears stale browser.pid and flag immediately.
        flag.write_text(f"{time.time():.3f}\n", encoding="utf-8")
        pid_file = self.tmp / "browser.pid"
        pid_file.write_text("999999", encoding="utf-8")
        with mock.patch.object(config, "CACHE_DIR", self.tmp), \
             mock.patch.object(config, "BROWSER_PID", pid_file), \
             mock.patch.object(runner, "active_runs", return_value={}), \
             mock.patch.object(runner.chrome, "prune_idle_tabs"), \
             mock.patch.object(config, "headless_browser_enabled", return_value=True), \
             mock.patch.object(runner.chrome, "running_headless", return_value=None), \
             mock.patch.object(runner.chrome.winplat, "pid_alive", return_value=False), \
             mock.patch.object(runner.chrome, "stop_browser") as m_stop2:
            self.assertTrue(runner.prune_idle_browser())
        m_stop2.assert_not_called()
        self.assertFalse(flag.exists())
        self.assertFalse(pid_file.exists())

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

            def _fake_stop(chat_url, target_id="", abort=None):
                stopped.set()
                return 1

            with mock.patch.object(chrome, "stop_chat_tabs", side_effect=_fake_stop) as m_stop, \
                 mock.patch.object(runner.winplat, "kill_tree") as m_kill:
                runner.cancel(sess)
                stopped.wait(timeout=2.0)

            self.assertTrue(sess.cancelled)
            self.assertTrue(config.is_session_cancelled(sess.id))
            m_kill.assert_called_once_with(999999)
            m_stop.assert_called_once()
            self.assertEqual(m_stop.call_args.kwargs["chat_url"], sess.chat)
            self.assertEqual(m_stop.call_args.kwargs["target_id"], "TGT-1")
            self.assertIsInstance(m_stop.call_args.kwargs["abort"], threading.Event)

            # Subsequent close_tab() must not issue a duplicate Stop CDP call
            with mock.patch.object(chrome, "stop_chat_tabs") as m_stop2, \
                 mock.patch.object(chrome, "close_chat_tabs", return_value=1):
                runner.close_tab(sess)
            m_stop2.assert_not_called()

    def test_extract_new_chat_command_and_terminal_sink_output(self) -> None:
        self.assertEqual(runner.extract_new_chat_command("/new start fresh"), (True, "start fresh"))
        self.assertEqual(runner.extract_new_chat_command("  /new\npivot topic"), (True, "pivot topic"))
        self.assertEqual(runner.extract_new_chat_command("normal question"), (False, "normal question"))

        async def _exercise_sink(sink: TerminalSink) -> None:
            await sink.progress("[agy-gemini 10:00:00] q1: working")
            await sink.tool_start({"id": "t1", "tool": "read_file", "args": {"path": "a.py"}})
            await sink.tool_progress({"id": "t1", "tool": "read_file", "preview": "reading..."})
            await sink.tool_end({"id": "t1", "tool": "read_file", "ok": True})
            await sink.usage_update({"est_tokens": 1000})
            await sink.answer("final reply", None)
            await sink.failed(2, "timed out", [], "")

        out_buf, err_buf = io.StringIO(), io.StringIO()
        sink = TerminalSink()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            asyncio.run(_exercise_sink(sink))
        self.assertEqual(out_buf.getvalue(), "final reply\n")
        self.assertIn("q1: working", err_buf.getvalue())
        self.assertIn("read  a.py", err_buf.getvalue())
        self.assertIn("ok", err_buf.getvalue())
        self.assertIn("bridge failed (exit 2: timed out)", err_buf.getvalue())
        self.assertEqual(sink.exit_code, 2)

        q_out, q_err = io.StringIO(), io.StringIO()
        quiet_sink = TerminalSink(quiet=True)
        with redirect_stdout(q_out), redirect_stderr(q_err):
            asyncio.run(_exercise_sink(quiet_sink))
        self.assertEqual(q_out.getvalue(), "final reply\n")
        self.assertNotIn("q1: working", q_err.getvalue())
        self.assertIn("bridge failed (exit 2: timed out)", q_err.getvalue())

    def test_history_note_includes_compaction_plan_pinned_and_interrupted(self) -> None:
        d = self.ws / config.STATE_FOLDER
        (d / "questions").mkdir(parents=True)
        (d / "answers").mkdir(parents=True)
        (d / "compactions").mkdir(parents=True)
        (d / "questions" / "q1.md").write_text("Complete all 3 phases autonomously.", encoding="utf-8")
        (d / "answers" / "q1.md").write_text("Starting phase 1.", encoding="utf-8")
        (d / "questions" / "q8.md").write_text("Interrupted turn question", encoding="utf-8")
        # No answer file for q8 -> should be marked interrupted
        s = runner.Session(
            id="hist-rich-1",
            cwd=str(self.ws),
            model="deep",
            started=True,
            qids=["q1", "q2", "q3", "q4", "q5", "q6", "q7", "q8"],
            pinned_qids=["q1"],
            plan=[
                {"content": "Phase 1", "status": "completed", "priority": "high"},
                {"content": "Phase 2", "status": "in_progress", "priority": "high"},
                {"content": "Phase 3", "status": "pending", "priority": "high"},
            ],
        )
        with mock.patch.object(config, "history_chars", return_value=4000):
            note = runner.history_note(s)
        self.assertIn("[Active Plan]", note)
        self.assertIn("- [pending] Phase 3", note)
        self.assertIn("[Pinned User Instructions]", note)
        self.assertIn("Complete all 3 phases autonomously.", note)
        self.assertIn("(interrupted before answer)", note)

        # With a compaction checkpoint, compacted summary is included and uncompacted qids are sliced.
        runner.compaction_path(s).write_text("## Objective\nFinish all 3 phases.", encoding="utf-8")
        s.compacted_through_qid = "q7"
        with mock.patch.object(config, "history_chars", return_value=4000):
            note2 = runner.history_note(s)
        self.assertIn("[Compacted Session Context]", note2)
        self.assertIn("Finish all 3 phases.", note2)
        self.assertIn("Interrupted turn question", note2)
        self.assertNotIn("[Pinned User Instructions]", note2)  # q1 is already covered by compaction

        # reset_session_context clears compaction file, plan, pinned_qids, chat_mode
        runner.reset_session_context(s)
        self.assertFalse(runner.compaction_path(s).exists())
        self.assertEqual(s.plan, [])
        self.assertEqual(s.pinned_qids, [])
        self.assertEqual(s.chat_mode, "")

    def test_deferred_mode_switch_rolls_over_on_next_turn(self) -> None:
        s = runner.Session(
            id="mode-rollover-1",
            cwd=str(self.ws),
            mode="chat",
            model="auto",
            started=True,
            chat="https://gemini.google.com/app/1111222233334444",
            chat_account="test@example.com",
            chat_mode="task",
            chat_turns=5,
            qids=["q1"],
        )
        s.save()
        sink = RecordingSink()
        capture = self.tmp / "mode_rollover.json"
        with mock.patch.object(config, "BRIDGE_CMD", FAKE_BRIDGE), \
             mock.patch.dict(os.environ, {"AGY_GEMINI_ACTIVITY": str(self.activity), "AGY_FAKE_CAPTURE": str(capture)}), \
             mock.patch.object(runner, "close_tab"):
            reason = asyncio.run(runner.run_turn(s, "Continue in chat mode", sink, persistent_chat=True))
        self.assertEqual(reason, "end_turn")
        self.assertTrue(any("switching Gemini mode (task -> chat)" in line for line in sink.progress_lines))
        self.assertEqual(s.chat_mode, "chat")
        self.assertEqual(s.chat_turns, 1)
        self.assertIn("https://gemini.google.com/app/1111222233334444", s.prior_chats)
        captured = json.loads(capture.read_text(encoding="utf-8"))
        self.assertIn("--new", captured["argv"])
        self.assertNotIn("--resume-chat", captured["argv"])

    def test_pinned_qids_ignores_delegate_callbacks(self) -> None:
        s = runner.Session(id="pin-test-1", cwd=str(self.ws))
        runner.record_pinned_qid(s, "q1", "Complete all 3 phases")
        runner.record_pinned_qid(s, "q2", 'Delegated task "Review phase 1" [completed]')
        runner.record_pinned_qid(s, "q3", "Also fix tests")
        self.assertEqual(s.pinned_qids, ["q1", "q3"])

    def test_phase1_review_regressions(self) -> None:
        d = self.ws / config.STATE_FOLDER
        (d / "questions").mkdir(parents=True)
        (d / "answers").mkdir(parents=True)
        (d / "questions" / "q1.md").write_text("Old goal before compaction", encoding="utf-8")
        (d / "answers" / "q1.md").write_text("Old answer", encoding="utf-8")
        (d / "questions" / "q2.md").write_text("After reset question", encoding="utf-8")
        (d / "answers" / "q2.md").write_text("After reset answer", encoding="utf-8")

        # Bug 2: missing compaction file must NOT hide turns through compacted_through_qid.
        s = runner.Session(
            id="reg-missing-comp",
            cwd=str(self.ws),
            started=True,
            qids=["q1"],
            compacted_through_qid="q1",
        )
        with mock.patch.object(config, "history_chars", return_value=2000):
            note = runner.history_note(s)
        self.assertIn("Old goal before compaction", note)

        # Bug 3: /new sets reset_through_qid and persists, hiding pre-/new qids from future rollovers.
        s2 = runner.Session(id="reg-reset-cutoff", cwd=str(self.ws), started=True, qids=["q1"])
        s2.save()
        runner.reset_session_context(s2, persist=True)
        reloaded = runner.Session.load("reg-reset-cutoff")
        self.assertEqual(reloaded.reset_through_qid, "q1")
        reloaded.qids.append("q2")
        with mock.patch.object(config, "history_chars", return_value=2000):
            note2 = runner.history_note(reloaded)
        self.assertNotIn("Old goal before compaction", note2)
        self.assertIn("After reset question", note2)

        # Bug 1: failed rollover turn does NOT persist dead chat URL or stale chat_account.
        s3 = runner.Session(
            id="reg-fail-rollover",
            cwd=str(self.ws),
            mode="chat",
            started=True,
            chat="https://gemini.google.com/app/aaaabbbbccccdddd",
            chat_account="old@example.com",
            chat_mode="task",
            chat_turns=5,
            qids=["q1"],
        )
        s3.save()
        with mock.patch.object(config, "BRIDGE_CMD", FAKE_BRIDGE), \
             mock.patch.dict(os.environ, {"AGY_FAKE_MODE": "fail", "AGY_FAKE_EXIT": "1",
                                          "AGY_FAKE_QID": "q2", "AGY_GEMINI_ACTIVITY": str(self.activity)}), \
             mock.patch.object(runner, "close_tab"):
            asyncio.run(runner.run_turn(s3, "Trigger rollover fail", RecordingSink(), persistent_chat=True))
        reloaded3 = runner.Session.load("reg-fail-rollover")
        self.assertIsNone(reloaded3.chat)
        self.assertIsNone(reloaded3.chat_account)

    def test_acquire_concurrency_slot_waits_and_respects_cancel(self) -> None:
        sess = runner.Session(id="agyg-conc-1", cwd=str(self.ws))
        sess.run_key = f"{os.getpid()}-agyg-conc-1"
        marker = self.tmp / "active" / sess.run_key
        sink = RecordingSink()
        # First two polls see 2/2 active turns (notified only once), third poll sees 1/2 (plus self) and acquires.
        calls = iter([
            {"1-a": str(self.ws), "2-b": str(self.ws)},
            {"1-a": str(self.ws), "2-b": str(self.ws), sess.run_key: str(self.ws)},
            {"1-a": str(self.ws), sess.run_key: str(self.ws)},
        ])
        with mock.patch.object(config, "CACHE_DIR", self.tmp), \
             mock.patch.object(config, "max_concurrent_turns", return_value=2), \
             mock.patch.object(runner, "active_runs", side_effect=lambda: next(calls)), \
             mock.patch.object(runner.asyncio, "sleep", new=mock.AsyncMock(return_value=None)):
            acquired = asyncio.run(runner._acquire_concurrency_slot(sess, marker, sink))
        self.assertTrue(acquired)
        self.assertTrue(marker.exists())
        wait_msgs = [p for p in sink.progress_lines if "waiting for a free slot (2/2 active turns)" in p]
        self.assertEqual(len(wait_msgs), 1)

        # limit <= 0 disables throttling immediately
        sess0 = runner.Session(id="agyg-conc-0", cwd=str(self.ws))
        sess0.run_key = f"{os.getpid()}-agyg-conc-0"
        marker0 = self.tmp / "active" / sess0.run_key
        with mock.patch.object(config, "CACHE_DIR", self.tmp), \
             mock.patch.object(config, "max_concurrent_turns", return_value=0):
            self.assertTrue(asyncio.run(runner._acquire_concurrency_slot(sess0, marker0, RecordingSink())))
        self.assertTrue(marker0.exists())

        # Cancelling while waiting returns False without creating the marker.
        sess2 = runner.Session(id="agyg-conc-2", cwd=str(self.ws))
        sess2.run_key = f"{os.getpid()}-agyg-conc-2"
        marker2 = self.tmp / "active" / sess2.run_key

        async def _cancel_on_sleep(_delay: float) -> None:
            sess2.cancelled = True

        with mock.patch.object(config, "CACHE_DIR", self.tmp), \
             mock.patch.object(config, "max_concurrent_turns", return_value=1), \
             mock.patch.object(runner, "active_runs", return_value={"1-a": str(self.ws)}), \
             mock.patch.object(runner.asyncio, "sleep", side_effect=_cancel_on_sleep):
            acquired2 = asyncio.run(runner._acquire_concurrency_slot(sess2, marker2, RecordingSink()))
        self.assertFalse(acquired2)
        self.assertFalse(marker2.exists())

    def test_client_instructions_and_external_mcp_preamble(self) -> None:
        from agy_gemini.runtime import compaction

        # 1. split_client_instructions handles <user_request>-wrapped and leading XML blocks.
        wrapped = (
            "<t3_code_instructions>\nMode: Default\n</t3_code_instructions>\n\n"
            "<user_request>\nFix the build\n</user_request>\n\n"
            "<runtime_info>T3 harness</runtime_info>"
        )
        wrapper, user_text = compaction.split_client_instructions(wrapped)
        self.assertIn("<t3_code_instructions>", wrapper)
        self.assertIn("<runtime_info>T3 harness</runtime_info>", wrapper)
        self.assertEqual(user_text, "Fix the build")

        lead_only = "<t3_code_instructions>Default</t3_code_instructions>\n<pull_request_linking>link</pull_request_linking>\nFix bug"
        wrapper2, user_text2 = compaction.split_client_instructions(lead_only)
        self.assertIn("<t3_code_instructions>", wrapper2)
        self.assertIn("<pull_request_linking>", wrapper2)
        self.assertEqual(user_text2, "Fix bug")
        self.assertEqual(compaction.split_client_instructions("Plain prompt"), ("", "Plain prompt"))
        prose_mention = "Please check how <user_request>foo</user_request> is parsed in compaction.py"
        self.assertEqual(compaction.split_client_instructions(prose_mention), ("", prose_mention))

        # 3. strip_injected_history strips new preamble headers and read_turn_texts unwraps <user_request>.
        injected = (
            "[Client Instructions]\n<t3_code_instructions>Default</t3_code_instructions>\n\n"
            "[Attached External MCP Servers]\nAvailable via mcp_search / mcp_call: cloudflare, neon\n\n"
            "[Current User Request]\nActual follow-up"
        )
        self.assertEqual(compaction.strip_injected_history(injected), "Actual follow-up")
        d = self.ws / config.STATE_FOLDER
        (d / "questions").mkdir(parents=True, exist_ok=True)
        (d / "answers").mkdir(parents=True, exist_ok=True)
        (d / "questions" / "q1.md").write_text(
            "[Attached External MCP Servers]\nAvailable via mcp_search / mcp_call: neon\n\n[Current User Request]\n" + wrapped,
            encoding="utf-8",
        )
        (d / "answers" / "q1.md").write_text("Done.", encoding="utf-8")
        self.assertEqual(compaction.read_turn_texts(d, "q1"), ("Fix the build", "Done."))

        # 4. _external_mcp_server_names filters out native client servers and honors PROXY_DIRECT_SERVERS.
        s = runner.Session(
            id="agyg-inst-1",
            cwd=str(self.ws),
            client_kind="t3",
            mcp_servers=[
                {"name": "t3-code", "url": "http://127.0.0.1:9000/mcp"},
                {"name": "neon", "url": "https://mcp.neon.tech/mcp"},
                {"name": "cloudflare", "url": "https://docs.mcp.cloudflare.com/mcp"},
            ],
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PROXY_DIRECT_SERVERS", None)
            self.assertEqual(runner._external_mcp_server_names(s), ["cloudflare", "neon"])
        with mock.patch.dict(os.environ, {"PROXY_DIRECT_SERVERS": "all"}):
            self.assertEqual(runner._external_mcp_server_names(s), [])
        with mock.patch.dict(os.environ, {"PROXY_DIRECT_SERVERS": "none"}):
            self.assertEqual(runner._external_mcp_server_names(s), ["cloudflare", "neon", "t3-code"])
        with mock.patch.dict(os.environ, {"PROXY_DIRECT_SERVERS": "t3_code,neon"}):
            self.assertEqual(runner._external_mcp_server_names(s), ["cloudflare"])

        # 5. End-to-end _run stdin verification: Turn 1 captures client_instructions without duplicating,
        #    resumed turn skips preamble, and post-compaction fresh thread re-injects client_instructions + external MCPs.
        captured: list[str] = []

        async def _fake_exec(*_a, **_kw):
            return FakeProc(stdout=b"OK\n", rc=0, pid=12345, stdin_captured=captured)

        async def _fake_tail(*_a, **_kw):
            return None

        with mock.patch.object(runner.asyncio, "create_subprocess_exec", side_effect=_fake_exec), \
             mock.patch.object(runner, "tail_activity", side_effect=_fake_tail):
            # Turn 1 (fresh thread with inline client instructions):
            asyncio.run(runner._run(s, ["fake"], 0, wrapped, "0", RecordingSink(), persistent_chat=True, resume=None))
            self.assertIn("<t3_code_instructions>", s.client_instructions)
            self.assertIn("[Attached External MCP Servers]\nAvailable via mcp_search / mcp_call: cloudflare, neon", captured[-1])
            self.assertNotIn("[Client Instructions]", captured[-1])
            self.assertEqual(captured[-1].count("<t3_code_instructions>"), 1)

            # Session save/load preserves client_instructions on disk.
            s.save()
            reloaded = runner.Session.load(s.id, str(self.ws))
            self.assertEqual(reloaded.client_instructions, s.client_instructions)

            # Resumed turn sends only raw prompt (no preamble).
            asyncio.run(runner._run(s, ["fake"], 0, "Next step", "0", RecordingSink(), persistent_chat=True, resume="https://gemini.google.com/app/aaa"))
            self.assertEqual(captured[-1], "Next step")

            # Post-compaction fresh thread re-injects [Client Instructions] + [Attached External MCP Servers] + [Compacted Session Context].
            compaction.checkpoint_path(str(self.ws), s.id).parent.mkdir(parents=True, exist_ok=True)
            compaction.checkpoint_path(str(self.ws), s.id).write_text("## Completed Work\nDid step 1.", encoding="utf-8")
            s.started = True
            s.chat = None
            s.compacted_at = "2026-12-25T12:00:00+00:00"
            s.compacted_through_qid = "q1"
            asyncio.run(runner._run(s, ["fake"], 0, "Continue after compact", "0", RecordingSink(), persistent_chat=True, resume=None))
            post_compact = captured[-1]
            self.assertIn("[Client Instructions]\n<t3_code_instructions>", post_compact)
            self.assertIn("<runtime_info>T3 harness</runtime_info>", post_compact)
            self.assertIn("[Attached External MCP Servers]\nAvailable via mcp_search / mcp_call: cloudflare, neon", post_compact)
            self.assertIn("[Compacted Session Context]\n## Completed Work\nDid step 1.", post_compact)
            self.assertTrue(post_compact.endswith("[Current User Request]\nContinue after compact"))

    def test_turn1_cancel_preserves_chat_and_tab_and_passes_stop_if_busy_on_steer(self) -> None:
        s = runner.Session(id="agyg-steer-t1", cwd=str(self.ws), account="u@example.com")
        s.run_key = "run-steer-1"
        chat_url = "https://gemini.google.com/app/abcdef123456"
        chat_stderr = [
            b"[agy-gemini q1] chat account: u@example.com\n",
            f"[agy-gemini q1] chat: {chat_url}\n".encode(),
            b"",
        ]
        stop_finished = threading.Event()

        async def _fake_exec(*_a, **_kw):
            return FakeProc(stderr_lines=chat_stderr, rc=1, pid=77777, on_wait=lambda: runner.cancel(s))

        async def _fake_tail(*_a, **_kw):
            return None

        def _fake_stop(chat_url=None, target_id="", abort=None):
            stop_finished.set()
            return 1

        with mock.patch.object(runner.asyncio, "create_subprocess_exec", side_effect=_fake_exec), \
             mock.patch.object(runner, "tail_activity", side_effect=_fake_tail), \
             mock.patch.object(runner.winplat, "kill_tree"), \
             mock.patch.object(chrome, "stop_chat_tabs", side_effect=_fake_stop) as m_stop, \
             mock.patch.object(chrome, "record_session_tab") as m_rec, \
             mock.patch.object(runner, "close_tab") as m_close, \
             mock.patch.object(runner.chats, "enqueue_chat") as m_del, \
             mock.patch.object(config, "active_tab_for_run", return_value="TGT-STEER"), \
             mock.patch.object(config, "keep_session_tab_enabled", return_value=True):
            status, *_ = asyncio.run(
                runner._run(s, ["fake"], 0, "Long task", "0", RecordingSink(), persistent_chat=True, resume=None)
            )

        self.assertEqual(status, "cancelled")
        self.assertTrue(stop_finished.is_set())
        m_stop.assert_called_once()
        self.assertEqual(m_stop.call_args.kwargs["target_id"], "TGT-STEER")
        m_close.assert_not_called()
        m_del.assert_not_called()
        m_rec.assert_called_once_with(chat_url, "TGT-STEER")
        self.assertEqual(s.chat, chat_url)
        self.assertTrue(s.started)
        self.assertEqual(s.chat_account, "u@example.com")
        self.assertTrue(s.last_turn_cancelled)
        self.assertGreater(s.last_turn_ts, 0.0)

        # Persisted state reloads with last_turn_cancelled=True and emits --stop-if-busy on next turn
        reloaded = runner.Session.load(s.id, str(self.ws))
        self.assertEqual(reloaded.chat, chat_url)
        self.assertTrue(reloaded.started)
        self.assertTrue(reloaded.last_turn_cancelled)
        argv = runner._build_bridge_argv(reloaded, "0", "900", persistent_chat=True, resume=reloaded.chat)
        self.assertIn("--resume-chat", argv)
        self.assertIn("--stop-if-busy", argv)

        # Non-cancel failure (e.g. timeout code=2) clears last_turn_cancelled on disk
        async def _fake_timeout_exec(*_a, **_kw):
            return FakeProc(stderr_lines=[b""], rc=2, pid=77778)

        reloaded.cancelled = False
        with mock.patch.object(runner.asyncio, "create_subprocess_exec", side_effect=_fake_timeout_exec), \
             mock.patch.object(runner, "tail_activity", side_effect=_fake_tail), \
             mock.patch.object(runner, "close_tab"):
            asyncio.run(
                runner._run(reloaded, ["fake"], 0, "Steered", "0", RecordingSink(), persistent_chat=True, resume=chat_url)
            )
        self.assertFalse(reloaded.last_turn_cancelled)
        self.assertFalse(runner.Session.load(s.id, str(self.ws)).last_turn_cancelled)

        # Turn 1 cancel with keep_session_tab_enabled=False closes only active_tid synchronously
        s2 = runner.Session(id="agyg-steer-t2", cwd=str(self.ws), account="u@example.com")
        s2.run_key = "run-steer-2"
        closed_targets: list[str] = []

        async def _fake_exec2(*_a, **_kw):
            return FakeProc(stderr_lines=chat_stderr, rc=1, pid=77779, on_wait=lambda: setattr(s2, "cancelled", True))

        with mock.patch.object(runner.asyncio, "create_subprocess_exec", side_effect=_fake_exec2), \
             mock.patch.object(runner, "tail_activity", side_effect=_fake_tail), \
             mock.patch.object(chrome, "stop_chat_tabs", return_value=1), \
             mock.patch.object(chrome, "close_chat_tabs") as m_close_chat, \
             mock.patch.object(chrome, "close_cdp_target", side_effect=lambda tid: closed_targets.append(tid) or True), \
             mock.patch.object(config, "active_tab_for_run", return_value="TGT-ONLY"), \
             mock.patch.object(config, "keep_session_tab_enabled", return_value=False):
            asyncio.run(
                runner._run(s2, ["fake"], 0, "Task 2", "0", RecordingSink(), persistent_chat=True, resume=None, defer_housekeeping=True)
            )
        self.assertEqual(closed_targets, ["TGT-ONLY"])
        m_close_chat.assert_not_called()
        self.assertEqual(s2.chat, chat_url)

        # Turn 1 cancel BEFORE any chat URL exists wipes chat and closes tab
        s3 = runner.Session(id="agyg-steer-t3", cwd=str(self.ws), account="u@example.com")
        s3.run_key = "run-steer-3"
        closed_t3: list[str] = []

        async def _fake_exec3(*_a, **_kw):
            return FakeProc(stderr_lines=[b""], rc=1, pid=77780, on_wait=lambda: setattr(s3, "cancelled", True))

        with mock.patch.object(runner.asyncio, "create_subprocess_exec", side_effect=_fake_exec3), \
             mock.patch.object(runner, "tail_activity", side_effect=_fake_tail), \
             mock.patch.object(chrome, "stop_chat_tabs", return_value=0), \
             mock.patch.object(chrome, "close_chat_tabs", return_value=0), \
             mock.patch.object(chrome, "close_cdp_target", side_effect=lambda tid: closed_t3.append(tid) or True), \
             mock.patch.object(config, "active_tab_for_run", return_value="TGT-EARLY"), \
             mock.patch.object(config, "keep_session_tab_enabled", return_value=True):
            asyncio.run(
                runner._run(s3, ["fake"], 0, "Early cancel", "0", RecordingSink(), persistent_chat=True, resume=None, defer_housekeeping=True)
            )
        self.assertIsNone(s3.chat)
        self.assertEqual(closed_t3, ["TGT-EARLY"])

    def test_chat_busy_exit_does_not_rollover_or_clear_last_turn_cancelled(self) -> None:
        chat_url = "https://gemini.google.com/app/b05112345678"
        s = runner.Session(
            id="agyg-busy-no-rollover",
            cwd=str(self.ws),
            account="u@example.com",
            chat=chat_url,
            chat_account="u@example.com",
            chat_mode="task",
            mode="task",
            started=True,
            last_turn_cancelled=True,
        )
        s.save()
        sink = RecordingSink()
        err_line = b"[agy-gemini 00:50:00] error: The saved Gemini conversation is still responding. Try again once it finishes.\n"

        async def _fake_busy_exec(*_a, **_kw):
            return FakeProc(stderr_lines=[err_line, b""], rc=runner.CHAT_BUSY_EXIT, pid=77781)

        async def _fake_tail(*_a, **_kw):
            return None

        with mock.patch.object(runner.asyncio, "create_subprocess_exec", side_effect=_fake_busy_exec) as m_exec, \
             mock.patch.object(runner, "tail_activity", side_effect=_fake_tail), \
             mock.patch.object(runner, "close_tab") as m_close, \
             mock.patch.object(runner, "_rollover_chat") as m_rollover, \
             mock.patch.object(config, "keep_session_tab_enabled", return_value=True):
            status = asyncio.run(
                runner.run_turn(s, "Steer message", sink, persistent_chat=True, defer_housekeeping=True)
            )
        self.assertEqual(status, "end_turn")
        self.assertEqual(m_exec.call_count, 1)
        m_rollover.assert_not_called()
        m_close.assert_not_called()
        self.assertEqual(s.chat, chat_url)
        self.assertTrue(s.last_turn_cancelled)
        self.assertEqual(len(sink.failures), 1)
        self.assertEqual(sink.failures[0][0], runner.CHAT_BUSY_EXIT)

    def test_fresh_chat_no_tools_exit_retries_once_and_succeeds(self) -> None:
        s = runner.Session(id="agyg-notools-retry", cwd=str(self.ws), account="u@example.com")
        sink = RecordingSink()
        calls: list[int] = []

        async def _fake_exec(*_a, **_kw):
            calls.append(1)
            if len(calls) == 1:
                return FakeProc(
                    stderr_lines=[b'[agyg-meta] {"chat":"https://gemini.google.com/app/deadbeef1111"}\n', b""],
                    rc=3,
                    pid=77790,
                )
            return FakeProc(
                stdout=b"Recovered on fresh chat\n",
                stderr_lines=[b'[agyg-meta] {"chat":"https://gemini.google.com/app/cafe22223333"}\n', b""],
                rc=0,
                pid=77791,
            )

        async def _fake_tail(*_a, **_kw):
            return None

        with mock.patch.object(runner.asyncio, "create_subprocess_exec", side_effect=_fake_exec), \
             mock.patch.object(runner, "tail_activity", side_effect=_fake_tail), \
             mock.patch.object(runner, "close_tab"):
            status = asyncio.run(
                runner.run_turn(s, "Audit workspace", sink, persistent_chat=True, defer_housekeeping=True)
            )
        self.assertEqual(status, "end_turn")
        self.assertEqual(len(calls), 2)
        self.assertTrue(any("without AGY-Gemini tools attached" in line for line in sink.progress_lines))
        self.assertEqual(len(sink.failures), 0)
        self.assertEqual(sink.answers[-1][0].strip(), "Recovered on fresh chat")
        self.assertEqual(s.chat, "https://gemini.google.com/app/cafe22223333")

    def test_failed_resume_then_fresh_no_tools_retries_third_attempt_single_account(self) -> None:
        s = runner.Session(
            id="agyg-resume-notools-ok",
            cwd=str(self.ws),
            account="u@example.com",
            chat="https://gemini.google.com/app/aaaa11112222",
            chat_account="u@example.com",
            chat_mode="task",
            mode="task",
            started=True,
        )
        s.save()
        sink = RecordingSink()
        calls: list[int] = []

        async def _fake_exec(*_a, **_kw):
            calls.append(1)
            if len(calls) == 1:
                return FakeProc(stderr_lines=[b""], rc=1, pid=77792)
            if len(calls) == 2:
                return FakeProc(
                    stderr_lines=[b'[agyg-meta] {"chat":"https://gemini.google.com/app/bbbb33334444"}\n', b""],
                    rc=3,
                    pid=77793,
                )
            return FakeProc(
                stdout=b"Third attempt succeeded\n",
                stderr_lines=[b'[agyg-meta] {"chat":"https://gemini.google.com/app/cccc55556666"}\n', b""],
                rc=0,
                pid=77794,
            )

        async def _fake_tail(*_a, **_kw):
            return None

        async def _fake_compact(*_a, **_kw):
            return "skipped", ""

        with mock.patch.object(runner.asyncio, "create_subprocess_exec", side_effect=_fake_exec), \
             mock.patch.object(runner, "tail_activity", side_effect=_fake_tail), \
             mock.patch.object(runner, "close_tab"), \
             mock.patch.object(runner, "compact_session", side_effect=_fake_compact):
            status = asyncio.run(
                runner.run_turn(s, "Follow-up task", sink, persistent_chat=True, defer_housekeeping=True)
            )
        self.assertEqual(status, "end_turn")
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(sink.failures), 0)
        self.assertEqual(sink.answers[-1][0].strip(), "Third attempt succeeded")
        self.assertEqual(s.chat, "https://gemini.google.com/app/cccc55556666")


if __name__ == "__main__":
    unittest.main()
