"""Tests for agy_gemini.runner and agy_gemini.acp using tests/fake_bridge.py."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
from agy_gemini.core import config
from agy_gemini.runtime import acp, runner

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


class TestRunnerAndACP(unittest.TestCase):
    def test_quota_error_preserves_gemini_message(self) -> None:
        sink = acp.ACPSink("quota-test")
        message = "Neon has reached its Gemini usage limit. Limit resets 20 Dec, 4:38 pm"
        asyncio.run(sink.failed(runner.USAGE_LIMIT_EXIT, "Gemini usage limit reached.",
                                [f"[agy-gemini 16:30:00] error: {message}"], ""))
        self.assertEqual(sink.error_message, message)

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

    def test_acp_helpers_and_protocol_handlers(self) -> None:
        preserved = acp.prompt_text([
            {"type": "text", "text": "<client_instructions>\nrules\n</client_instructions>\n<user_request>Real request</user_request>"},
            {"type": "resource_link", "uri": "file:///a.py"},
        ])
        self.assertIn("<client_instructions>", preserved)
        self.assertIn("<user_request>Real request</user_request>\n\n(see file:///a.py)", preserved)

        title, locs = acp.tool_title({"tool": "read_file", "args": {"path": "/workspace/a.py"}})
        self.assertEqual(title, "read_file /workspace/a.py")
        self.assertEqual(locs, [{"path": "/workspace/a.py"}])

        _, win_locs = acp.tool_title({"tool": "read_file", "args": {"path": r"C:\Users\demo\a.py"}})
        self.assertEqual(win_locs, [{"path": r"C:\Users\demo\a.py"}])

        diff = acp.tool_content({"tool": "edit_file", "args": {"path": "/workspace/a.py", "old_string": "a", "new_string": "b"}})
        self.assertEqual(diff[0]["type"], "diff")

        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)

        async def flow() -> None:
            await acp.handle({"id": 1, "method": "initialize", "params": {}})
            await acp.handle({"id": 2, "method": "session/new", "params": {"cwd": str(self.ws)}})
            sid = [m for m in sent if m.get("id") == 2][0]["result"]["sessionId"]
            await acp.ACPSink(sid).progress("[progress] Line one\\nLine two")
            await acp.ACPSink(sid).progress("[agy-gemini 22:00:00] q1: opening a new chat for /ws")
            await acp.ACPSink(sid).progress("[agy-gemini 22:00:01] rolling over to a fresh thread")
            await acp.ACPSink(sid).update("Checking auth flow next...")
            await acp.handle({"id": 3, "method": "session/set_model", "params": {"sessionId": sid, "modelId": "code"}})
            await acp.handle({"id": 4, "method": "session/prompt", "params": {
                "sessionId": sid, "prompt": [{"type": "text", "text": "Ping ACP"}]}})
            await acp.handle({"id": 5, "method": "unknown/method", "params": {}})
            await acp.handle({"id": 6, "method": "session/new", "params": {"sessionId": "../bad"}})

        with mock.patch.object(acp, "send", side_effect=fake_send), \
             mock.patch.object(acp, "_ensure_server_running", return_value=True), \
             mock.patch.dict(os.environ, {"AGY_FAKE_MODE": "answer", "AGY_FAKE_ACTIVITY": "",
                                          "AGY_GEMINI_ACTIVITY": str(self.activity)}), \
             mock.patch.object(config, "BRIDGE_CMD", FAKE_BRIDGE), \
             mock.patch.object(runner, "close_tab"):
            asyncio.run(flow())

        by_id = {m["id"]: m for m in sent if "id" in m}
        self.assertEqual(by_id[1]["result"]["agentInfo"]["name"], "agy-gemini")
        self.assertEqual(by_id[3]["result"], {})
        self.assertEqual(by_id[4]["result"]["stopReason"], "end_turn")
        self.assertEqual(by_id[5]["error"]["code"], -32601)
        self.assertEqual(by_id[6]["error"]["code"], -32602)
        updates = [m["params"]["update"] for m in sent if m.get("method") == "session/update"]
        self.assertTrue(any(u["sessionUpdate"] == "agent_thought_chunk" and u["content"]["text"] == "Line one\nLine two\n\n"
                            for u in updates))
        self.assertFalse(any(u["sessionUpdate"] == "agent_thought_chunk" and "opening a new chat" in u["content"]["text"]
                             for u in updates))
        self.assertTrue(any(u["sessionUpdate"] == "agent_thought_chunk" and "rolling over" in u["content"]["text"]
                            for u in updates))
        self.assertTrue(any(u["sessionUpdate"] == "agent_message_chunk" and "Checking auth flow next..." in u["content"]["text"]
                            for u in updates))
        self.assertTrue(any(u["sessionUpdate"] == "agent_message_chunk" and "Ping ACP" in u["content"]["text"]
                            for u in updates))

        # Bridge failures must return a JSON-RPC error so T3 marks the run failed instead of completed.
        fail_sent: list[dict] = []

        async def fake_fail_send(msg: dict) -> None:
            fail_sent.append(msg)

        async def fail_flow() -> None:
            await acp.handle({"id": 10, "method": "session/new", "params": {"cwd": str(self.ws)}})
            fsid = [m for m in fail_sent if m.get("id") == 10][0]["result"]["sessionId"]
            await acp.handle({"id": 11, "method": "session/prompt", "params": {
                "sessionId": fsid, "prompt": [{"type": "text", "text": "Trigger failure"}]}})

        with mock.patch.object(acp, "send", side_effect=fake_fail_send), \
             mock.patch.object(acp, "_ensure_server_running", return_value=True), \
             mock.patch.dict(os.environ, {"AGY_FAKE_MODE": "fail", "AGY_FAKE_EXIT": "1",
                                          "AGY_GEMINI_ACTIVITY": str(self.activity)}), \
             mock.patch.object(config, "BRIDGE_CMD", FAKE_BRIDGE), \
             mock.patch.object(runner, "close_tab"):
            asyncio.run(fail_flow())
        fail_reply = {m["id"]: m for m in fail_sent if "id" in m}[11]
        self.assertIn("error", fail_reply)
        self.assertEqual(fail_reply["error"]["code"], -32000)
        self.assertIn("Bridge failed (exit 1", fail_reply["error"]["message"])
        # Error body must not be duplicated into agent_message_chunk (only partial text if any).
        fail_chunks = [
            m["params"]["update"]["content"]["text"]
            for m in fail_sent
            if m.get("method") == "session/update"
            and m["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
        ]
        self.assertFalse(any("Bridge failed" in c for c in fail_chunks))

        # Prompt text preserves T3 harness tags (<t3_code_instructions>, <pull_request_linking>, <runtime_info>).
        raw_prompt = [
            {"type": "text", "text": (
                "<t3_code_instructions>T3 Code interaction mode: Default</t3_code_instructions>\n"
                "<runtime_info>harness info</runtime_info>\n"
                "<pull_request_linking>link_pull_request</pull_request_linking>\n"
                "Fix the bug"
            )}
        ]
        cleaned = acp.prompt_text(raw_prompt)
        self.assertIn("Fix the bug", cleaned)
        self.assertIn("link_pull_request", cleaned)
        self.assertIn("harness info", cleaned)
        self.assertIn("<t3_code_instructions>", cleaned)

        # /new escape hatch strips leading /new cleanly
        self.assertEqual(runner.extract_new_chat_command("/new start fresh"), (True, "start fresh"))
        self.assertEqual(runner.extract_new_chat_command("  /new\npivot topic"), (True, "pivot topic"))
        self.assertEqual(runner.extract_new_chat_command("normal question"), (False, "normal question"))

        # ACP image blocks and file:// image resource_links are converted to attachment markers
        import base64 as _b64
        png_b64 = _b64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
        img_file = self.tmp / "diagram.png"
        img_file.write_bytes(b"\x89PNG\r\n\x1a\n")
        img_prompt = acp.prompt_text([
            {"type": "text", "text": "Look at this"},
            {"type": "image", "data": png_b64, "mimeType": "image/png"},
            {"type": "resource_link", "uri": img_file.as_uri(), "mimeType": "image/png"},
        ])
        self.assertIn("Look at this", img_prompt)
        self.assertIn("[Attached image ", img_prompt)
        self.assertIn('is saved at:', img_prompt)
        self.assertIn("diagram.png", img_prompt)


if __name__ == "__main__":
    unittest.main()
