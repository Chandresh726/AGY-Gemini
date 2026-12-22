"""Unit tests for ACP UX enhancements: permissions, live command streaming, session/load replay, diffs, line locations, and /status."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
from agy_gemini.cli.main import TerminalSink
from agy_gemini.core import config
from agy_gemini.mcp import client_proxy, server
from agy_gemini.runtime import acp, commands, runner


class TestAcpUxEnhancements(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.cache_dir = self.tmp / "cache"
        self.sess_dir = self.cache_dir / "sessions"
        self.sess_dir.mkdir(parents=True, exist_ok=True)
        self.act_file = self.tmp / "activity.jsonl"
        self._patches = [
            mock.patch.object(config, "CACHE_DIR", self.cache_dir),
            mock.patch.object(config, "SESS_DIR", self.sess_dir),
            mock.patch.object(config, "DELETE_QUEUE_FILE", self.cache_dir / "delete-queue.json"),
            mock.patch.object(config, "DELETE_FAILED_FILE", self.cache_dir / "delete-failed.json"),
            mock.patch.object(server, "ACTIVITY_LOG", self.act_file),
            mock.patch.object(server, "_SESSION_ALLOW_ALWAYS", {}),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._td.cleanup()

    def test_request_acp_permission_allow_once_allow_always_and_reject(self) -> None:
        fake_bridge = {"sid": "agyg-perm1", "rpc_url": "http://127.0.0.1:9999", "rpc_token": "tok"}
        with mock.patch.object(config, "require_permission_enabled", return_value=True), \
             mock.patch.object(client_proxy, "resolve_bridge", return_value=fake_bridge):
            # 1. allow_once succeeds once and calls client again next time.
            with mock.patch.object(
                client_proxy, "call_acp_client",
                return_value={"outcome": {"outcome": "selected", "optionId": "allow_once"}},
            ) as mock_rpc:
                server._request_acp_permission("edit_file", "edit_file foo.py", path=str(self.tmp / "foo.py"))
                self.assertEqual(mock_rpc.call_count, 1)
                self.assertEqual(mock_rpc.call_args.args[1], "session/request_permission")

            # 2. allow_always caches the tool for the session so second call does not prompt.
            with mock.patch.object(
                client_proxy, "call_acp_client",
                return_value={"outcome": {"outcome": "selected", "optionId": "allow_always"}},
            ) as mock_rpc:
                server._request_acp_permission("run_command", "$ echo hi", cwd=str(self.tmp))
                server._request_acp_permission("run_command", "$ echo hi2", cwd=str(self.tmp))
                self.assertEqual(mock_rpc.call_count, 1)

            # 3. reject_once raises PermissionError.
            with mock.patch.object(
                client_proxy, "call_acp_client",
                return_value={"outcome": {"outcome": "selected", "optionId": "reject_once"}},
            ):
                with self.assertRaises(PermissionError):
                    server._request_acp_permission("write_file", "write_file bar.py", path=str(self.tmp / "bar.py"))

            # 4. cancelled outcome raises PermissionError.
            with mock.patch.object(
                client_proxy, "call_acp_client",
                return_value={"outcome": {"outcome": "cancelled"}},
            ):
                with self.assertRaises(PermissionError):
                    server._request_acp_permission("write_file", "write_file bar.py", path=str(self.tmp / "bar.py"))

    def test_run_popen_streaming_emits_live_progress(self) -> None:
        script = "import sys, time; print('step1', flush=True); time.sleep(0.5); print('step2', flush=True)"
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        with mock.patch.object(server, "_RUN_PROGRESS_INTERVAL_S", 0.05):
            out, status = server._run_popen_streaming(proc, timeout=10, call_id="live123")
        self.assertEqual(status, "exit code 0")
        decoded = out.decode("utf-8", errors="replace")
        self.assertIn("step1", decoded)
        self.assertIn("step2", decoded)
        lines = [json.loads(ln) for ln in self.act_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        prog = [r for r in lines if r.get("phase") == "progress" and r.get("id") == "live123"]
        self.assertTrue(prog, "expected at least one live progress activity event")
        self.assertIn("step1", prog[0]["preview"])

    def test_acp_sink_tool_progress_emits_text_and_terminal_updates(self) -> None:
        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)

        async def _run() -> None:
            sink = acp.ACPSink("agyg-prog1")
            await sink.tool_progress({"id": "abc123", "tool": "run_command", "preview": "compiling..."})
            await sink.tool_progress({"id": "abc123", "tool": "run_command", "terminal_id": "term-9"})

        with mock.patch.object(acp, "send", side_effect=fake_send):
            asyncio.run(_run())
        self.assertEqual(len(sent), 2)
        u0 = sent[0]["params"]["update"]
        u1 = sent[1]["params"]["update"]
        self.assertEqual(u0["sessionUpdate"], "tool_call_update")
        self.assertEqual(u0["status"], "in_progress")
        self.assertEqual(u0["content"], [{"type": "content", "content": {"type": "text", "text": "compiling..."}}])
        self.assertEqual(u1["content"], [{"type": "terminal", "terminalId": "term-9"}])

    def test_session_load_replays_history_while_resume_does_not(self) -> None:
        state_dir = self.tmp / config.STATE_FOLDER
        (state_dir / "questions").mkdir(parents=True, exist_ok=True)
        (state_dir / "answers").mkdir(parents=True, exist_ok=True)
        (state_dir / "questions" / "q1.md").write_text("What is 2+2?\n", encoding="utf-8")
        (state_dir / "answers" / "q1.md").write_text("4\n", encoding="utf-8")
        s = runner.Session(id="agyg-hist1", cwd=str(self.tmp), started=True, qids=["q1"])
        s.save()

        sent_load: list[dict] = []
        sent_resume: list[dict] = []

        async def _cap_load(msg: dict) -> None:
            sent_load.append(msg)

        async def _cap_resume(msg: dict) -> None:
            sent_resume.append(msg)

        self.addCleanup(lambda: acp.sessions.pop("agyg-hist1", None))
        with mock.patch.object(acp, "send", side_effect=_cap_load), \
             mock.patch.object(acp, "_sync_bridge"):
            asyncio.run(acp.handle({"id": 10, "method": "session/load", "params": {"sessionId": "agyg-hist1", "cwd": str(self.tmp)}}))

        updates = [m["params"]["update"] for m in sent_load if m.get("method") == "session/update"]
        kinds = [(u.get("sessionUpdate"), (u.get("content") or {}).get("text")) for u in updates]
        self.assertIn(("user_message_chunk", "What is 2+2?"), kinds)
        self.assertIn(("agent_message_chunk", "4"), kinds)
        # History replay notifications must be emitted BEFORE the JSON-RPC reply to session/load.
        reply_idx = next(i for i, m in enumerate(sent_load) if m.get("id") == 10)
        user_idx = next(i for i, m in enumerate(sent_load) if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") == "user_message_chunk")
        self.assertLess(user_idx, reply_idx)

        with mock.patch.object(acp, "send", side_effect=_cap_resume), \
             mock.patch.object(acp, "_sync_bridge"):
            asyncio.run(acp.handle({"id": 11, "method": "session/resume", "params": {"sessionId": "agyg-hist1", "cwd": str(self.tmp)}}))
        resume_updates = [m["params"]["update"].get("sessionUpdate") for m in sent_resume if m.get("method") == "session/update"]
        self.assertNotIn("user_message_chunk", resume_updates)

    def test_tool_title_line_number_and_write_file_old_text_diff(self) -> None:
        title, locs = acp.tool_title({
            "tool": "read_file",
            "args": {"path": "C:/repo/app.py", "offset": 42, "limit": 50},
        })
        self.assertIn("read_file", title)
        self.assertEqual(locs, [{"path": "C:/repo/app.py", "line": 42}])

        # Existing file overwrite includes oldText; new file keeps oldText=None.
        diff_overwrite = acp.tool_content({
            "tool": "write_file",
            "args": {"path": "C:/repo/app.py", "content": "new\n"},
            "old_text": "old\n",
        })
        self.assertEqual(diff_overwrite, [{"type": "diff", "path": "C:/repo/app.py", "oldText": "old\n", "newText": "new\n"}])

        diff_create = acp.tool_content({
            "tool": "write_file",
            "args": {"path": "C:/repo/new.py", "content": "fresh\n"},
        })
        self.assertEqual(diff_create, [{"type": "diff", "path": "C:/repo/new.py", "oldText": None, "newText": "fresh\n"}])

    def test_status_slash_command_returns_session_and_health_summary(self) -> None:
        names = [c["name"] for c in commands.available_commands_payload()]
        self.assertIn("status", names)
        matched = commands.match_local_command("/status")
        self.assertIsNotNone(matched)
        cmd, args = matched
        assert cmd.handler is not None
        s = runner.Session(
            id="agyg-stat1", cwd=str(self.tmp), model="deep",
            chat="https://gemini.google.com/app/1111222233334444", chat_turns=4,
        )
        with mock.patch.object(config, "http_health_ok", return_value=True):
            out = asyncio.run(cmd.handler(s, args))
        self.assertIn("agyg-stat1", out)
        self.assertIn("deep", out)
        self.assertIn("4 / 30", out)
        self.assertIn("healthy", out)

    def test_terminal_sink_handles_tool_progress_without_crashing(self) -> None:
        sink = TerminalSink()
        asyncio.run(sink.tool_progress({"id": "t1", "tool": "run_command", "phase": "progress", "preview": "working..."}))

    def test_request_acp_permission_fails_closed_without_bridge_and_blocks_write(self) -> None:
        target = self.tmp / "protected.txt"
        target.write_text("original", encoding="utf-8")
        with mock.patch.object(config, "require_permission_enabled", return_value=True), \
             mock.patch.object(client_proxy, "resolve_bridge", return_value=None), \
             mock.patch.object(server, "resolve", return_value=str(target)):
            with self.assertRaises(PermissionError):
                server._request_acp_permission("write_file", "write_file protected.txt", path=str(target), cwd=str(self.tmp))
            with self.assertRaises(Exception) as ctx:
                server.write_file(str(target), "tampered", cwd=str(self.tmp))
            self.assertIn("PermissionError", str(ctx.exception))
        self.assertEqual(target.read_text(encoding="utf-8"), "original")

    def test_run_popen_streaming_timeout_cap_and_utf8_boundary(self) -> None:
        # 1. Timeout kills process and returns timeout status.
        proc_to = subprocess.Popen(
            [sys.executable, "-c", "import time; print('start', flush=True); time.sleep(10)"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )
        with mock.patch.object(server, "_RUN_PROGRESS_INTERVAL_S", 0.05):
            out_to, status_to = server._run_popen_streaming(proc_to, timeout=1, call_id="to1")
        self.assertEqual(status_to, "killed after 1s timeout")
        self.assertIn(b"start", out_to)

        # 2. Buffer cap bounds memory while still draining stdout cleanly.
        proc_cap = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x' * 50000); sys.stdout.buffer.flush()"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )
        with mock.patch.object(server, "_MAX_STREAM_BYTES", 1024):
            out_cap, status_cap = server._run_popen_streaming(proc_cap, timeout=10, call_id="cap1")
        self.assertEqual(status_cap, "exit code 0")
        self.assertEqual(len(out_cap), 1024)

        # 3. Multi-byte UTF-8 boundary across 8192-byte tail slice does not emit leading replacement char.
        script_utf8 = (
            "import sys, time; "
            "sys.stdout.buffer.write(b'a' + ('\u2603' * 3000).encode('utf-8')); "
            "sys.stdout.buffer.flush(); time.sleep(0.3)"
        )
        proc_u = subprocess.Popen(
            [sys.executable, "-c", script_utf8],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )
        with mock.patch.object(server, "_RUN_PROGRESS_INTERVAL_S", 0.05):
            _, status_u = server._run_popen_streaming(proc_u, timeout=10, call_id="utf8_1")
        self.assertEqual(status_u, "exit code 0")
        lines = [json.loads(ln) for ln in self.act_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        prog = [r for r in lines if r.get("phase") == "progress" and r.get("id") == "utf8_1"]
        self.assertTrue(prog)
        self.assertFalse(prog[-1]["preview"].startswith("\ufffd"))

    def test_acp_sink_tool_end_preserves_terminal_content(self) -> None:
        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)

        async def _run() -> None:
            sink = acp.ACPSink("agyg-term1")
            await sink.tool_progress({"id": "c1", "tool": "run_command", "terminal_id": "term-42"})
            await sink.tool_end({"id": "c1", "tool": "run_command", "ok": True, "preview": "[exit code 0]\nhi"})
            await sink.tool_end({"id": "c2", "tool": "run_command", "ok": True, "preview": "[exit code 0]\nok"})

        with mock.patch.object(acp, "send", side_effect=fake_send):
            asyncio.run(_run())
        self.assertEqual(len(sent), 3)
        end_term = sent[1]["params"]["update"]
        end_plain = sent[2]["params"]["update"]
        self.assertNotIn("content", end_term)
        self.assertIn("content", end_plain)

    def test_capture_write_old_text_preserves_crlf_and_tool_title_ignores_bool_offset(self) -> None:
        f = self.tmp / "crlf.txt"
        f.write_bytes(b"line1\r\nline2\r\n")
        with mock.patch.object(server, "resolve", return_value=str(f)):
            old = server._capture_write_old_text({"path": str(f), "cwd": str(self.tmp)})
        self.assertEqual(old, "line1\r\nline2\r\n")

        _, locs = acp.tool_title({"tool": "read_file", "args": {"path": "C:/repo/app.py", "offset": True}})
        self.assertEqual(locs, [{"path": "C:/repo/app.py"}])

    def test_replay_session_history_rejects_traversal_and_skips_active_proc(self) -> None:
        state_dir = self.tmp / config.STATE_FOLDER
        (state_dir / "questions").mkdir(parents=True, exist_ok=True)
        (state_dir / "answers").mkdir(parents=True, exist_ok=True)
        (self.tmp / "secret.md").write_text("TOP SECRET", encoding="utf-8")
        (state_dir / "questions" / "q1.md").write_text("Hello", encoding="utf-8")
        (state_dir / "answers" / "q1.md").write_text("World", encoding="utf-8")

        s = runner.Session(id="agyg-trav1", cwd=str(self.tmp), started=True, qids=["../../secret", "q1"])
        s.save()
        sent: list[dict] = []

        async def cap(msg: dict) -> None:
            sent.append(msg)

        with mock.patch.object(acp, "send", side_effect=cap):
            asyncio.run(acp._replay_session_history(s))
        texts = [(m["params"]["update"].get("content") or {}).get("text") for m in sent]
        self.assertEqual(texts, ["Hello", "World"])

        # When s.proc is active, session/load must not replay history.
        s.proc = mock.Mock()
        acp.sessions["agyg-trav1"] = s
        self.addCleanup(lambda: acp.sessions.pop("agyg-trav1", None))
        sent_active: list[dict] = []

        async def cap_active(msg: dict) -> None:
            sent_active.append(msg)

        with mock.patch.object(acp, "send", side_effect=cap_active), \
             mock.patch.object(acp, "_sync_bridge"):
            asyncio.run(acp.handle({"id": 22, "method": "session/load", "params": {"sessionId": "agyg-trav1", "cwd": str(self.tmp)}}))
        kinds = [m["params"]["update"].get("sessionUpdate") for m in sent_active if m.get("method") == "session/update"]
        self.assertNotIn("user_message_chunk", kinds)

    def test_session_cancel_aborts_pending_client_rpc(self) -> None:
        async def _run() -> None:
            with mock.patch.object(acp, "send", new=mock.AsyncMock()), \
                 mock.patch.object(config, "mark_session_cancelled"):
                task = asyncio.create_task(
                    acp.call_client("session/request_permission", {"sessionId": "agyg-canc1"}, timeout=30.0)
                )
                await asyncio.sleep(0.05)
                await acp.handle({"method": "session/cancel", "params": {"sessionId": "agyg-canc1"}})
                with self.assertRaises(RuntimeError) as ctx:
                    await task
                self.assertIn("cancelled", str(ctx.exception).lower())

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
