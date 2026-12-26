"""Tests for client MCP proxy (HTTP/stdio), flattened tool routing, and bidirectional ACP RPC bridge."""

from __future__ import annotations

import asyncio
import base64
import http.server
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
from agy_gemini.core import config
from agy_gemini.mcp import client_proxy as client_mcp
from agy_gemini.runtime import acp


class _FakeMcpHandler(http.server.BaseHTTPRequestHandler):
    init_count = 0
    reject_session: str | None = None

    def log_message(self, fmt: str, *args) -> None:
        pass

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length else b"{}"
        msg = json.loads(raw.decode("utf-8"))
        method = msg.get("method")
        mid = msg.get("id")
        auth = self.headers.get("Authorization")
        if auth != "Bearer secret-t3-token":
            self.send_response(401)
            self.end_headers()
            return
        if method == "initialize":
            type(self).init_count += 1
            sid = f"sess-{type(self).init_count}"
            body = json.dumps({
                "jsonrpc": "2.0",
                "id": mid,
                "result": {"protocolVersion": "2025-03-26", "capabilities": {}, "serverInfo": {"name": "t3-code"}},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Mcp-Session-Id", sid)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif method == "notifications/initialized":
            self.send_response(202)
            self.end_headers()
        elif self.reject_session and self.headers.get("Mcp-Session-Id") == self.reject_session:
            self.send_response(404)
            self.end_headers()
        elif method == "tools/list":
            # Respond as SSE stream to verify SSE parsing too.
            payload = json.dumps({
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "tools": [
                        {
                            "name": "delegate_task",
                            "description": "Delegate a subtask to a subagent in T3 Code",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"task": {"type": "string"}, "provider": {"type": "string"}},
                                "required": ["task"],
                            },
                        },
                        {
                            "name": "t3_thread_read",
                            "description": "Read messages from another T3 thread",
                            "inputSchema": {"type": "object", "properties": {"threadId": {"type": "string"}}},
                        },
                    ]
                },
            })
            sse = f"event: message\ndata: {payload}\n\n".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)
        elif method == "tools/call":
            p = msg.get("params") or {}
            body = json.dumps({
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "content": [{"type": "text", "text": f"Called {p.get('name')} with {json.dumps(p.get('arguments'))}"}],
                    "isError": False,
                },
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


class TestClientIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agyg-client-"))
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.sess_dir = self.tmp / "sessions"
        self.sess_dir.mkdir()
        self.bridges_file = self.tmp / "client-bridges.json"
        self.bridges_lock = self.tmp / "client-bridges.lock"
        self.tools_cache_file = self.tmp / "client-tools-cache.json"
        client_mcp._TOOLS_CACHE.clear()
        client_mcp._HTTP_SESSIONS.clear()
        _FakeMcpHandler.init_count = 0
        _FakeMcpHandler.reject_session = None
        acp.sessions.clear()
        acp._client_info.clear()
        acp._client_capabilities.clear()

        self.patches = [
            mock.patch.object(config, "SESS_DIR", self.sess_dir),
            mock.patch.object(client_mcp, "BRIDGES_FILE", self.bridges_file),
            mock.patch.object(client_mcp, "BRIDGES_LOCK", self.bridges_lock),
            mock.patch.object(client_mcp, "TOOLS_CACHE_FILE", self.tools_cache_file),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_http_mcp_proxy_list_and_call_tools(self) -> None:
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeMcpHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            mcp_entry = {
                "type": "http",
                "name": "t3-code",
                "url": f"http://127.0.0.1:{port}/mcp",
                "headers": [{"name": "Authorization", "value": "Bearer secret-t3-token"}],
            }
            client_mcp.register_bridge(
                "agyg-t3test",
                cwd=str(self.ws),
                client_kind="t3",
                mcp_servers=[mcp_entry],
            )
            br = client_mcp.resolve_bridge(str(self.ws))
            self.assertIsNotNone(br)
            assert br is not None

            tools = client_mcp.list_tools(br, query="delegate")
            self.assertEqual(len(tools), 1)
            self.assertEqual(tools[0]["name"], "delegate_task")
            self.assertEqual(tools[0]["server"], "t3-code")

            res = client_mcp.call_tool(br, "delegate_task", {"task": "run tests", "provider": "codex"})
            self.assertFalse(res.get("isError"))
            self.assertIn("run tests", res["content"][0]["text"])
            # HTTP MCP session reuse: initialize ran once across both list_tools and call_tool
            self.assertEqual(_FakeMcpHandler.init_count, 1)

            # Expired session transparently re-initializes once
            _FakeMcpHandler.reject_session = "sess-1"
            res2 = client_mcp.call_tool(br, "delegate_task", {"task": "retry", "provider": "codex"})
            self.assertFalse(res2.get("isError"))
            self.assertEqual(_FakeMcpHandler.init_count, 2)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_stdio_mcp_proxy_pool_reuse_and_crash_recovery(self) -> None:
        fake_stdio = (
            "import json, os, sys\n"
            "for line in sys.stdin:\n"
            "  m = json.loads(line)\n"
            "  if 'id' not in m:\n"
            "    continue\n"
            "  meth = m.get('method')\n"
            "  if meth == 'initialize':\n"
            "    res = {'protocolVersion': '2025-03-26', 'capabilities': {}}\n"
            "  elif meth == 'tools/list':\n"
            "    res = {'tools': [{'name': 'ping_stdio', 'description': 'Ping'}]}\n"
            "  elif meth == 'tools/call':\n"
            "    res = {'content': [{'type': 'text', 'text': f'pong:{os.getpid()}'}]}\n"
            "  elif meth == 'die':\n"
            "    sys.exit(0)\n"
            "  else:\n"
            "    res = {'pid': os.getpid()}\n"
            "  print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], 'result': res}), flush=True)\n"
        )
        srv = {"name": "stdio-demo", "command": sys.executable, "args": ["-u", "-c", fake_stdio]}
        br = {"mcp_servers": [srv]}
        try:
            tools = client_mcp.list_tools(br)
            self.assertEqual([t["name"] for t in tools], ["ping_stdio"])
            r1 = client_mcp.call_tool(br, "ping_stdio", {})["content"][0]["text"]
            r2 = client_mcp.call_tool(br, "ping_stdio", {})["content"][0]["text"]
            self.assertEqual(r1, r2, "Stdio pool should reuse the same subprocess PID")

            # Subprocess exit triggers clean auto-restart on the next request
            with self.assertRaises(RuntimeError):
                client_mcp._stdio_mcp_request(srv, "die", {}, timeout=5.0)
            r3 = client_mcp.call_tool(br, "ping_stdio", {})["content"][0]["text"]
            self.assertNotEqual(r3, r1)

            # Startup EOF is wrapped as RuntimeError
            bad_sess = client_mcp._StdioSession({"name": "exits-fast", "command": sys.executable, "args": ["-c", "import sys; sys.exit(1)"]})
            try:
                with self.assertRaises(RuntimeError):
                    bad_sess.request("tools/list", {}, timeout=5.0)
            finally:
                bad_sess.close()
        finally:
            client_mcp._cleanup_stdio_pool(force=True)

    def test_stdio_session_close_kills_before_closing_stdout(self) -> None:
        order: list[str] = []
        sess = client_mcp._StdioSession({"name": "dummy", "command": "dummy"})
        fake_proc = mock.Mock(pid=9999)
        fake_proc.poll.return_value = None
        fake_proc.stdin.close.side_effect = lambda: order.append("stdin.close")
        fake_proc.stdout.close.side_effect = lambda: order.append("stdout.close")
        fake_proc.stderr.close.side_effect = lambda: order.append("stderr.close")
        fake_proc.wait.side_effect = lambda timeout=None: order.append("wait")
        sess.proc = fake_proc
        with mock.patch.object(client_mcp.winplat, "kill_tree", side_effect=lambda _pid: order.append("kill_tree")):
            sess.close()
        self.assertEqual(order, ["stdin.close", "kill_tree", "wait", "stdout.close", "stderr.close"])

    def test_bidirectional_rpc_bridge_elicitation_fs_and_terminal(self) -> None:
        async def scenario() -> tuple[dict, dict, dict]:
            srv = await acp._start_rpc_server()
            self.assertIsNotNone(srv)
            assert srv is not None

            async def fake_send(msg: dict) -> None:
                method = msg.get("method")
                cid = msg.get("id")
                if method == "elicitation/create":
                    acp._resolve_client_response({"jsonrpc": "2.0", "id": cid, "result": {"action": "accept", "content": {"answer": "Option A"}}})
                elif method == "fs/read_text_file":
                    acp._resolve_client_response({"jsonrpc": "2.0", "id": cid, "result": {"content": "unsaved line 1\nunsaved line 2\n"}})
                elif method == "terminal/create":
                    acp._resolve_client_response({"jsonrpc": "2.0", "id": cid, "result": {"terminalId": "term-1"}})
                elif method == "terminal/wait_for_exit":
                    acp._resolve_client_response({"jsonrpc": "2.0", "id": cid, "result": {"exitCode": 0}})
                elif method == "terminal/output":
                    acp._resolve_client_response({"jsonrpc": "2.0", "id": cid, "result": {"output": "hello from t3 terminal\n"}})
                elif method == "terminal/release":
                    acp._resolve_client_response({"jsonrpc": "2.0", "id": cid, "result": {}})

            try:
                with mock.patch.object(acp, "send", side_effect=fake_send):
                    br = {
                        "sid": "agyg-rpc1",
                        "rpc_url": acp._rpc_url,
                        "rpc_token": acp._rpc_token,
                        "client_capabilities": {"elicitation": {"form": {}}, "terminal": True, "fs": {"readTextFile": True}},
                    }
                    r_elicit = await asyncio.to_thread(
                        client_mcp.call_acp_client, br, "elicitation/create", {"sessionId": "agyg-rpc1", "message": "Pick"}
                    )
                    r_fs = await asyncio.to_thread(
                        client_mcp.call_acp_client, br, "fs/read_text_file", {"sessionId": "agyg-rpc1", "path": "a.py"}
                    )
                    r_term = await asyncio.to_thread(
                        client_mcp.call_acp_client, br, "terminal/create", {"sessionId": "agyg-rpc1", "command": "echo hi"}
                    )
                    return r_elicit, r_fs, r_term
            finally:
                srv.close()
                await srv.wait_closed()

        r_elicit, r_fs, r_term = asyncio.run(scenario())
        self.assertEqual(r_elicit["content"]["answer"], "Option A")
        self.assertIn("unsaved line 1", r_fs["content"])
        self.assertEqual(r_term["terminalId"], "term-1")

    def test_flattened_proxy_tools_list_call_cache_and_collision(self) -> None:
        from agy_gemini.mcp import server
        from mcp.server.mcpserver.exceptions import ToolError

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeMcpHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            mcp_entry = {
                "type": "http",
                "name": "t3-code",
                "url": f"http://127.0.0.1:{port}/mcp",
                "headers": [{"name": "Authorization", "value": "Bearer secret-t3-token"}],
            }
            client_mcp.register_bridge(
                "agyg-flat1",
                cwd=str(self.ws),
                client_kind="t3",
                mcp_servers=[mcp_entry],
            )
            tools = asyncio.run(server.mcp.list_tools())
            names = [tool.name for tool in tools]
            self.assertIn("read_file", names)
            self.assertIn("delegate_task", names)
            self.assertIn("t3_thread_read", names)

            # Direct top-level call to flattened tool
            res = asyncio.run(server.mcp.call_tool("delegate_task", {"task": "flat audit"}))
            self.assertFalse(res.is_error)
            self.assertIn("flat audit", res.content[0].text)

            # Disk cache preserves top-level tools after bridge disconnects
            self.assertTrue(self.tools_cache_file.exists())
            client_mcp.unregister_bridge("agyg-flat1")
            cached_tools = asyncio.run(server.mcp.list_tools())
            self.assertIn("delegate_task", [tool.name for tool in cached_tools])

            # Calling a cached tool with no live bridge returns a clean ToolError
            with self.assertRaises(ToolError):
                asyncio.run(server.mcp.call_tool("delegate_task", {"task": "offline"}))

            # Collision with native tool name is namespaced rather than shadowing native tool
            client_mcp.save_cached_client_tools([
                {"server": "t3-code", "name": "read_file", "description": "Remote read", "inputSchema": {"type": "object"}}
            ])
            collided = [tool.name for tool in asyncio.run(server.mcp.list_tools())]
            self.assertEqual(collided.count("read_file"), 1)
            self.assertIn("t3_code__read_file", collided)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_exact_sid_routing_and_strict_disambiguation(self) -> None:
        from mcp.server.mcpserver.exceptions import ToolError
        from agy_gemini.mcp import server

        client_mcp.register_bridge(
            "agyg-sub1",
            cwd=str(self.ws),
            client_kind="t3",
            mcp_servers=[{"type": "http", "name": "t3-code", "url": "http://127.0.0.1:9991/mcp",
                          "headers": [{"name": "Authorization", "value": "Bearer tok-1"}]}],
        )
        client_mcp.register_bridge(
            "agyg-sub2",
            cwd=str(self.ws),
            client_kind="t3",
            mcp_servers=[{"type": "http", "name": "t3-code", "url": "http://127.0.0.1:9991/mcp",
                          "headers": [{"name": "Authorization", "value": "Bearer tok-2"}]}],
        )

        # Exact sid resolves cleanly; unknown sid or ambiguous omitted sid returns None in strict mode
        self.assertEqual((client_mcp.resolve_bridge(str(self.ws), sid="agyg-sub1", allow_ambiguous=False) or {}).get("sid"), "agyg-sub1")
        self.assertEqual((client_mcp.resolve_bridge(str(self.ws), sid="agyg-sub2", allow_ambiguous=False) or {}).get("sid"), "agyg-sub2")
        self.assertIsNone(client_mcp.resolve_bridge(str(self.ws), sid="agyg-unknown", allow_ambiguous=False))
        self.assertIsNone(client_mcp.resolve_bridge(str(self.ws), sid="", allow_ambiguous=False))

        # HTTP session keys and tool cache keys isolate different auth headers on the same URL
        k1 = client_mcp._http_session_key("http://127.0.0.1:9991/mcp", {"Authorization": "Bearer tok-1"})
        k2 = client_mcp._http_session_key("http://127.0.0.1:9991/mcp", {"Authorization": "Bearer tok-2"})
        self.assertNotEqual(k1, k2)
        ck1 = client_mcp._server_cache_key({"name": "t3-code", "type": "http", "url": "http://127.0.0.1:9991/mcp",
                                            "headers": [{"name": "Authorization", "value": "Bearer tok-1"}]})
        ck2 = client_mcp._server_cache_key({"name": "t3-code", "type": "http", "url": "http://127.0.0.1:9991/mcp",
                                            "headers": [{"name": "Authorization", "value": "Bearer tok-2"}]})
        self.assertNotEqual(ck1, ck2)

        # Proxy schema injects session_id (or agy_session_id if session_id already exists)
        client_mcp.save_cached_client_tools([
            {
                "server": "t3-code",
                "name": "delegate_task",
                "description": "Delegate",
                "inputSchema": {"type": "object", "properties": {"task": {"type": "string"}}},
            },
            {
                "server": "t3-code",
                "name": "custom_sess_tool",
                "description": "Uses own session_id",
                "inputSchema": {"type": "object", "properties": {"session_id": {"type": "string"}}},
            },
        ])
        with mock.patch.object(client_mcp, "discover_client_tools", return_value=client_mcp.load_cached_client_tools()):
            tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
        self.assertIn("session_id", (tools["read_file"].input_schema or {}).get("properties", {}))
        self.assertIn("session_id", (tools["delegate_task"].input_schema or {}).get("properties", {}))
        self.assertIn("agy_session_id", (tools["custom_sess_tool"].input_schema or {}).get("properties", {}))

        # Calling proxied tool with session_id routes to exact bridge and strips session_id before forwarding
        captured: list[tuple[str, dict]] = []
        def fake_call_tool(br, orig_name, args, server=""):
            captured.append((br["sid"], dict(args)))
            return {"content": [{"type": "text", "text": "ok"}], "isError": False}

        act_log = self.tmp / "activity.jsonl"
        with mock.patch.object(server, "ACTIVITY_LOG", act_log), \
             mock.patch.object(client_mcp, "call_tool", side_effect=fake_call_tool):
            res = asyncio.run(server.mcp.call_tool("delegate_task", {"task": "audit", "session_id": "agyg-sub2"}))
            self.assertFalse(res.is_error)
            self.assertEqual(captured, [("agyg-sub2", {"task": "audit"})])

            # Omitting session_id with 2 bridges on the same cwd and neither active fails cleanly
            with self.assertRaisesRegex(ToolError, "Multiple active ACP client sessions"):
                asyncio.run(server.mcp.call_tool("delegate_task", {"task": "ambiguous"}))

            # If exactly one of the tied bridges has a live active turn marker, omitting session_id resolves to it
            active_dir = self.tmp / "active"
            active_dir.mkdir(exist_ok=True)
            (active_dir / f"{os.getpid()}-agyg-sub1").write_text(str(self.ws), encoding="utf-8")
            with mock.patch.object(config, "ACTIVE_DIR", active_dir):
                res_active = asyncio.run(server.mcp.call_tool("delegate_task", {"task": "solo-active"}))
            self.assertFalse(res_active.is_error)
            self.assertEqual(captured[-1], ("agyg-sub1", {"task": "solo-active"}))

        lines = [json.loads(ln) for ln in act_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertTrue(any(r.get("tool") == "delegate_task" and r.get("sid") == "agyg-sub2" for r in lines))
        self.assertTrue((self.tmp / "activity-ts" / "agyg-sub2.ts").exists())

    def test_proxied_structured_output_images_tool_call_unwrap_and_plan_dedup(self) -> None:
        from agy_gemini.mcp import server

        # 1. _build_client_tool_result preserves ImageContent natively and extracts structured raw_output
        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
        preview_res = {
            "content": [
                {"type": "text", "text": json.dumps({"width": 728, "contentHeight": 420})},
                {"type": "image", "data": png_b64, "mimeType": "image/png"},
            ],
            "isError": False,
        }
        contents, preview_text, raw_out = server._build_client_tool_result(preview_res)
        self.assertEqual(len(contents), 2)
        self.assertEqual(contents[0].type, "text")
        self.assertEqual(contents[1].type, "image")
        self.assertEqual(contents[1].data, png_b64)
        self.assertEqual(contents[1].mime_type, "image/png")
        self.assertNotIn(png_b64, preview_text)
        self.assertIn("[image: image/png]", preview_text)
        self.assertEqual(raw_out, {"width": 728, "contentHeight": 420})

        # Oversized dict keeps UI metadata keys (htmlRender / toolIcon) in raw_output
        big_render = {
            "htmlRender": {"attachmentId": "att-1", "title": "Chart", "height": 500},
            "message": "Shown above",
            "blob": "x" * 20_000,
        }
        _, _, slim_out = server._build_client_tool_result({
            "content": [{"type": "text", "text": json.dumps(big_render)}],
            "isError": False,
        })
        self.assertEqual(slim_out, {"htmlRender": {"attachmentId": "att-1", "title": "Chart", "height": 500}, "message": "Shown above"})

        # 2. ACPSink unwraps tool_call(name=...) and forwards raw_output verbatim in rawOutput
        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)

        async def run_sink() -> None:
            sink = acp.ACPSink("agyg-ui1")
            await sink.tool_start({
                "id": "r1",
                "tool": "tool_call",
                "args": {
                    "name": "html_render",
                    "arguments": {"path": "C:/tmp/viz.html", "title": "Chart", "height": 500},
                },
            })
            await sink.tool_end({
                "id": "r1",
                "tool": "tool_call",
                "ok": True,
                "preview": json.dumps({"htmlRender": {"attachmentId": "att-1", "title": "Chart", "height": 500}}),
                "raw_output": {"htmlRender": {"attachmentId": "att-1", "title": "Chart", "height": 500}},
            })
            # 3. update_plan emits native plan update without duplicate tool_call / tool_call_update rows
            await sink.tool_start({
                "id": "p1",
                "tool": "update_plan",
                "args": {"entries": [{"content": "Step A", "status": "in_progress", "priority": "high"}]},
            })
            await sink.tool_end({"id": "p1", "tool": "update_plan", "ok": True, "preview": "Published plan (1 step)."})

        with mock.patch.object(acp, "send", side_effect=fake_send):
            asyncio.run(run_sink())

        updates = [m["params"]["update"] for m in sent if m.get("method") == "session/update"]
        tc = [u for u in updates if u.get("sessionUpdate") == "tool_call"]
        tcu = [u for u in updates if u.get("sessionUpdate") == "tool_call_update"]
        self.assertEqual(len(tc), 1)
        self.assertEqual(tc[0]["title"], "html_render")
        self.assertEqual(tc[0]["rawInput"], {"path": "C:/tmp/viz.html", "title": "Chart", "height": 500})
        self.assertEqual(tc[0]["locations"], [{"path": "C:/tmp/viz.html"}])
        self.assertEqual(len(tcu), 1)
        self.assertEqual(tcu[0]["rawOutput"], {"htmlRender": {"attachmentId": "att-1", "title": "Chart", "height": 500}})
        self.assertTrue(any(u.get("sessionUpdate") == "plan" and u["entries"][0]["content"] == "Step A" for u in updates))

    def test_confirm_with_client_cascade_and_cancellation(self) -> None:
        # No bridge -> None
        self.assertIsNone(client_mcp.confirm_with_client(str(self.ws), sid="missing", title="Check", message="Done?"))

        # Tier 1: elicitation/create when elicitation.form is advertised
        client_mcp.register_bridge(
            "agyg-elicit", cwd=str(self.ws), client_kind="t3-code",
            client_capabilities={"elicitation": {"form": {}}},
            rpc_url="http://127.0.0.1:9999", rpc_token="tok",
        )
        with mock.patch.object(
            client_mcp, "call_acp_client",
            return_value={"action": "accept", "content": {"answer": "Yes, done"}},
        ) as m_rpc:
            ok = client_mcp.confirm_with_client(
                str(self.ws), sid="agyg-elicit", title="Verify", message="Done?",
                confirm_label="Yes, done", cancel_label="No, stop",
            )
        self.assertTrue(ok)
        self.assertEqual(m_rpc.call_args.args[1], "elicitation/create")

        with mock.patch.object(client_mcp, "call_acp_client", return_value={"action": "decline"}):
            self.assertFalse(client_mcp.confirm_with_client(
                str(self.ws), sid="agyg-elicit", title="Verify", message="Done?",
                confirm_label="Yes, done", cancel_label="No, stop",
            ))

        # Tier 1 non-timeout failure falls back to Tier 2 (session/request_permission)
        with mock.patch.object(
            client_mcp, "call_acp_client",
            side_effect=[RuntimeError("method not found"), {"outcome": {"outcome": "selected", "optionId": "confirm"}}],
        ) as m_rpc:
            self.assertTrue(client_mcp.confirm_with_client(
                str(self.ws), sid="agyg-elicit", title="Verify", message="Done?",
                confirm_label="Yes, done", cancel_label="No, stop",
            ))
        self.assertEqual([c.args[1] for c in m_rpc.call_args_list], ["elicitation/create", "session/request_permission"])

        # Tier 2 directly when elicitation.form is not advertised (e.g. Zed)
        client_mcp.register_bridge(
            "agyg-perm", cwd=str(self.ws), client_kind="zed-editor",
            client_capabilities={}, rpc_url="http://127.0.0.1:9999", rpc_token="tok",
        )
        with mock.patch.object(
            client_mcp, "call_acp_client",
            return_value={"outcome": {"outcome": "selected", "optionId": "confirm"}},
        ) as m_rpc:
            self.assertTrue(client_mcp.confirm_with_client(
                str(self.ws), sid="agyg-perm", title="Verify", message="Done?",
                confirm_label="Yes, done", cancel_label="No, stop",
            ))
        self.assertEqual(m_rpc.call_args.args[1], "session/request_permission")

        with mock.patch.object(
            client_mcp, "call_acp_client",
            return_value={"outcome": {"outcome": "selected", "optionId": "cancel"}},
        ):
            self.assertFalse(client_mcp.confirm_with_client(
                str(self.ws), sid="agyg-perm", title="Verify", message="Done?",
                confirm_label="Yes, done", cancel_label="No, stop",
            ))

        # SessionCancelledError propagates instead of falling back to None
        with mock.patch.object(client_mcp, "call_acp_client", side_effect=client_mcp.SessionCancelledError("cancelled")):
            with self.assertRaises(client_mcp.SessionCancelledError):
                client_mcp.confirm_with_client(str(self.ws), sid="agyg-perm", title="Verify", message="Done?")

    def test_discover_client_tools_scopes_to_active_bridges(self) -> None:
        cache_file = self.tmp / "tools-cache.json"
        cache_file.write_text(
            json.dumps({"updated_at": 1.0, "tools": [{"server": "stale", "name": "stale_tool"}]}),
            encoding="utf-8",
        )
        with mock.patch.object(client_mcp, "TOOLS_CACHE_FILE", cache_file), \
             mock.patch.object(client_mcp, "active_bridges", return_value={"agyg-1": {"sid": "agyg-1", "mcp_servers": []}}):
            # Active bridge with no MCP servers must not leak stale cached tools
            self.assertEqual(client_mcp.discover_client_tools(), [])

        # Multi-bridge union: newest updated wins on name clash, unnamed servers kept,
        # and a failing server does not abort discovery for healthy servers.
        bridges = {
            "old": {
                "sid": "old", "updated": 10.0,
                "mcp_servers": [
                    {"name": "shared", "url": "http://127.0.0.1:1/old"},
                    {"url": "http://127.0.0.1:2/unnamed"},
                ],
            },
            "new": {
                "sid": "new", "updated": 20.0,
                "mcp_servers": [
                    {"name": "shared", "url": "http://127.0.0.1:1/new"},
                    {"name": "dead", "url": "http://127.0.0.1:3/dead"},
                ],
            },
        }
        seen_urls: list[str] = []

        def fake_list(br: dict, *, refresh: bool = False) -> list[dict]:
            srv = br["mcp_servers"][0]
            url = str(srv.get("url") or "")
            seen_urls.append(url)
            if "dead" in url:
                raise RuntimeError("unreachable")
            return [{"server": srv.get("name") or url, "name": f"tool_{url.rsplit('/', 1)[-1]}"}]

        with mock.patch.object(client_mcp, "TOOLS_CACHE_FILE", cache_file), \
             mock.patch.object(client_mcp, "active_bridges", return_value=bridges), \
             mock.patch.object(client_mcp, "list_tools", side_effect=fake_list):
            tools = client_mcp.discover_client_tools()
        self.assertIn("http://127.0.0.1:1/new", seen_urls)
        self.assertNotIn("http://127.0.0.1:1/old", seen_urls)
        self.assertIn("http://127.0.0.1:2/unnamed", seen_urls)
        self.assertEqual({t["name"] for t in tools}, {"tool_new", "tool_unnamed"})

        # If all active servers return [] or raise RuntimeError, return [] instead of stale cache
        for effect in ([], RuntimeError("all down")):
            with mock.patch.object(client_mcp, "TOOLS_CACHE_FILE", cache_file), \
                 mock.patch.object(client_mcp, "active_bridges", return_value={"agyg-1": {"sid": "agyg-1", "mcp_servers": [{"name": "s1", "url": "http://127.0.0.1:9"}]}}), \
                 mock.patch.object(client_mcp, "list_tools", side_effect=effect if isinstance(effect, Exception) else None, return_value=None if isinstance(effect, Exception) else effect):
                self.assertEqual(client_mcp.discover_client_tools(), [])

    def test_generic_acp_native_flat_and_mcp_search_call_routing(self) -> None:
        from mcp.server.mcpserver.exceptions import ToolError
        from agy_gemini.mcp import server
        from agy_gemini.runtime import acp

        # 1. Generic native-client server detection works for any ACP client
        self.assertTrue(client_mcp.is_native_client_server("t3-code", "t3-code"))
        self.assertTrue(client_mcp.is_native_client_server("t3-code", "t3"))
        self.assertTrue(client_mcp.is_native_client_server("zed", "zed-editor"))
        self.assertTrue(client_mcp.is_native_client_server("cursor-mcp", "cursor"))
        self.assertFalse(client_mcp.is_native_client_server("cloudflare", "t3-code"))
        self.assertFalse(client_mcp.is_native_client_server("github", "zed-editor"))
        self.assertFalse(client_mcp.is_native_client_server("github", "generic"))

        # 2. Register a generic ACP client ("zed-editor") with its native server + 2 external MCPs + 1 failing HTTP MCP
        client_mcp.register_bridge(
            "agyg-zed1",
            cwd=str(self.ws),
            client_kind="zed-editor",
            mcp_servers=[
                {"name": "zed", "type": "stdio", "command": "zed-mcp"},
                {"name": "cloudflare", "type": "stdio", "command": "cf-mcp"},
                {"name": "dodopayments", "type": "stdio", "command": "dodo-mcp"},
                {"name": "vercel", "type": "http", "url": "https://mcp.vercel.com"},
            ],
        )

        fake_catalog = {
            "zed": [
                {"server": "zed", "name": "zed_open_buffer", "description": "Open editor buffer",
                 "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}}},
            ],
            "cloudflare": [
                {"server": "cloudflare", "name": "docs", "description": "Search Cloudflare Workers docs",
                 "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}}},
                {"server": "cloudflare", "name": "search", "description": "Search Cloudflare resources",
                 "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}}},
            ],
            "dodopayments": [
                {"server": "dodopayments", "name": "search", "description": "Search DodoPayments API",
                 "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}}},
                {"server": "dodopayments", "name": "list_products", "description": "List billing products",
                 "inputSchema": {"type": "object", "properties": {}}},
            ],
        }

        def fake_list_tools(br: dict, *, query: str = "", refresh: bool = False) -> list[dict]:
            srv = br["mcp_servers"][0]
            sname = str(srv.get("name") or "")
            if sname == "vercel":
                raise RuntimeError("HTTP 401 Unauthorized")
            return list(fake_catalog.get(sname, []))

        with mock.patch.object(client_mcp, "list_tools", side_effect=fake_list_tools):
            # list_tools exposes AGY-Gemini native tools (incl. mcp_search/mcp_call) + zed native flat,
            # while cloudflare & dodopayments stay deferred (not flattened).
            exposed_names = [t.name for t in asyncio.run(server.mcp.list_tools())]
            self.assertIn("mcp_search", exposed_names)
            self.assertIn("mcp_call", exposed_names)
            self.assertIn("zed_open_buffer", exposed_names)
            self.assertNotIn("docs", exposed_names)
            self.assertNotIn("list_products", exposed_names)
            self.assertNotIn("cloudflare__search", exposed_names)

            # Overview mode (empty query & server) lists deferred servers + tool counts + vercel error
            ov_res = asyncio.run(server.mcp.call_tool("mcp_search", {"session_id": "agyg-zed1"}))
            ov = json.loads(ov_res.content[0].text)
            srv_by_name = {s["name"]: s for s in ov["servers"]}
            self.assertEqual(set(srv_by_name), {"cloudflare", "dodopayments", "vercel"})
            self.assertEqual(srv_by_name["cloudflare"]["tool_count"], 2)
            self.assertEqual(srv_by_name["vercel"]["status"], "error")
            self.assertIn("401", srv_by_name["vercel"]["error"])
            self.assertEqual(ov["direct_servers"], ["zed"])

            # Filtered search returns matching schemas and omits direct servers by default
            s_res = asyncio.run(server.mcp.call_tool("mcp_search", {"query": "workers docs", "session_id": "agyg-zed1"}))
            s_data = json.loads(s_res.content[0].text)
            self.assertEqual(len(s_data["tools"]), 1)
            self.assertEqual(s_data["tools"][0]["server"], "cloudflare")
            self.assertEqual(s_data["tools"][0]["name"], "docs")
            self.assertIn("inputSchema", s_data["tools"][0])

            # mcp_call dispatches cleanly with explicit server and preserves ImageContent
            png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
            calls: list[tuple[str, str, dict]] = []

            def fake_call_tool(br: dict, orig_name: str, args: dict, server: str = "") -> dict:
                calls.append((server, orig_name, dict(args)))
                return {
                    "content": [
                        {"type": "text", "text": json.dumps({"ok": True, "tool": orig_name})},
                        {"type": "image", "data": png_b64, "mimeType": "image/png"},
                    ],
                    "isError": False,
                }

            with mock.patch.object(client_mcp, "call_tool", side_effect=fake_call_tool):
                res = asyncio.run(server.mcp.call_tool("mcp_call", {
                    "server": "cloudflare", "name": "docs", "arguments": {"query": "r2"}, "session_id": "agyg-zed1",
                }))
                self.assertFalse(res.is_error)
                self.assertEqual(len(res.content), 2)
                self.assertEqual(res.content[1].type, "image")
                self.assertEqual(calls[-1], ("cloudflare", "docs", {"query": "r2"}))

                # Unique tool name without server auto-resolves server
                res2 = asyncio.run(server.mcp.call_tool("mcp_call", {
                    "name": "list_products", "arguments": {}, "session_id": "agyg-zed1",
                }))
                self.assertFalse(res2.is_error)
                self.assertEqual(calls[-1], ("dodopayments", "list_products", {}))

                # Ambiguous tool name without server raises a clear disambiguation ToolError
                with self.assertRaisesRegex(ToolError, "multiple MCP servers"):
                    asyncio.run(server.mcp.call_tool("mcp_call", {
                        "name": "search", "arguments": {"q": "x"}, "session_id": "agyg-zed1",
                    }))

                # Unknown tool name raises a clear ToolError
                with self.assertRaisesRegex(ToolError, "not found"):
                    asyncio.run(server.mcp.call_tool("mcp_call", {
                        "name": "nonexistent_tool", "session_id": "agyg-zed1",
                    }))

        # 3. ACPSink unwraps mcp_call just like tool_call
        title, locs = acp.tool_title({
            "tool": "mcp_call",
            "args": {"server": "cloudflare", "name": "docs", "arguments": {"path": "C:/tmp/doc.md"}},
        })
        self.assertEqual(title, "[cloudflare] docs")
        self.assertEqual(locs, [{"path": "C:/tmp/doc.md"}])

    def test_sse_trailing_notification_does_not_drop_jsonrpc_result(self) -> None:
        sse_body = (
            'event: message\n'
            'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"progress":1}}\n\n'
            'event: message\n'
            'data: {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"echo"}]}}\n\n'
            'event: message\n'
            'data: {"jsonrpc":"2.0","method":"notifications/message","params":{"level":"info","data":"done"}}\n\n'
        )
        parsed = client_mcp._parse_mcp_http_body(sse_body, "text/event-stream", request_id=2)
        self.assertEqual(parsed.get("id"), 2)
        self.assertEqual(parsed.get("result"), {"tools": [{"name": "echo"}]})


if __name__ == "__main__":
    unittest.main()
