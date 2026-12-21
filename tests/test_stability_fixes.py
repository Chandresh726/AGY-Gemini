"""Unit tests for P0/P1/P2 stability, cancellation, tab-guard, MCP, and performance fixes."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agy_gemini.browser import cdp, chrome
from agy_gemini.core import config
from agy_gemini.mcp import client_proxy, server
from agy_gemini.runtime import acp, bridge, chats, inbox, runner
from agy_gemini.runtime.runner import Session


class TestCancelFencingAndWebStop(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agyg-stab-"))
        self.cancel_dir = self.tmp / "cancelled"
        self.active_dir = self.tmp / "active-tabs"
        self.p_cancel = mock.patch.object(config, "CANCEL_DIR", self.cancel_dir)
        self.p_active = mock.patch.object(config, "ACTIVE_TABS_DIR", self.active_dir)
        self.p_cancel.start()
        self.p_active.start()

    def tearDown(self) -> None:
        self.p_cancel.stop()
        self.p_active.stop()

    def test_cancel_marker_roundtrip(self) -> None:
        sid = "agyg-cancel-test1"
        self.assertFalse(config.is_session_cancelled(sid))
        config.mark_session_cancelled(sid)
        self.assertTrue(config.is_session_cancelled(sid))
        config.clear_session_cancelled(sid)
        self.assertFalse(config.is_session_cancelled(sid))

    def test_server_call_tool_rejects_cancelled_session(self) -> None:
        sid = "agyg-cancel-tool1"
        config.mark_session_cancelled(sid)
        with self.assertRaises(server.ToolError) as ctx:
            asyncio.run(server.mcp.call_tool("read_file", {"path": "README.md", "session_id": sid}))
        self.assertIn("cancelled", str(ctx.exception).lower())

        # Also fence proxied tool calls
        server.mcp._proxied_routes["fake_proxied"] = ("srv", "fake_proxied", "session_id")
        try:
            with self.assertRaises(server.ToolError) as ctx2:
                asyncio.run(server.mcp.call_tool("fake_proxied", {"session_id": sid}))
            self.assertIn("cancelled", str(ctx2.exception).lower())
        finally:
            server.mcp._proxied_routes.pop("fake_proxied", None)

    def test_runner_cancel_marks_cancelled_and_stops_web_ui(self) -> None:
        sess = Session(id="agyg-runner-c1", cwd=str(self.tmp))
        sess.chat = "https://gemini.google.com/app/1234567890ab"
        proc = mock.Mock()
        proc.pid = 999999
        proc.returncode = None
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

    def test_stop_chat_tabs_clicks_stop_on_matching_target(self) -> None:
        pages = [
            {"id": "T1", "url": "https://gemini.google.com/app/aaaa1111bbbb"},
            {"id": "T2", "url": "https://gemini.google.com/app/cccc2222dddd"},
        ]
        with mock.patch.object(chrome, "cdp_up", return_value=True), \
             mock.patch.object(chrome, "cdp_pages", return_value=pages), \
             mock.patch.object(chrome, "stop_generation_on_target", return_value=True) as m_stop:
            stopped = chrome.stop_chat_tabs("https://gemini.google.com/app/cccc2222dddd")
        self.assertEqual(stopped, 1)
        m_stop.assert_called_once_with("T2")


class TestActiveTabEvictionGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agyg-tabs-"))
        self.p_cache = mock.patch.object(config, "CACHE_DIR", self.tmp)
        self.p_stabs = mock.patch.object(config, "SESSION_TABS_FILE", self.tmp / "session-tabs.json")
        self.p_active = mock.patch.object(config, "ACTIVE_TABS_DIR", self.tmp / "active-tabs")
        self.p_cache.start()
        self.p_stabs.start()
        self.p_active.start()

    def tearDown(self) -> None:
        self.p_cache.stop()
        self.p_stabs.stop()
        self.p_active.stop()

    def test_record_session_tab_never_evicts_active_tabs(self) -> None:
        # Register 5 active tabs (> _MAX_KEPT_SESSION_TABS == 4)
        for i in range(5):
            config.register_active_tab(f"run-{i}", f"TID-{i}")
        closed: list[str] = []
        with mock.patch.object(chrome, "close_cdp_target", side_effect=lambda tid: closed.append(tid) or True):
            for i in range(6):
                chrome.record_session_tab(f"https://gemini.google.com/app/{i:012x}", f"TID-{i}")
        # TID-0..TID-4 are all active, so none of them should ever be evicted
        for i in range(5):
            self.assertNotIn(f"TID-{i}", closed)

    def test_prune_idle_tabs_skips_active_targets(self) -> None:
        config.register_active_tab("run-live", "TID-LIVE")
        old_ts = time.time() - 7200
        chrome.write_session_tabs({
            "aaaa1111bbbb": {"target_id": "TID-LIVE", "url": "https://gemini.google.com/app/aaaa1111bbbb", "ts": old_ts},
            "cccc2222dddd": {"target_id": "TID-IDLE", "url": "https://gemini.google.com/app/cccc2222dddd", "ts": old_ts},
        })
        pages = [
            {"id": "TID-LIVE", "url": "https://gemini.google.com/app/aaaa1111bbbb"},
            {"id": "TID-IDLE", "url": "https://gemini.google.com/app/cccc2222dddd"},
        ]
        closed: list[str] = []
        with mock.patch.object(config, "read_pid", return_value=os.getpid()), \
             mock.patch.object(chrome.winplat, "pid_alive", return_value=True), \
             mock.patch.object(chrome, "running_headless", return_value=True), \
             mock.patch.object(config, "session_tab_ttl", return_value=60), \
             mock.patch.object(chrome, "cdp_pages", return_value=pages), \
             mock.patch.object(chrome, "close_cdp_target", side_effect=lambda tid: closed.append(tid) or True):
            chrome.prune_idle_tabs()
        self.assertEqual(closed, ["TID-IDLE"])
        remaining = chrome.read_session_tabs()
        self.assertIn("aaaa1111bbbb", remaining)
        self.assertNotIn("cccc2222dddd", remaining)


class TestBridgeLockAndLostTab(unittest.TestCase):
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

        br = mock.Mock()
        br.target_id = "T-NEW"
        br.run.return_value = ""
        with mock.patch.object(config, "file_lock", return_value=_FakeLock()), \
             mock.patch.object(config, "register_active_tab"), \
             mock.patch.object(bridge, "ensure_browser"), \
             mock.patch.object(bridge, "_pace_new_tab"), \
             mock.patch.object(bridge, "_start_chat_in_tab", side_effect=_fake_in_tab):
            url, _ = bridge.start_chat(br, Path.cwd(), "q1", "hi", 0, None)
        self.assertEqual(url, "https://gemini.google.com/app/abcd1234")
        self.assertFalse(seen_lock_in_tab["value"], "browser-probe.lock must be released before _start_chat_in_tab")

    def test_poll_until_done_survives_lost_tab_when_mcp_active(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-losttab-"))
        inbox.write_state(tmp, {"delivered": ["q1"], "sessions": []})

        br = mock.Mock()
        br.run.return_value = ""
        br.poll_state.return_value = {"url": "", "busy": False, "no_tools": False, "thought": "", "reply": ""}
        args = SimpleNamespace(
            timeout=10, window=0, model=None, task=None, account=None, queue_only=False,
            resume_chat="https://gemini.google.com/app/1234567890ab", persistent_chat=True,
            session_id="sid1",
        )

        # Write the answer shortly after polling starts, even though tab is gone
        def _deliver_late():
            time.sleep(0.25)
            inbox.write_answer(tmp, "q1", "late answer after tab eviction")

        t = threading.Thread(target=_deliver_late, daemon=True)
        t.start()
        with mock.patch.object(bridge, "_recent_mcp_activity", return_value=True):
            rc = bridge._poll_until_done(
                tmp, "q1", "hello", args, br,
                used_warm=False, run_owner="own1", sess_key="s1", t0=time.time(), previous_response={},
            )
        t.join(timeout=2.0)
        self.assertEqual(rc, 0)


class TestDeleteMcpAuthAndServerEnhancements(unittest.TestCase):
    def test_delete_mcp_reuses_session_auth_without_header(self) -> None:
        seen_scopes: list[dict] = []

        async def _fake_inner(scope, receive, send):
            seen_scopes.append(scope)
            headers = [(b"mcp-session-id", b"sess-1234567890")] if scope["method"] == "POST" else []
            await send({"type": "http.response.start", "status": 200, "headers": headers})
            await send({"type": "http.response.body", "body": b""})

        with mock.patch.object(server.mcp, "streamable_http_app", return_value=_fake_inner) as m_app:
            app = server.create_app()
            # Verify idle timeout was lowered to 4h
            self.assertEqual(m_app.call_args.kwargs["session_idle_timeout"], 4 * 3600)

        async def _run():
            async def _recv():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def _send(msg):
                pass

            # 1. Authenticated POST /mcp records session_id -> authorization
            await app({
                "type": "http", "method": "POST", "path": "/mcp",
                "headers": [(b"authorization", b"Bearer secret-tok")],
            }, _recv, _send)
            # 2. Unauthenticated DELETE /mcp with matching mcp-session-id gets auth injected
            await app({
                "type": "http", "method": "DELETE", "path": "/mcp",
                "headers": [(b"mcp-session-id", b"sess-1234567890")],
            }, _recv, _send)
            # 3. Second DELETE with same session-id does NOT get auth (was popped)
            await app({
                "type": "http", "method": "DELETE", "path": "/mcp",
                "headers": [(b"mcp-session-id", b"sess-1234567890")],
            }, _recv, _send)

        asyncio.run(_run())
        del1_headers = {k.lower(): v for k, v in seen_scopes[1]["headers"]}
        del2_headers = {k.lower(): v for k, v in seen_scopes[2]["headers"]}
        self.assertEqual(del1_headers.get(b"authorization"), b"Bearer secret-tok")
        self.assertNotIn(b"authorization", del2_headers)

    def test_resolve_uses_session_default_cwd_in_full_mode(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-cwd-"))
        (tmp / "hello.txt").write_text("hi", encoding="utf-8")
        tok = server._current_turn_sid.set("agyg-sid-cwd")
        try:
            with mock.patch.object(server, "FULL", True), \
                 mock.patch.object(client_proxy, "resolve_bridge", return_value={"cwd": str(tmp)}):
                resolved = server.resolve("hello.txt")
            self.assertEqual(os.path.realpath(resolved), os.path.realpath(str(tmp / "hello.txt")))
        finally:
            server._current_turn_sid.reset(tok)

    def test_glob_and_streaming_search_with_rg(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-rg-"))
        (tmp / "a.py").write_text("needle_one\nneedle_two\nneedle_three\n", encoding="utf-8")
        (tmp / "b.txt").write_text("needle_txt\n", encoding="utf-8")
        with mock.patch.object(server, "FULL", True):
            g_out = server.glob("*.py", path=str(tmp))
            self.assertIn("a.py", g_out)
            self.assertNotIn("b.txt", g_out)
            s_out = server.search("needle_", path=str(tmp), max_results=2)
            self.assertIn("max_results 2 reached", s_out)


class TestAcpLocksAndTempCleanup(unittest.TestCase):
    def test_split_turn_and_meta_locks(self) -> None:
        # Holding .turn.lock must not block acquiring .meta.lock on the same session
        tmp = Path(tempfile.mkdtemp(prefix="agyg-acp-"))
        with config.file_lock(tmp / "s1.turn.lock", blocking=False):
            with config.file_lock(tmp / "s1.meta.lock", timeout=1):
                pass

    def test_cleanup_old_temp_images_covers_image_audio_and_img(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-tmpimg-"))
        img_dir = tmp / "acp-images"
        img_dir.mkdir(parents=True, exist_ok=True)
        old_ts = time.time() - 7200
        for name in ("image-abc.png", "audio-def.wav", "img-ghi.jpg", "keep-me.txt"):
            p = img_dir / name
            p.write_bytes(b"x")
            os.utime(p, (old_ts, old_ts))
        with mock.patch.object(config, "TMP_DIR", tmp):
            out = acp.prompt_text([{"type": "image", "data": "eA==", "mimeType": "image/png"}])
        self.assertIn("image-", out)
        self.assertFalse((img_dir / "image-abc.png").exists())
        self.assertFalse((img_dir / "audio-def.wav").exists())
        self.assertFalse((img_dir / "img-ghi.jpg").exists())
        self.assertTrue((img_dir / "keep-me.txt").exists())


class TestStdioPoolAndToolsCache(unittest.TestCase):
    def test_stdio_pool_reuses_process_and_recovers_on_exit(self) -> None:
        script = (
            "import json, os, sys\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    if 'id' not in msg:\n"
            "        continue\n"
            "    m = msg.get('method')\n"
            "    if m == 'initialize':\n"
            "        res = {'protocolVersion': '2025-03-26', 'capabilities': {}}\n"
            "    elif m == 'die':\n"
            "        sys.exit(0)\n"
            "    else:\n"
            "        res = {'pid': os.getpid(), 'method': m}\n"
            "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': res}) + '\\n')\n"
            "    sys.stdout.flush()\n"
        )
        srv = {"name": "echo-pool-test", "command": sys.executable, "args": ["-u", "-c", script]}
        try:
            r1 = client_proxy._stdio_mcp_request(srv, "ping1", {}, timeout=10.0)
            r2 = client_proxy._stdio_mcp_request(srv, "ping2", {}, timeout=10.0)
            self.assertEqual(r1["pid"], r2["pid"], "Stdio pool should reuse the same subprocess PID")

            # Force subprocess exit; next call should auto-restart cleanly
            with self.assertRaises(RuntimeError):
                client_proxy._stdio_mcp_request(srv, "die", {}, timeout=5.0)
            r3 = client_proxy._stdio_mcp_request(srv, "ping3", {}, timeout=10.0)
            self.assertNotEqual(r3["pid"], r1["pid"])
        finally:
            client_proxy._cleanup_stdio_pool(force=True)


class TestCdpDeadlineAndChatPruning(unittest.TestCase):
    def test_cdp_recv_text_enforces_monotonic_deadline(self) -> None:
        # Build a fake _WebSocket wrapping a socketpair that streams ping frames so recv_text loops
        s1, s2 = socket.socketpair()
        ws = cdp._WebSocket.__new__(cdp._WebSocket)
        ws._sock = s1
        ws._buf = bytearray()
        stop = threading.Event()

        def _send_pings():
            # Opcode 0x9 (ping), 0-length payload
            while not stop.is_set():
                try:
                    s2.sendall(b"\x89\x00")
                    time.sleep(0.03)
                except OSError:
                    break

        t = threading.Thread(target=_send_pings, daemon=True)
        t.start()
        try:
            t0 = time.monotonic()
            with self.assertRaises((cdp.CDPError, TimeoutError, OSError)):
                ws.recv_text(timeout=0.2)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.0)
        finally:
            stop.set()
            ws.close()
            s2.close()
            t.join(timeout=1.0)

    def test_prune_empty_sessions_removes_only_stale_chatless_files(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-prune-"))
        old_ts = time.time() - (10 * 86400)
        stale_empty = tmp / "s-old-empty.json"
        stale_empty.write_text(json.dumps({"id": "s-old-empty", "chat": None}), encoding="utf-8")
        os.utime(stale_empty, (old_ts, old_ts))

        stale_with_chat = tmp / "s-old-chat.json"
        stale_with_chat.write_text(
            json.dumps({"id": "s-old-chat", "chat": "https://gemini.google.com/app/abcdef123456"}),
            encoding="utf-8",
        )
        os.utime(stale_with_chat, (old_ts, old_ts))

        fresh_empty = tmp / "s-fresh-empty.json"
        fresh_empty.write_text(json.dumps({"id": "s-fresh-empty", "chat": None}), encoding="utf-8")

        with mock.patch.object(config, "SESS_DIR", tmp), \
             mock.patch.object(config, "active_session_ids", return_value=set()):
            removed = chats.prune_empty_sessions(max_age_days=7.0)
        self.assertEqual(removed, 1)
        self.assertFalse(stale_empty.exists())
        self.assertTrue(stale_with_chat.exists())
        self.assertTrue(fresh_empty.exists())

    def test_stdio_session_wraps_startup_eof_as_runtime_error(self) -> None:
        srv = {"name": "exits-fast", "command": sys.executable, "args": ["-c", "import sys; sys.exit(1)"]}
        sess = client_proxy._StdioSession(srv)
        try:
            with self.assertRaises(RuntimeError):
                sess.request("tools/list", {}, timeout=5.0)
        finally:
            sess.close()

    def test_prune_idle_tabs_protects_active_blank_tabs(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-blank-"))
        with mock.patch.object(config, "CACHE_DIR", tmp), \
             mock.patch.object(config, "SESSION_TABS_FILE", tmp / "session-tabs.json"), \
             mock.patch.object(config, "WARM_TAB_FILE", tmp / "warm-tab.json"), \
             mock.patch.object(config, "ACTIVE_TABS_DIR", tmp / "active-tabs"), \
             mock.patch.object(config, "read_pid", return_value=os.getpid()), \
             mock.patch.object(chrome.winplat, "pid_alive", return_value=True), \
             mock.patch.object(chrome, "running_headless", return_value=True):
            config.register_active_tab("run-blank", "TID-ACTIVE-BLANK")
            pages = [
                {"id": "TID-WARM", "url": "https://gemini.google.com/app"},
                {"id": "TID-ACTIVE-BLANK", "url": "https://gemini.google.com/app"},
                {"id": "TID-ORPHAN-BLANK", "url": "https://gemini.google.com/app"},
            ]
            chrome.write_warm_state({"target_id": "TID-WARM", "busy": False, "pid": 0})
            closed: list[str] = []
            with mock.patch.object(chrome, "cdp_pages", return_value=pages), \
                 mock.patch.object(chrome, "close_cdp_target", side_effect=lambda tid: closed.append(tid) or True):
                chrome.prune_idle_tabs()
            self.assertEqual(closed, ["TID-ORPHAN-BLANK"])

    def test_resumed_turn_ignores_previous_reply_until_dom_count_grows(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="agyg-resumed-"))
        chat_url = "https://gemini.google.com/app/abcdef123456"
        qdir = inbox.state_dir(tmp) / "questions"
        qdir.mkdir(parents=True, exist_ok=True)
        (qdir / "q2.md").write_text("follow up", encoding="utf-8")
        with inbox.lock(tmp):
            inbox.write_state(tmp, {
                "delivered": ["q2"],
                "session": {"id": "s1", "chat": chat_url, "started": time.time(), "hb": time.time()},
            })
        br = mock.Mock()
        br.target_id = "T1"
        polls = [
            # Same replyCount=1 as previous_response, even though text changed slightly — must NOT leak!
            {"url": chat_url, "allowed": "", "generating": True, "thought": "old thought changed",
             "reply": "Submitted the full analysis of q1 (finished streaming later) " + "x" * 140,
             "thoughtCount": 1, "replyCount": 1, "banners": []},
        ]
        progress_lines: list[str] = []

        def _poll():
            if polls:
                return polls.pop(0)
            inbox.submit_answer(tmp, "q2", "clean answer for q2")
            return {"url": chat_url, "allowed": "", "generating": False, "thought": "", "reply": "",
                    "thoughtCount": 2, "replyCount": 2, "banners": []}

        br.poll_state.side_effect = _poll
        args = SimpleNamespace(
            queue_only=False, timeout=30.0, window=0.0, session_id="agyg-res1",
            persistent_chat=True, model="deep", account="",
        )
        prev = {"url": chat_url, "thought": "old thought", "reply": "Submitted the full analysis of q1",
                "thoughtCount": 1, "replyCount": 1}
        t_now = [1000.0]

        def _fake_sleep(_s):
            t_now[0] += 4.0

        with mock.patch.object(bridge, "_log_progress", side_effect=progress_lines.append), \
             mock.patch.object(bridge.time, "time", side_effect=lambda: t_now[0]), \
             mock.patch.object(bridge.time, "sleep", side_effect=_fake_sleep):
            code = bridge._poll_until_done(
                tmp, "q2", "follow up", args, br,
                used_warm=False, run_owner="own1", sess_key="s1", t0=t_now[0], previous_response=prev,
            )
        self.assertEqual(code, 0)
        self.assertEqual(progress_lines, [])


if __name__ == "__main__":
    unittest.main()
