"""Tests for client-aware T3 MCP proxy, ACP lifecycle/modes/plans, and bidirectional RPC bridge."""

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
from agy_gemini.runtime import acp, bridge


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

    def test_stdio_mcp_proxy(self) -> None:
        fake_stdio = (
            "import sys, json\n"
            "for line in sys.stdin:\n"
            "  m = json.loads(line)\n"
            "  if m.get('method') == 'initialize':\n"
            "    print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':{'protocolVersion':'2025-03-26'}}), flush=True)\n"
            "  elif m.get('method') == 'tools/list':\n"
            "    print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':{'tools':[{'name':'ping_stdio','description':'Ping'}]}}), flush=True)\n"
            "  elif m.get('method') == 'tools/call':\n"
            "    print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':{'content':[{'type':'text','text':'pong!'}]}}), flush=True)\n"
        )
        br = {
            "mcp_servers": [
                {"name": "stdio-demo", "command": sys.executable, "args": ["-c", fake_stdio]}
            ]
        }
        tools = client_mcp.list_tools(br)
        self.assertEqual([t["name"] for t in tools], ["ping_stdio"])
        res = client_mcp.call_tool(br, "ping_stdio", {})
        self.assertEqual(res["content"][0]["text"], "pong!")

    def test_acp_lifecycle_modes_commands_plan_and_client_gating(self) -> None:
        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)

        async def flow() -> None:
            # 1. Generic non-T3 client initialize
            await acp.handle({
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "zed-editor"}, "clientCapabilities": {}},
            })
            await acp.handle({"id": 2, "method": "session/new", "params": {"cwd": str(self.ws)}})
            sid_generic = [m for m in sent if m.get("id") == 2][0]["result"]["sessionId"]
            self.assertEqual(acp.sessions[sid_generic].client_kind, "zed-editor")

            # 2. Second ACP client initialize + session/new with client MCP server
            await acp.handle({
                "id": 3,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "t3-code"},
                    "clientCapabilities": {"terminal": True, "fs": {"readTextFile": True}, "elicitation": {"form": {}}},
                },
            })
            await acp.handle({
                "id": 4,
                "method": "session/new",
                "params": {
                    "cwd": str(self.ws),
                    "mcpServers": [{"type": "http", "name": "t3-code", "url": "http://127.0.0.1:9/mcp"}],
                },
            })
            sid_t3 = [m for m in sent if m.get("id") == 4][0]["result"]["sessionId"]
            self.assertEqual(acp.sessions[sid_t3].client_kind, "t3-code")
            self.assertEqual(len(acp.sessions[sid_t3].mcp_servers), 1)

            # 3. set_title, list, plan update notification, close, delete
            await acp.handle({"id": 5, "method": "session/set_title", "params": {"sessionId": sid_t3, "title": "My Plan"}})
            await acp.handle({"id": 7, "method": "session/list", "params": {"cwd": str(self.ws)}})
            await acp.ACPSink(sid_t3).tool_start({
                "id": 99,
                "tool": "update_plan",
                "args": {"entries": [{"content": "Step 1", "status": "in_progress", "priority": "high"}]},
            })
            await acp.handle({"id": 8, "method": "session/close", "params": {"sessionId": sid_t3}})
            await acp.handle({"id": 9, "method": "session/delete", "params": {"sessionId": sid_t3}})

        clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("T3CODE_", "T3_ACP_MCP_"))}
        with mock.patch.dict(os.environ, clean_env, clear=True), mock.patch.object(acp, "send", side_effect=fake_send):
            asyncio.run(flow())

        by_id = {m["id"]: m for m in sent if "id" in m}
        caps = by_id[1]["result"]["agentCapabilities"]
        self.assertTrue(caps["mcpCapabilities"]["http"])
        self.assertTrue(caps["promptCapabilities"]["audio"])
        self.assertIn("list", caps["sessionCapabilities"])
        self.assertIn("close", caps["sessionCapabilities"])
        self.assertIn("delete", caps["sessionCapabilities"])
        self.assertIn("title", caps["sessionCapabilities"])

        # session/new omits custom modes and emits available_commands_update
        self.assertNotIn("modes", by_id[4]["result"])
        updates = [m["params"]["update"] for m in sent if m.get("method") == "session/update"]
        self.assertTrue(any(u.get("sessionUpdate") == "available_commands_update" for u in updates))
        self.assertTrue(any(u.get("sessionUpdate") == "session_info_update" and u.get("title") == "My Plan" for u in updates))
        self.assertTrue(any(u.get("sessionUpdate") == "plan" and u["entries"][0]["content"] == "Step 1" for u in updates))
        self.assertTrue(any(u.get("sessionUpdate") == "agent_thought_chunk" and "[plan] Step 1" in u["content"]["text"] for u in updates))

        listed = by_id[7]["result"]["sessions"]
        self.assertTrue(any(item.get("title") == "My Plan" for item in listed))

    def test_audio_and_video_attachments(self) -> None:
        wav_b64 = base64.b64encode(b"RIFF\x00\x00\x00\x00WAVE").decode("ascii")
        vid = self.tmp / "clip.mp4"
        vid.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        txt = acp.prompt_text([
            {"type": "text", "text": "Inspect media"},
            {"type": "audio", "data": wav_b64, "mimeType": "audio/wav"},
            {"type": "resource_link", "uri": vid.as_uri()},
        ])
        found = bridge._extract_attached_images(txt)
        self.assertEqual(len(found), 2)
        self.assertTrue(any(p.endswith(".wav") for p in found))
        self.assertTrue(any(p.endswith(".mp4") for p in found))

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


if __name__ == "__main__":
    unittest.main()
