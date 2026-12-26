"""Unit tests for agy_gemini.cdp pure-stdlib WebSocket + CDP client."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
from agy_gemini.browser import cdp
from agy_gemini.browser import chrome as browser


def _recv_exact(conn: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise EOFError("closed")
        buf.extend(chunk)
    return bytes(buf)


def _read_client_frame(conn: socket.socket) -> tuple[int, bytes]:
    b1, b2 = _recv_exact(conn, 2)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", _recv_exact(conn, 2))
    elif length == 127:
        (length,) = struct.unpack("!Q", _recv_exact(conn, 8))
    mask = _recv_exact(conn, 4) if masked else b""
    payload = _recv_exact(conn, length) if length else b""
    if masked:
        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return opcode, payload


def _send_server_frame(conn: socket.socket, opcode: int, payload: bytes, *, fin: bool = True) -> None:
    b1 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    header = bytearray([b1])
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", n))
    conn.sendall(bytes(header) + payload)


class _FakeCDPServer:
    """Minimal local RFC 6455 WebSocket server simulating Chrome DevTools Protocol."""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.ws_url = f"ws://127.0.0.1:{self.port}/devtools/page/T1"
        self.received: list[dict] = []
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        with conn:
            raw = b""
            while b"\r\n\r\n" not in raw:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                raw += chunk
            key = ""
            for line in raw.decode("latin-1").splitlines():
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(hashlib.sha1((key + cdp._WS_GUID).encode("ascii")).digest()).decode("ascii")
            conn.sendall(
                f"HTTP/1.1 101 Switching Protocols\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n".encode("ascii")
            )
            while True:
                try:
                    op, payload = _read_client_frame(conn)
                except (EOFError, OSError):
                    return
                if op == 0x8:
                    return
                if op == 0xA:  # pong
                    continue
                if op == 0x1:
                    msg = json.loads(payload.decode("utf-8"))
                    self.received.append(msg)
                    self.handler(conn, msg)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)


class TestCDPClient(unittest.TestCase):
    def test_session_handles_events_ping_pong_fragmented_frames_and_eval(self) -> None:
        def handler(conn: socket.socket, msg: dict) -> None:
            mid = msg["id"]
            method = msg["method"]
            if method == "Runtime.evaluate":
                # Emit an unrelated event + a ping before the real response (fragmented).
                _send_server_frame(conn, 0x1, json.dumps({"method": "Page.loadEventFired"}).encode("utf-8"))
                _send_server_frame(conn, 0x9, b"hi")
                body = json.dumps({"id": mid, "result": {"result": {"type": "number", "value": 42}}}).encode("utf-8")
                _send_server_frame(conn, 0x1, body[:12], fin=False)
                _send_server_frame(conn, 0x0, body[12:], fin=True)
            else:
                _send_server_frame(conn, 0x1, json.dumps({"id": mid, "result": {}}).encode("utf-8"))

        srv = _FakeCDPServer(handler)
        try:
            sess = cdp.CDPSession(srv.port, "T1", srv.ws_url)
            self.assertEqual(sess.eval("21 * 2"), 42)
            sess.press("Enter")
            sess.insert_text("hello")
            sess.close(close_target=False)
            methods = [m["method"] for m in srv.received]
            self.assertEqual(methods[0], "Runtime.evaluate")
            self.assertIn("Input.dispatchKeyEvent", methods)
            self.assertIn("Input.insertText", methods)
        finally:
            srv.close()

    def test_browser_uses_direct_cdp_backend_for_eval_and_run(self) -> None:
        def handler(conn: socket.socket, msg: dict) -> None:
            mid = msg["id"]
            expr = (msg.get("params") or {}).get("expression", "")
            val = "https://gemini.google.com/app/abc" if expr == "location.href" else 'button "Send" [ref=e1]'
            _send_server_frame(
                conn, 0x1,
                json.dumps({"id": mid, "result": {"result": {"type": "string", "value": val}}}).encode("utf-8"),
            )

        srv = _FakeCDPServer(handler)
        try:
            br = browser.Browser(session="test-cdp")
            with mock.patch.object(cdp, "create_tab", return_value=("T1", srv.ws_url)):
                br.run("tab", "new", "https://gemini.google.com/app")
            self.assertEqual(br.target_id, "T1")
            self.assertEqual(br.run("get", "url"), "https://gemini.google.com/app/abc")
            self.assertIn('[ref=e1]', br.run("snapshot", "-i"))
            br.close(close_target=False)
        finally:
            srv.close()

    def test_cdp_recv_text_enforces_monotonic_deadline(self) -> None:
        s1, s2 = socket.socketpair()
        ws = cdp._WebSocket.__new__(cdp._WebSocket)
        ws._sock = s1
        ws._buf = bytearray()
        stop = threading.Event()

        def _send_pings() -> None:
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
            self.assertLess(time.monotonic() - t0, 1.0)
        finally:
            stop.set()
            ws.close()
            s2.close()
            t.join(timeout=1.0)

    def test_press_control_uppercase_a_runs_select_all(self) -> None:
        def handler(conn: socket.socket, msg: dict) -> None:
            mid = msg["id"]
            if msg["method"] == "Runtime.evaluate":
                _send_server_frame(conn, 0x1, json.dumps({"id": mid, "result": {"result": {"value": True}}}).encode())
            else:
                _send_server_frame(conn, 0x1, json.dumps({"id": mid, "result": {}}).encode())

        srv = _FakeCDPServer(handler)
        try:
            sess = cdp.CDPSession(srv.port, "T1", srv.ws_url)
            sess.press("Control+A")
            sess.close(close_target=False)
            evals = [m for m in srv.received if m["method"] == "Runtime.evaluate"]
            self.assertTrue(any("selectAll" in (m.get("params") or {}).get("expression", "") for m in evals))
        finally:
            srv.close()

    def test_session_closes_on_timeout_and_reconnects_once_on_retry(self) -> None:
        calls = {"n": 0}

        def handler_timeout(conn: socket.socket, msg: dict) -> None:
            # Never reply to trigger timeout on first connection.
            pass

        def handler_ok(conn: socket.socket, msg: dict) -> None:
            calls["n"] += 1
            _send_server_frame(
                conn, 0x1,
                json.dumps({"id": msg["id"], "result": {"result": {"type": "string", "value": "https://gemini.google.com/app/reconnected"}}}).encode(),
            )

        srv1 = _FakeCDPServer(handler_timeout)
        srv2 = _FakeCDPServer(handler_ok)
        try:
            sess = cdp.CDPSession(srv1.port, "T1", srv1.ws_url)
            with self.assertRaises(cdp.CDPError):
                sess.send("Runtime.evaluate", {"expression": "1"}, timeout=0.15)
            self.assertTrue(sess._closed)

            with mock.patch.object(cdp, "find_target_ws", return_value=srv2.ws_url):
                url = sess.get_url()
            self.assertEqual(url, "https://gemini.google.com/app/reconnected")
            self.assertFalse(sess._closed)
            self.assertEqual(calls["n"], 1)
            sess.close(close_target=False)
        finally:
            srv1.close()
            srv2.close()

    def test_embedded_js_scripts_parse_cleanly(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not found on PATH")
        scripts: list[tuple[str, str]] = [
            ("cdp._SNAPSHOT_JS", cdp._SNAPSHOT_JS),
            ("browser.EDITOR_READY_JS", browser.EDITOR_READY_JS),
            ("browser.BANNERS_JS", "(()=>{" + browser.BANNERS_JS + "return banners;})()"),
        ]
        for prefer_all in (True, False):
            captured: list[str] = []
            br = browser.Browser(session="test-js-check")
            with mock.patch.object(browser.config, "auto_allow_all", return_value=prefer_all), \
                 mock.patch.object(br, "eval", side_effect=lambda js, _cap=captured, **kw: _cap.append(js) or {}):
                br.poll_state()
            self.assertEqual(len(captured), 1)
            scripts.append((f"poll_state(prefer_all={prefer_all})", captured[0]))

        checker = (
            "const fs = require('fs');"
            "const scripts = JSON.parse(fs.readFileSync(0, 'utf8'));"
            "const errors = [];"
            "for (const [name, js] of scripts) {"
            "  try { new Function(js); } catch (e) { errors.push({name, err: String(e && e.stack || e)}); }"
            "}"
            "if (errors.length) { console.error(JSON.stringify(errors)); process.exit(1); }"
        )
        r = subprocess.run(
            [node, "-e", checker],
            input=json.dumps(scripts),
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(r.returncode, 0, f"JS syntax errors:\n{r.stderr}")

    def test_wait_fn_timeout_includes_label(self) -> None:
        sess = cdp.CDPSession.__new__(cdp.CDPSession)
        sess.eval = mock.Mock(return_value=False)
        with self.assertRaisesRegex(RuntimeError, r"CDP wait_fn timed out after 0s \(task_mode_selected\)"):
            sess.wait_fn("false", 10, interval_s=0.005, label="task_mode_selected")

    def test_cdp_session_restore_window(self) -> None:
        # Minimized -> restores to normal bounds + brings to front.
        sess = cdp.CDPSession.__new__(cdp.CDPSession)
        sess.send = mock.Mock(side_effect=[
            {"windowId": 7, "bounds": {"windowState": "minimized"}},
            {},
        ])
        sess.bring_to_front = mock.Mock()
        self.assertTrue(sess.restore_window())
        self.assertEqual(
            sess.send.call_args_list,
            [
                mock.call("Browser.getWindowForTarget", timeout=5.0, retry=False),
                mock.call("Browser.setWindowBounds", {"windowId": 7, "bounds": {"windowState": "normal"}}, timeout=5.0, retry=False),
            ],
        )
        sess.bring_to_front.assert_called_once_with()

        # Non-minimized -> does not call setWindowBounds, still brings to front.
        sess2 = cdp.CDPSession.__new__(cdp.CDPSession)
        sess2.send = mock.Mock(return_value={"windowId": 7, "bounds": {"windowState": "normal"}})
        sess2.bring_to_front = mock.Mock()
        self.assertTrue(sess2.restore_window())
        sess2.send.assert_called_once_with("Browser.getWindowForTarget", timeout=5.0, retry=False)
        sess2.bring_to_front.assert_called_once_with()

        # CDPError -> returns False and still attempts bring_to_front.
        sess3 = cdp.CDPSession.__new__(cdp.CDPSession)
        sess3.send = mock.Mock(side_effect=cdp.CDPError("no window"))
        sess3.bring_to_front = mock.Mock()
        self.assertFalse(sess3.restore_window())
        sess3.bring_to_front.assert_called_once_with()

    def test_chrome_restore_window_and_ensure_browser_visible(self) -> None:
        pages = [
            {"id": "T1", "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/page/T1"},
            {"id": "T2", "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/page/T2"},
        ]

        def handler(conn: socket.socket, msg: dict) -> None:
            mid = msg["id"]
            if msg["method"] == "Browser.getWindowForTarget":
                res = {"windowId": 11, "bounds": {"windowState": "minimized"}}
            else:
                res = {}
            _send_server_frame(conn, 0x1, json.dumps({"id": mid, "result": res}).encode("utf-8"))

        srv = _FakeCDPServer(handler)
        try:
            real_pages = [{"id": "T1", "webSocketDebuggerUrl": srv.ws_url}]
            with mock.patch.object(browser, "cdp_pages", return_value=real_pages), \
                 mock.patch.object(browser.config, "cdp_port", return_value=srv.port), \
                 mock.patch.object(browser, "cdp_up", return_value=True):
                browser.ensure_browser(visible=True)
            methods = [m["method"] for m in srv.received]
            self.assertEqual(methods, ["Browser.getWindowForTarget", "Browser.setWindowBounds", "Page.bringToFront"])
        finally:
            srv.close()

        # Construction error (OSError/TimeoutError/CDPError) returns False cleanly.
        for exc in (OSError("refused"), TimeoutError("timed out"), cdp.CDPError("gone")):
            with mock.patch.object(browser, "cdp_pages", return_value=pages), \
                 mock.patch.object(browser.config, "cdp_port", return_value=9333), \
                 mock.patch.object(cdp, "CDPSession", side_effect=exc) as m_cls:
                self.assertFalse(browser.restore_window("T2"))
                m_cls.assert_called_once_with(9333, "T2", "ws://127.0.0.1:9333/devtools/page/T2")

    def test_cdp_session_minimize_window_and_focus_emulation(self) -> None:
        # Normal -> minimizes via Browser.setWindowBounds.
        sess = cdp.CDPSession.__new__(cdp.CDPSession)
        sess.send = mock.Mock(side_effect=[
            {"windowId": 9, "bounds": {"windowState": "normal"}},
            {},
        ])
        self.assertTrue(sess.minimize_window())
        self.assertEqual(
            sess.send.call_args_list,
            [
                mock.call("Browser.getWindowForTarget", timeout=5.0, retry=False),
                mock.call("Browser.setWindowBounds", {"windowId": 9, "bounds": {"windowState": "minimized"}}, timeout=5.0, retry=False),
            ],
        )

        # Already minimized -> does not call setWindowBounds.
        sess2 = cdp.CDPSession.__new__(cdp.CDPSession)
        sess2.send = mock.Mock(return_value={"windowId": 9, "bounds": {"windowState": "minimized"}})
        self.assertTrue(sess2.minimize_window())
        sess2.send.assert_called_once_with("Browser.getWindowForTarget", timeout=5.0, retry=False)

        # Focus emulation sends Emulation.setFocusEmulationEnabled without bringToFront.
        sess3 = cdp.CDPSession.__new__(cdp.CDPSession)
        sess3.send = mock.Mock(return_value={})
        self.assertTrue(sess3.set_focus_emulation(True))
        sess3.send.assert_called_once_with("Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=5.0, retry=False)

        # Browser.activate_composer uses focus emulation instead of Page.bringToFront.
        br = browser.Browser()
        fake_cdp = mock.Mock()
        br._cdp = fake_cdp
        br.activate_composer()
        fake_cdp.set_focus_emulation.assert_called_once_with(True)
        fake_cdp.bring_to_front.assert_not_called()
        fake_cdp.eval.assert_called_once()

    def test_ensure_browser_positions_bottom_left_unless_verifying(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td)
            with mock.patch.object(browser.config, "CACHE_DIR", cache_dir), \
                 mock.patch.object(browser.config, "headless_browser_enabled", return_value=False), \
                 mock.patch.object(browser, "browser_args", return_value=[]), \
                 mock.patch.object(browser, "cdp_up", return_value=True), \
                 mock.patch.object(browser, "position_window_bottom_left", return_value=True) as m_pos:
                browser.ensure_browser()
                m_pos.assert_called_once_with()

                # While verify-visible.flag exists, ensure_browser must NOT reposition Chrome.
                m_pos.reset_mock()
                (cache_dir / "verify-visible.flag").write_text("1\n", encoding="utf-8")
                browser.ensure_browser()
                m_pos.assert_not_called()

    def test_ensure_browser_delegates_to_server_and_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td)
            with mock.patch.object(browser.config, "CACHE_DIR", cache_dir), \
                 mock.patch.object(browser, "cdp_up", return_value=False), \
                 mock.patch.object(browser, "_ensure_browser_via_server", return_value=True) as m_srv, \
                 mock.patch.object(browser, "_launch_browser") as m_launch:
                browser.ensure_browser(visible=True)
                m_srv.assert_called_once_with(visible=True)
                m_launch.assert_not_called()

            with mock.patch.object(browser.config, "CACHE_DIR", cache_dir), \
                 mock.patch.object(browser, "cdp_up", return_value=False), \
                 mock.patch.object(browser, "_ensure_browser_via_server", return_value=False) as m_srv, \
                 mock.patch.object(browser, "_launch_browser") as m_launch:
                browser.ensure_browser(visible=None)
                m_srv.assert_called_once_with(visible=None)
                m_launch.assert_called_once_with(visible=None)

            with mock.patch.object(browser.config, "CACHE_DIR", cache_dir), \
                 mock.patch.object(browser, "cdp_up", return_value=False), \
                 mock.patch.object(browser, "_ensure_browser_via_server") as m_srv, \
                 mock.patch.object(browser, "_launch_browser") as m_launch:
                browser.ensure_browser(visible=False, via_server=False)
                m_srv.assert_not_called()
                m_launch.assert_called_once_with(visible=False)

    def test_ensure_browser_via_server_guardrails_and_token(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            server_pid_file = td_path / "server.pid"
            state_dir = td_path / "state"
            state_dir.mkdir()
            token_file = state_dir / "browser-ensure.token"

            # 1. AGY_GEMINI_BROWSER_DIRECT=1 bypasses delegation
            with mock.patch.dict(os.environ, {"AGY_GEMINI_BROWSER_DIRECT": "1"}):
                self.assertFalse(browser._ensure_browser_via_server(visible=True))

            # 2. Self-PID or dead PID bypasses delegation
            server_pid_file.write_text(str(os.getpid()), encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGY_GEMINI_BROWSER_DIRECT": ""}), \
                 mock.patch.object(browser.config, "SERVER_PID", server_pid_file):
                self.assertFalse(browser._ensure_browser_via_server(visible=None))

            server_pid_file.write_text("999999", encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGY_GEMINI_BROWSER_DIRECT": ""}), \
                 mock.patch.object(browser.config, "SERVER_PID", server_pid_file), \
                 mock.patch.object(browser.winplat, "pid_alive", return_value=False):
                self.assertFalse(browser._ensure_browser_via_server(visible=None))

            # 3. Missing token file returns False
            with mock.patch.dict(os.environ, {"AGY_GEMINI_BROWSER_DIRECT": ""}), \
                 mock.patch.object(browser.config, "SERVER_PID", server_pid_file), \
                 mock.patch.object(browser.winplat, "pid_alive", return_value=True), \
                 mock.patch.object(browser.config, "server_settings", return_value={"PORT": 8765, "STATE_DIR": str(state_dir)}):
                self.assertFalse(browser._ensure_browser_via_server(visible=True))

            # 4. Valid token sends custom header via proxy-free opener and returns True when CDP is up
            token_file.write_text("secret-token-123\n", encoding="utf-8")
            seen_reqs: list[object] = []

            class _FakeResp:
                status = 200
                def __enter__(self): return self
                def __exit__(self, *_a): return False

            class _FakeOpener:
                def open(self, req, timeout=None):
                    seen_reqs.append((req, timeout))
                    return _FakeResp()

            with mock.patch.dict(os.environ, {"AGY_GEMINI_BROWSER_DIRECT": ""}), \
                 mock.patch.object(browser.config, "SERVER_PID", server_pid_file), \
                 mock.patch.object(browser.winplat, "pid_alive", return_value=True), \
                 mock.patch.object(browser.config, "server_settings", return_value={"PORT": 8765, "STATE_DIR": str(state_dir)}), \
                 mock.patch.object(browser.urllib.request, "build_opener", return_value=_FakeOpener()) as m_opener, \
                 mock.patch.object(browser, "cdp_up", return_value=True):
                self.assertTrue(browser._ensure_browser_via_server(visible=True))
            self.assertEqual(len(seen_reqs), 1)
            req, timeout = seen_reqs[0]
            self.assertEqual(req.full_url, "http://127.0.0.1:8765/browser/ensure?visible=1")
            self.assertEqual(req.get_header("X-agy-browser-token"), "secret-token-123")
            self.assertEqual(timeout, 35.0)
            self.assertIsInstance(m_opener.call_args.args[0], browser.urllib.request.ProxyHandler)
            self.assertEqual(m_opener.call_args.args[0].proxies, {})

            # 5. URLError falls back cleanly to False
            class _FailOpener:
                def open(self, _req, timeout=None):
                    raise browser.urllib.error.URLError("refused")

            with mock.patch.dict(os.environ, {"AGY_GEMINI_BROWSER_DIRECT": ""}), \
                 mock.patch.object(browser.config, "SERVER_PID", server_pid_file), \
                 mock.patch.object(browser.winplat, "pid_alive", return_value=True), \
                 mock.patch.object(browser.config, "server_settings", return_value={"PORT": 8765, "STATE_DIR": str(state_dir)}), \
                 mock.patch.object(browser.urllib.request, "build_opener", return_value=_FailOpener()):
                self.assertFalse(browser._ensure_browser_via_server(visible=False))

    def test_browser_ensure_route_localhost_and_remote_guard(self) -> None:
        import asyncio
        from types import SimpleNamespace

        from agy_gemini.mcp import server

        tok = server._BROWSER_ENSURE_TOKEN

        # Non-loopback client IP rejected
        remote_req = SimpleNamespace(
            client=SimpleNamespace(host="100.64.0.5"),
            headers={"host": "127.0.0.1:8765", "x-agy-browser-token": tok},
            query_params={},
        )
        self.assertEqual(asyncio.run(server.browser_ensure_endpoint(remote_req)).status_code, 403)

        # Tunnel / proxy-forwarded request on 127.0.0.1 rejected
        proxied_req = SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            headers={"host": "127.0.0.1:8765", "cf-connecting-ip": "203.0.113.5", "x-agy-browser-token": tok},
            query_params={},
        )
        self.assertEqual(asyncio.run(server.browser_ensure_endpoint(proxied_req)).status_code, 403)

        # Non-loopback Host header rejected
        bad_host_req = SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            headers={"host": "tunnel.example.com", "x-agy-browser-token": tok},
            query_params={},
        )
        self.assertEqual(asyncio.run(server.browser_ensure_endpoint(bad_host_req)).status_code, 403)

        # Missing or wrong token rejected (blocks browser CSRF)
        no_tok_req = SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            headers={"host": "127.0.0.1:8765"},
            query_params={"visible": "1"},
        )
        self.assertEqual(asyncio.run(server.browser_ensure_endpoint(no_tok_req)).status_code, 403)

        wrong_tok_req = SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            headers={"host": "127.0.0.1:8765", "x-agy-browser-token": "wrong"},
            query_params={"visible": "1"},
        )
        self.assertEqual(asyncio.run(server.browser_ensure_endpoint(wrong_tok_req)).status_code, 403)

        # Direct loopback with valid token succeeds
        local_req = SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            headers={"host": "127.0.0.1:8765", "x-agy-browser-token": tok},
            query_params={"visible": "1"},
        )
        with mock.patch.object(browser, "ensure_browser") as m_ensure, \
             mock.patch.object(server.config, "read_pid", return_value=26500):
            resp_200 = asyncio.run(server.browser_ensure_endpoint(local_req))
        self.assertEqual(resp_200.status_code, 200)
        m_ensure.assert_called_once_with(visible=True, via_server=False)
        body = json.loads(resp_200.body.decode("utf-8"))
        self.assertEqual(body, {"ok": True, "pid": 26500})

    def test_allow_click_js_clicks_paired_bare_allow_only_when_prefer_all(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not found on PATH")
        harness = r"""
const fs = require("fs");
const items = JSON.parse(fs.readFileSync(0, "utf8"));
const results = [];
for (const { body, mode } of items) {
  const clicked = [];
  function makeBtn(text, opts = {}) {
    return {
      innerText: text,
      disabled: !!opts.disabled,
      parentElement: null,
      getAttribute(name) { return name === "aria-disabled" && opts.ariaDisabled ? "true" : null; },
      click() { clicked.push(text); },
      querySelectorAll() { return []; },
    };
  }
  const bodyNode = { tag: "BODY", parentElement: null };
  const htmlNode = { tag: "HTML", parentElement: null };
  bodyNode.parentElement = htmlNode;
  function makeContainer(buttons, parent = bodyNode) {
    const c = {
      parentElement: parent,
      querySelectorAll(sel) { return sel === "button" ? buttons : []; },
    };
    for (const b of buttons) b.parentElement = c;
    return c;
  }
  let allBtns = [];
  if (mode === "paired_ascii") {
    const b1 = makeBtn("Don't allow");
    const b2 = makeBtn("Allow");
    makeContainer([b1, b2]);
    allBtns = [b1, b2];
  } else if (mode === "paired_curly") {
    const b1 = makeBtn("Don\u2019t allow");
    const b2 = makeBtn("Allow");
    makeContainer([b1, b2]);
    allBtns = [b1, b2];
  } else if (mode === "standalone") {
    const b1 = makeBtn("Allow");
    makeContainer([b1]);
    allBtns = [b1];
  } else if (mode === "priority") {
    const b1 = makeBtn("Don't allow");
    const b2 = makeBtn("Allow");
    const b3 = makeBtn("Allow once");
    const b4 = makeBtn("Always allow");
    makeContainer([b1, b2, b3, b4]);
    allBtns = [b1, b2, b3, b4];
  } else if (mode === "disabled") {
    const b1 = makeBtn("Don't allow");
    const b2 = makeBtn("Allow", { ariaDisabled: true });
    makeContainer([b1, b2]);
    allBtns = [b1, b2];
  }
  const document = {
    body: bodyNode,
    documentElement: htmlNode,
    querySelectorAll(sel) { return sel === "button" ? allBtns : []; },
  };
  const fn = new Function("document", body + "return allowed;");
  const allowed = fn(document);
  results.push({ allowed, clicked });
}
console.log(JSON.stringify(results));
"""
        cases = [
            (True, "paired_ascii", "Allow", ["Allow"]),
            (True, "paired_curly", "Allow", ["Allow"]),
            (True, "standalone", "", []),
            (True, "priority", "Always allow", ["Always allow"]),
            (True, "disabled", "", []),
            (False, "paired_ascii", "", []),
            (False, "priority", "Allow once", ["Allow once"]),
        ]
        payload = [{"body": browser.Browser._allow_click_js_body(prefer_all), "mode": mode} for prefer_all, mode, _, _ in cases]
        r = subprocess.run([node, "-e", harness], input=json.dumps(payload), capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, f"node failed: {r.stderr}")
        got_list = json.loads(r.stdout.strip())
        self.assertEqual(len(got_list), len(cases))
        for (prefer_all, mode, want_allowed, want_clicked), got in zip(cases, got_list, strict=True):
            self.assertEqual(got, {"allowed": want_allowed, "clicked": want_clicked}, f"case={prefer_all}/{mode}")

    def test_browser_eval_records_and_clears_last_cdp_error(self) -> None:
        br = browser.Browser()
        fake = mock.Mock()
        br._cdp = fake
        fake.eval.side_effect = cdp.CDPError("CDP session is closed")
        self.assertIsNone(br.eval("1+1", retry=True))
        self.assertEqual(br.last_cdp_error, "CDP session is closed")
        fake.eval.side_effect = None
        fake.eval.return_value = 2
        self.assertEqual(br.eval("1+1", retry=True), 2)
        self.assertEqual(br.last_cdp_error, "")

    def test_click_element_center_retries_read_only_lookup_only(self) -> None:
        sess = cdp.CDPSession.__new__(cdp.CDPSession)
        sess.eval = mock.Mock(return_value={"x": 10, "y": 20})
        sess.send = mock.Mock(return_value={})
        sess._click_element_center("({x:10,y:20})", "missing")
        sess.eval.assert_called_once_with("({x:10,y:20})", timeout=10.0, await_promise=False, retry=True)
        for call in sess.send.call_args_list:
            self.assertNotIn("retry", call.kwargs)

    def test_minimize_window_moves_top_left_to_bottom_left_before_minimizing(self) -> None:
        calls: list[tuple[str, dict | None]] = []

        def fake_send(method: str, params: dict | None = None, timeout: float = 30.0, *, retry: bool = False):
            calls.append((method, params))
            if method == "Browser.getWindowForTarget":
                return {"windowId": 42, "bounds": {"left": 0, "top": 0, "width": 800, "height": 600, "windowState": "normal"}}
            return {}

        sess = cdp.CDPSession.__new__(cdp.CDPSession)
        sess.send = fake_send
        self.assertTrue(sess.minimize_window(work_area=(0, 0, 1920, 1040)))
        self.assertEqual(
            calls,
            [
                ("Browser.getWindowForTarget", None),
                ("Browser.setWindowBounds", {"windowId": 42, "bounds": {"left": 0, "top": 440}}),
                ("Browser.setWindowBounds", {"windowId": 42, "bounds": {"windowState": "minimized"}}),
            ],
        )

        # Does not move a window the user already positioned elsewhere.
        calls.clear()

        def fake_send_moved(method: str, params: dict | None = None, timeout: float = 30.0, *, retry: bool = False):
            calls.append((method, params))
            if method == "Browser.getWindowForTarget":
                return {"windowId": 42, "bounds": {"left": 300, "top": 200, "width": 800, "height": 600, "windowState": "normal"}}
            return {}

        sess.send = fake_send_moved
        self.assertTrue(sess.minimize_window(work_area=(0, 0, 1920, 1040)))
        self.assertEqual(
            calls,
            [
                ("Browser.getWindowForTarget", None),
                ("Browser.setWindowBounds", {"windowId": 42, "bounds": {"windowState": "minimized"}}),
            ],
        )

    def test_tab_new_opens_normal_active_tab_without_minimizing(self) -> None:
        br = browser.Browser()
        with mock.patch.object(cdp, "create_tab", return_value=("T-ACT", "ws://127.0.0.1/t")) as m_create, \
             mock.patch.object(cdp, "CDPSession", return_value=mock.Mock()), \
             mock.patch.object(browser, "minimize_window", return_value=True) as m_min:
            br.run("tab", "new", "https://gemini.google.com/app")
        m_create.assert_called_once()
        self.assertFalse(m_create.call_args.kwargs.get("background", False))
        m_min.assert_not_called()

    def test_cdp_session_position_window_bottom_left_restores_minimized_and_moves_top_left(self) -> None:
        sess = cdp.CDPSession.__new__(cdp.CDPSession)
        calls: list[tuple[str, dict | None]] = []

        def fake_send(method: str, params: dict | None = None, timeout: float = 30.0, *, retry: bool = False):
            calls.append((method, params))
            if method == "Browser.getWindowForTarget":
                return {"windowId": 42, "bounds": {"left": 0, "top": 0, "width": 800, "height": 600, "windowState": "minimized"}}
            return {}

        sess.send = fake_send
        self.assertTrue(sess.position_window_bottom_left(work_area=(0, 0, 1920, 1040)))
        self.assertEqual(
            calls,
            [
                ("Browser.getWindowForTarget", None),
                ("Browser.setWindowBounds", {"windowId": 42, "bounds": {"windowState": "normal"}}),
                ("Browser.setWindowBounds", {"windowId": 42, "bounds": {"left": 0, "top": 440}}),
            ],
        )

    def test_close_chat_tabs_respects_skip_targets_and_forgets_session_tab(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agyg-close-tabs-") as td:
            tmp = Path(td)
            url = "https://gemini.google.com/app/deadbeef0001"
            closed: list[str] = []
            with mock.patch.object(browser.config, "SESSION_TABS_FILE", tmp / "session-tabs.json"), \
                 mock.patch.object(browser, "cdp_pages", return_value=[{"id": "T0", "url": "about:blank"}, {"id": "T1", "url": url}, {"id": "T2", "url": url}]), \
                 mock.patch.object(browser, "close_cdp_target", side_effect=lambda tid: closed.append(tid)):
                browser.write_session_tabs({"deadbeef0001": {"target_id": "T1", "url": url, "ts": 100.0}})
                n = browser.close_chat_tabs(url, skip_targets={"T2"})
                self.assertEqual(n, 1)
                self.assertEqual(closed, ["T1"])
                self.assertIn("deadbeef0001", browser.read_session_tabs())
                n2 = browser.close_chat_tabs(url)
                self.assertEqual(n2, 2)
                self.assertNotIn("deadbeef0001", browser.read_session_tabs())

    def test_close_chat_tabs_opens_blank_anchor_before_closing_last_tab(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agyg-close-last-") as td:
            tmp = Path(td)
            url = "https://gemini.google.com/app/deadbeef0002"
            events: list[str] = []
            with mock.patch.object(browser.config, "SESSION_TABS_FILE", tmp / "session-tabs.json"), \
                 mock.patch.object(browser, "cdp_pages", return_value=[{"id": "T1", "url": url}]), \
                 mock.patch.object(cdp, "create_tab", side_effect=lambda *a, **kw: events.append("create_blank") or ("T-BLANK", "ws://127.0.0.1/b")) as m_create, \
                 mock.patch.object(browser, "close_cdp_target", side_effect=lambda tid: events.append(f"close:{tid}")):
                n = browser.close_chat_tabs(url)
                self.assertEqual(n, 1)
                m_create.assert_called_once()
                self.assertEqual(events, ["create_blank", "close:T1"])

    def test_banners_js_standalone_eval_without_generating(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not found on PATH")
        harness = (
            'const el = { closest: () => null, getBoundingClientRect: () => ({ width: 100, height: 24 }), innerText: "Usage limit reached" };'
            'globalThis.document = { querySelectorAll: () => [el] };'
            'globalThis.getComputedStyle = () => ({ visibility: "visible", display: "block" });'
            'const res1 = (()=>{' + browser.BANNERS_JS + 'return banners;})();'
            'const res2 = (()=>{const generating = true;' + browser.BANNERS_JS + 'return banners;})();'
            'console.log(JSON.stringify({ res1, res2 }));'
        )
        r = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, f"BANNERS_JS runtime error:\n{r.stderr}")
        out = json.loads(r.stdout.strip())
        self.assertEqual(out["res1"], ["Usage limit reached"])
        self.assertEqual(out["res2"], [])

    def test_close_cdp_target_opens_blank_anchor_before_closing_last_tab(self) -> None:
        events: list[str] = []
        with mock.patch.object(browser, "cdp_pages", return_value=[{"id": "T1", "url": "https://gemini.google.com/app"}]), \
             mock.patch.object(cdp, "create_tab", side_effect=lambda port, url, **kw: events.append(f"create:{url}") or ("T-BLANK", "ws://127.0.0.1/b")) as m_create, \
             mock.patch.object(cdp, "close_tab", side_effect=lambda port, tid, **kw: events.append(f"close:{tid}") or True):
            self.assertTrue(browser.close_cdp_target("T1", port=9444))
            m_create.assert_called_once()
            self.assertEqual(events, ["create:about:blank", "close:T1"])

        # If creating the anchor tab fails, refuse to close the last tab and return False.
        with mock.patch.object(browser, "cdp_pages", return_value=[{"id": "T1", "url": "https://gemini.google.com/app"}]), \
             mock.patch.object(cdp, "create_tab", side_effect=cdp.CDPError("boom")), \
             mock.patch.object(cdp, "close_tab") as m_close:
            self.assertFalse(browser.close_cdp_target("T1", port=9444))
            m_close.assert_not_called()

        # Browser.close(close_target=True) routes through close_cdp_target.
        br = browser.Browser(session="test-safe-close")
        br.target_id = "T1"
        br._cdp = mock.Mock(target_id="T1")
        with mock.patch.object(browser, "close_cdp_target", return_value=True) as m_safe_close:
            br.close(close_target=True)
        m_safe_close.assert_called_once_with("T1", br.port)
        self.assertEqual(br.target_id, "")


if __name__ == "__main__":
    unittest.main()
