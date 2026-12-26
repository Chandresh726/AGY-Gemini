"""Tests for agy_gemini.runtime.acp (ACP protocol, ACPSink, history replay, slash commands, and media attachments)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
from agy_gemini.browser import usage
from agy_gemini.core import config
from agy_gemini.runtime import acp, bridge, commands, runner

FAKE_BRIDGE = [sys.executable, str(Path(__file__).with_name("fake_bridge.py"))]

SAMPLE_USAGE_TEXT = (
    "Usage limits\nPRO\nCurrent usage\n32% used\nResets at 9:38 pm\n"
    "Weekly limit\nResets on 26 Dec at 2:38 pm\n15% used\n"
)


class TestACP(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.cache_dir = self.tmp / "cache"
        self.sess_dir = self.cache_dir / "sessions"
        self.sess_dir.mkdir(parents=True, exist_ok=True)
        self.activity = self.tmp / "activity.jsonl"
        self.activity.write_text("", encoding="utf-8")
        acp.sessions.clear()
        acp._client_info.clear()
        acp._client_capabilities.clear()
        acp._initialized = True
        self._patches = [
            mock.patch.object(config, "CACHE_DIR", self.cache_dir),
            mock.patch.object(config, "SESS_DIR", self.sess_dir),
            mock.patch.object(config, "ACCOUNT_CACHE", self.cache_dir / "accounts.json"),
            mock.patch.object(config, "DELETE_QUEUE_FILE", self.cache_dir / "delete-queue.json"),
            mock.patch.object(config, "DELETE_FAILED_FILE", self.cache_dir / "delete-failed.json"),
            mock.patch("agy_gemini.browser.chrome.prewarm_tab", return_value=False),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        acp.sessions.clear()
        for p in reversed(self._patches):
            p.stop()
        self._td.cleanup()

    def test_acp_protocol_prompt_and_failure_handling(self) -> None:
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
        self.assertTrue(any(u["sessionUpdate"] == "agent_thought_chunk" and u["content"]["text"] == "Line one\nLine two\n\n" for u in updates))
        self.assertFalse(any(u["sessionUpdate"] == "agent_thought_chunk" and "opening a new chat" in u["content"]["text"] for u in updates))
        self.assertTrue(any(u["sessionUpdate"] == "agent_thought_chunk" and "rolling over" in u["content"]["text"] for u in updates))
        self.assertTrue(any(u["sessionUpdate"] == "agent_message_chunk" and "Checking auth flow next..." in u["content"]["text"] for u in updates))
        self.assertTrue(any(u["sessionUpdate"] == "agent_message_chunk" and "Ping ACP" in u["content"]["text"] for u in updates))

        # Bridge failure returns JSON-RPC error -32603 (not auth_required -32000) without duplicating error into agent_message_chunk.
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
        self.assertEqual(fail_reply["error"]["code"], -32603)
        self.assertEqual(fail_reply["error"]["data"], {"exitCode": 1})
        self.assertIn("Bridge failed (exit 1", fail_reply["error"]["message"])
        fail_chunks = [
            m["params"]["update"]["content"]["text"]
            for m in fail_sent
            if m.get("method") == "session/update" and m["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
        ]
        self.assertFalse(any("Bridge failed" in c for c in fail_chunks))

        # Quota error emits ACP -32003 with resetsAt parsed directly from Gemini's wall-clock message.
        qsink = acp.ACPSink("quota-test")
        msg = "Neon has reached its Gemini usage limit. Limit resets 20 Dec 2030, 4:38 pm"
        asyncio.run(qsink.failed(runner.USAGE_LIMIT_EXIT, "Gemini usage limit reached.", [f"[agy-gemini 16:30:00] error: {msg}"], ""))
        self.assertEqual(qsink.error_message, msg)
        self.assertEqual(qsink.error_code, -32003)
        self.assertIsNotNone(qsink.error_data)
        assert qsink.error_data is not None
        self.assertRegex(str(qsink.error_data["resetsAt"]), r"^2030-12-20T\d{2}:\d{2}:00Z$")

        # Verification exit keeps -32000 (auth_required), preserves specific error line, and tags reason.
        vsink = acp.ACPSink("verify-test")
        vmsg = "Google browser verification was cancelled. Complete verification in Chrome and retry."
        asyncio.run(vsink.failed(runner.GOOGLE_VERIFICATION_EXIT, runner.GOOGLE_VERIFICATION_HINT, [f"[agy-gemini 16:30:00] error: {vmsg}"], ""))
        self.assertEqual(vsink.error_message, vmsg)
        self.assertEqual(vsink.error_code, -32000)
        self.assertEqual(vsink.error_data, {"reason": "verification_required"})
        asyncio.run(vsink.failed(runner.GOOGLE_VERIFICATION_EXIT, runner.GOOGLE_VERIFICATION_HINT, [], ""))
        self.assertEqual(vsink.error_message, runner.GOOGLE_VERIFICATION_HINT)
        self.assertEqual(vsink.error_code, -32000)

    def test_acp_session_lifecycle_title_list_plan_close_delete(self) -> None:
        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)

        async def flow() -> None:
            await acp.handle({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "zed-editor"}, "clientCapabilities": {}}})
            await acp.handle({"id": 2, "method": "session/new", "params": {"cwd": str(self.ws)}})
            sid_generic = [m for m in sent if m.get("id") == 2][0]["result"]["sessionId"]
            self.assertEqual(acp.sessions[sid_generic].client_kind, "zed-editor")

            await acp.handle({
                "id": 3, "method": "initialize",
                "params": {"clientInfo": {"name": "t3-code"}, "clientCapabilities": {"terminal": True, "fs": {"readTextFile": True}, "elicitation": {"form": {}}}},
            })
            await acp.handle({
                "id": 4, "method": "session/new",
                "params": {"cwd": str(self.ws), "mcpServers": [{"type": "http", "name": "t3-code", "url": "http://127.0.0.1:9/mcp"}]},
            })
            sid_t3 = [m for m in sent if m.get("id") == 4][0]["result"]["sessionId"]
            self.assertEqual(acp.sessions[sid_t3].client_kind, "t3-code")
            self.assertEqual(len(acp.sessions[sid_t3].mcp_servers), 1)

            await acp.handle({"id": 5, "method": "session/set_title", "params": {"sessionId": sid_t3, "title": "My Plan"}})
            await acp.handle({"id": 7, "method": "session/list", "params": {"cwd": str(self.ws)}})
            await acp.ACPSink(sid_t3).tool_start({
                "id": 99, "tool": "update_plan",
                "args": {"entries": [{"content": "Step 1", "status": "in_progress", "priority": "high"}]},
            })
            await acp.handle({"id": 8, "method": "session/close", "params": {"sessionId": sid_t3}})
            await acp.handle({"id": 9, "method": "session/delete", "params": {"sessionId": sid_t3}})

        clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("T3CODE_", "T3_ACP_MCP_"))}
        with mock.patch.dict(os.environ, clean_env, clear=True), \
             mock.patch.object(acp, "send", side_effect=fake_send), \
             mock.patch.object(acp, "_sync_bridge"):
            asyncio.run(flow())

        by_id = {m["id"]: m for m in sent if "id" in m}
        caps = by_id[1]["result"]["agentCapabilities"]
        self.assertTrue(caps["mcpCapabilities"]["http"])
        self.assertTrue(caps["promptCapabilities"]["audio"])
        for cap_key in ("list", "close", "delete", "title"):
            self.assertIn(cap_key, caps["sessionCapabilities"])

        self.assertIn("configOptions", by_id[4]["result"])
        self.assertEqual(by_id[4]["result"]["models"]["currentModelId"], "chat/auto")
        updates = [m["params"]["update"] for m in sent if m.get("method") == "session/update"]
        self.assertTrue(any(u.get("sessionUpdate") == "available_commands_update" for u in updates))
        self.assertTrue(any(u.get("sessionUpdate") == "session_info_update" and u.get("title") == "My Plan" and u.get("updatedAt") for u in updates))
        self.assertTrue(any(u.get("sessionUpdate") == "plan" and u["entries"][0]["content"] == "Step 1" for u in updates))
        self.assertFalse(any(u.get("sessionUpdate") == "agent_thought_chunk" and "[plan]" in u["content"]["text"] for u in updates))
        self.assertTrue(any(item.get("title") == "My Plan" for item in by_id[7]["result"]["sessions"]))

    def test_acp_phase2_not_found_title_validation_and_delete_kind(self) -> None:
        self.assertEqual(acp.KIND["delete_file"], "delete")
        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)

        async def flow() -> None:
            # Unknown session returns -32002 across lifecycle/config/prompt methods (and never creates a blank session).
            await acp.handle({"id": 1, "method": "session/load", "params": {"sessionId": "agyg-missing1", "cwd": str(self.ws)}})
            await acp.handle({"id": 2, "method": "session/resume", "params": {"sessionId": "agyg-missing1", "cwd": str(self.ws)}})
            await acp.handle({"id": 3, "method": "session/set_title", "params": {"sessionId": "agyg-missing1", "title": "Title"}})
            await acp.handle({"id": 4, "method": "session/set_config_option", "params": {"sessionId": "agyg-missing1", "configId": "model", "value": "chat/auto"}})
            await acp.handle({"id": 5, "method": "session/set_mode", "params": {"sessionId": "agyg-missing1", "modeId": "chat"}})
            await acp.handle({"id": 6, "method": "session/set_model", "params": {"sessionId": "agyg-missing1", "modelId": "chat/auto"}})
            await acp.handle({"id": 7, "method": "session/prompt", "params": {"sessionId": "agyg-missing1", "prompt": [{"type": "text", "text": "hi"}]}})
            self.assertNotIn("agyg-missing1", acp.sessions)
            self.assertFalse(runner.Session.exists("agyg-missing1"))

            # session/set_title rejects missing, null, non-string, and blank titles with -32602.
            await acp.handle({"id": 10, "method": "session/new", "params": {"cwd": str(self.ws)}})
            sid = next(m["result"]["sessionId"] for m in sent if m.get("id") == 10)
            await acp.handle({"id": 11, "method": "session/set_title", "params": {"sessionId": sid}})
            await acp.handle({"id": 12, "method": "session/set_title", "params": {"sessionId": sid, "title": None}})
            await acp.handle({"id": 13, "method": "session/set_title", "params": {"sessionId": sid, "title": "   "}})
            await acp.handle({"id": 14, "method": "session/set_title", "params": {"sessionId": sid, "title": 123}})

        with mock.patch.object(acp, "send", side_effect=fake_send), mock.patch.object(acp, "_sync_bridge"):
            asyncio.run(flow())
        by_id = {m["id"]: m for m in sent if "id" in m}
        for req_id in (1, 2, 3, 4, 5, 6, 7):
            self.assertEqual(by_id[req_id]["error"]["code"], -32002, f"req_id={req_id}")
            self.assertIsInstance(by_id[req_id]["error"].get("data", {}).get("sessionId"), str)
        for req_id in (11, 12, 13, 14):
            self.assertEqual(by_id[req_id]["error"]["code"], -32602, f"req_id={req_id}")

    def test_acp_phase3_pagination_validation_media_and_tool_polish(self) -> None:
        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)

        async def flow() -> None:
            # 1. protocolVersion negotiation: echoes 1, caps higher versions to 1.
            await acp.handle({"id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
            await acp.handle({"id": 2, "method": "initialize", "params": {"protocolVersion": 99}})

            # 2. Relative cwd rejected on session/new and session/list with -32602.
            await acp.handle({"id": 3, "method": "session/new", "params": {"cwd": "relative/path"}})
            await acp.handle({"id": 4, "method": "session/list", "params": {"cwd": "relative/path"}})

            # 3. session/list deterministic cursor pagination + UTC Z updatedAt.
            for idx in range(5):
                s = runner.Session(id=f"agyg-pg-{idx}", cwd=str(self.ws), title=f"S{idx}")
                s.save()
                p = config.SESS_DIR / f"agyg-pg-{idx}.json"
                ts = 1_700_000_000 + idx * 10
                os.utime(p, (ts, ts))
            with mock.patch.object(acp, "_SESSION_LIST_PAGE_SIZE", 2):
                await acp.handle({"id": 5, "method": "session/list", "params": {"cwd": str(self.ws)}})
                p1 = next(m["result"] for m in sent if m.get("id") == 5)
                await acp.handle({"id": 6, "method": "session/list", "params": {"cwd": str(self.ws), "cursor": p1["nextCursor"]}})
                p2 = next(m["result"] for m in sent if m.get("id") == 6)
                await acp.handle({"id": 7, "method": "session/list", "params": {"cwd": str(self.ws), "cursor": p2["nextCursor"]}})
                p3 = next(m["result"] for m in sent if m.get("id") == 7)
            self.assertEqual([x["sessionId"] for x in p1["sessions"]], ["agyg-pg-4", "agyg-pg-3"])
            self.assertEqual([x["sessionId"] for x in p2["sessions"]], ["agyg-pg-2", "agyg-pg-1"])
            self.assertEqual([x["sessionId"] for x in p3["sessions"]], ["agyg-pg-0"])
            self.assertNotIn("nextCursor", p3)
            self.assertTrue(p1["sessions"][0]["updatedAt"].endswith("Z"))
            await acp.handle({"id": 8, "method": "session/list", "params": {"cursor": "not-a-cursor!!!"}})

            # 4. Non-list prompt rejected with -32602; stale in-memory session with deleted file does not wipe title.
            await acp.handle({"id": 9, "method": "session/new", "params": {"cwd": str(self.ws)}})
            sid = next(m["result"]["sessionId"] for m in sent if m.get("id") == 9)
            await acp.handle({"id": 10, "method": "session/prompt", "params": {"sessionId": sid, "prompt": "oops"}})
            acp.sessions[sid].title = "Keep me"
            (config.SESS_DIR / f"{sid}.json").unlink(missing_ok=True)
            await acp.handle({"id": 11, "method": "session/load", "params": {"sessionId": sid, "cwd": str(self.ws)}})
            self.assertEqual(acp.sessions[sid].title, "Keep me")

            # 5. Empty update_plan clears plan without leaking tool_call; failed edit_file keeps content.
            sink = acp.ACPSink(sid)
            await sink.tool_start({"id": 50, "tool": "update_plan", "args": {"entries": []}})
            await sink.tool_end({"id": 50, "tool": "update_plan", "ok": True, "preview": "ok"})
            await sink.tool_end({"id": 51, "tool": "edit_file", "ok": False, "preview": "old_string not found"})
            await sink.tool_end({"id": 52, "tool": "edit_file", "ok": True, "preview": "edited"})

        with mock.patch.object(acp, "send", side_effect=fake_send), mock.patch.object(acp, "_sync_bridge"):
            asyncio.run(flow())
        by_id = {m["id"]: m for m in sent if "id" in m}
        self.assertEqual(by_id[1]["result"]["protocolVersion"], 1)
        self.assertEqual(by_id[2]["result"]["protocolVersion"], 1)
        self.assertEqual(by_id[3]["error"]["code"], -32602)
        self.assertEqual(by_id[4]["error"]["code"], -32602)
        self.assertEqual(by_id[8]["error"]["code"], -32602)
        self.assertEqual(by_id[10]["error"]["code"], -32602)
        self.assertEqual(by_id[11]["error"]["code"], -32002)

        updates = [m["params"]["update"] for m in sent if m.get("method") == "session/update"]
        self.assertTrue(any(u.get("sessionUpdate") == "plan" and u.get("entries") == [] for u in updates))
        self.assertFalse(any(u.get("sessionUpdate") == "tool_call" and u.get("toolCallId") == "agyg-50" for u in updates))
        edit_fail = next(u for u in updates if u.get("toolCallId") == "agyg-51")
        edit_ok = next(u for u in updates if u.get("toolCallId") == "agyg-52")
        self.assertIn("content", edit_fail)
        self.assertNotIn("content", edit_ok)

        # 6. prompt_text handles image URI and resource.blob.
        with mock.patch.object(config, "TMP_DIR", self.tmp / "tmp"):
            blob = base64.b64encode(b"hello-blob").decode("ascii")
            txt = acp.prompt_text([
                {"type": "image", "uri": "file:///C:/pics/cat.png"},
                {"type": "audio", "uri": "https://example.com/a.wav"},
                {"type": "resource", "resource": {"uri": "file:///C:/doc.bin", "mimeType": "application/octet-stream", "blob": blob}},
            ])
        self.assertIn('Attached image "cat.png"', txt)
        self.assertIn("(see https://example.com/a.wav)", txt)
        self.assertIn('Attached blob "blob-', txt)

        # 7. client_proxy rejects type="sse" explicitly.
        from agy_gemini.mcp import client_proxy
        with self.assertRaises(RuntimeError) as ctx:
            client_proxy._mcp_request({"type": "sse", "url": "http://127.0.0.1:9/sse"}, "tools/list", {})
        self.assertIn("SSE", str(ctx.exception))

    def test_acp_phase3_fixes_and_phase4_enhancements(self) -> None:
        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)

        # Strict cursor decoding rejects bool, float, str, missing offset, non-object, and invalid base64.
        for bad in (
            base64.urlsafe_b64encode(b'{"offset":true}').decode().rstrip("="),
            base64.urlsafe_b64encode(b'{"offset":1.9}').decode().rstrip("="),
            base64.urlsafe_b64encode(b'{"offset":"2"}').decode().rstrip("="),
            base64.urlsafe_b64encode(b'{}').decode().rstrip("="),
            base64.urlsafe_b64encode(b'[1]').decode().rstrip("="),
            "!!not-b64!!",
        ):
            with self.assertRaises(ValueError, msg=f"bad cursor={bad!r}"):
                acp._decode_list_cursor(bad)

        # _is_abs_path rejects leading/trailing whitespace.
        self.assertFalse(acp._is_abs_path(f"  {self.ws}  "))

        # prompt_text handles non-dict resource and empty resource URI without "(attached: )".
        self.assertEqual(acp.prompt_text([{"type": "resource", "resource": "oops"}, {"type": "resource", "resource": {"uri": ""}}]), "")

        async def flow() -> None:
            # 0. Pre-initialization requests fail with -32600; notifications are ignored.
            acp._initialized = False
            await acp.handle({"id": 90, "method": "session/list", "params": {}})
            await acp.handle({"method": "session/cancel", "params": {"sessionId": "agyg-none"}})
            self.assertEqual(next(m for m in sent if m.get("id") == 90)["error"]["code"], -32600)

            # 1. initialize caps non-int / bool protocolVersion to 1 and advertises sessionCapabilities.systemPrompt.
            await acp.handle({"id": 1, "method": "initialize", "params": {
                "protocolVersion": True,
                "clientCapabilities": {"session": {"notices": {}}},
            }})
            init_res = next(m["result"] for m in sent if m.get("id") == 1)
            self.assertEqual(init_res["protocolVersion"], 1)
            self.assertIn("systemPrompt", init_res["agentCapabilities"]["sessionCapabilities"])

            # 2. session/new accepts ACP SystemPrompt ({mode: "append", content: [{type: "text", text}]}) and emits per-model reasoning _meta.
            await acp.handle({"id": 2, "method": "session/new", "params": {
                "cwd": str(self.ws),
                "systemPrompt": {"mode": "append", "content": [{"type": "text", "text": "Be concise."}]},
            }})
            new_res = next(m["result"] for m in sent if m.get("id") == 2)
            sid = new_res["sessionId"]
            self.assertEqual(acp.sessions[sid].system_prompt, "Be concise.")
            self.assertEqual(runner.Session.load(sid, str(self.ws)).system_prompt, "Be concise.")
            self.assertTrue(all("_meta" in m and "supportsReasoningEffort" in m["_meta"] for m in new_res["models"]["availableModels"]))

            # 3. Malformed systemPrompt rejected with -32602; relative cwd rejected on load/resume.
            await acp.handle({"id": 3, "method": "session/new", "params": {"cwd": str(self.ws), "systemPrompt": "bad"}})
            await acp.handle({"id": 4, "method": "session/load", "params": {"sessionId": sid, "cwd": "rel/path"}})
            await acp.handle({"id": 5, "method": "session/resume", "params": {"sessionId": sid, "cwd": "rel/path"}})
            pre_by_id = {m["id"]: m for m in sent if "id" in m}
            self.assertEqual(pre_by_id[3]["error"]["code"], -32602)
            self.assertEqual(pre_by_id[4]["error"]["code"], -32602)
            self.assertEqual(pre_by_id[5]["error"]["code"], -32602)

            # 4. Cursor past end returns empty sessions without nextCursor.
            far_cursor = acp._encode_list_cursor(999)
            await acp.handle({"id": 6, "method": "session/list", "params": {"cwd": str(self.ws), "cursor": far_cursor}})
            far_res = next(m["result"] for m in sent if m.get("id") == 6)
            self.assertEqual(far_res, {"sessions": []})

            # 5. answer() does not emit per-turn Gemini chat notices, footers, or thought chunks;
            #    verification warnings still emit a notice when client advertises session.notices.
            sent.clear()
            sink = acp.ACPSink(sid)
            await sink.answer("All done.", "https://gemini.google.com/app/abc123")
            await sink.failed(runner.GOOGLE_VERIFICATION_EXIT, runner.GOOGLE_VERIFICATION_HINT, ["[agy-gemini 10:00:00] error: Please verify in Chrome"], "")
            updates = [m["params"]["update"] for m in sent if m.get("method") == "session/update"]
            notices = [u for u in updates if u.get("sessionUpdate") == "notice"]
            self.assertEqual(len(notices), 1)
            self.assertEqual(notices[0]["severity"], "warning")
            self.assertEqual(notices[0]["title"], "Google verification required")
            msg_chunks = [u["content"]["text"] for u in updates if u.get("sessionUpdate") == "agent_message_chunk"]
            self.assertEqual(msg_chunks, ["All done."])
            self.assertFalse(any("abc123" in str(u) for u in updates))

        with mock.patch.object(acp, "send", side_effect=fake_send), mock.patch.object(acp, "_sync_bridge"):
            asyncio.run(flow())
        self.assertEqual(
            acp._parse_system_prompt_param({"mode": "append", "content": [{"type": "text", "text": "hi"}, {"type": "text", "text": "there"}]}),
            "hi\n\nthere",
        )
        self.assertIsNone(acp._parse_system_prompt_param(None))
        for bad in (
            {},
            {"append": "legacy-wrong-shape"},
            {"mode": "override", "content": [{"type": "text", "text": "nope"}]},
            {"mode": "append", "content": []},
            {"mode": "append", "content": [{"type": "image", "data": "abc"}]},
        ):
            with self.assertRaises(ValueError):
                acp._parse_system_prompt_param(bad)

    def test_acp_tool_ui_locations_diffs_progress_and_terminal(self) -> None:
        title, locs = acp.tool_title({"tool": "read_file", "args": {"path": "C:/repo/app.py", "offset": 42, "limit": 50}})
        self.assertIn("read_file", title)
        self.assertEqual(locs, [{"path": "C:/repo/app.py", "line": 42}])

        # Boolean offset is ignored rather than coerced to line 1.
        _, bool_locs = acp.tool_title({"tool": "read_file", "args": {"path": "C:/repo/app.py", "offset": True}})
        self.assertEqual(bool_locs, [{"path": "C:/repo/app.py"}])

        # edit_file and write_file diffs (overwrite vs create).
        self.assertEqual(
            acp.tool_content({"tool": "edit_file", "args": {"path": "/ws/a.py", "old_string": "a", "new_string": "b"}}),
            [{"type": "diff", "path": "/ws/a.py", "oldText": "a", "newText": "b"}],
        )
        self.assertEqual(
            acp.tool_content({"tool": "write_file", "args": {"path": "C:/repo/app.py", "content": "new\n"}, "old_text": "old\n"}),
            [{"type": "diff", "path": "C:/repo/app.py", "oldText": "old\n", "newText": "new\n"}],
        )
        self.assertEqual(
            acp.tool_content({"tool": "write_file", "args": {"path": "C:/repo/new.py", "content": "fresh\n"}}),
            [{"type": "diff", "path": "C:/repo/new.py", "oldText": None, "newText": "fresh\n"}],
        )

        # ACPSink.tool_progress emits text/terminal updates and tool_end preserves terminal content.
        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)

        async def _run() -> None:
            sink = acp.ACPSink("agyg-prog1")
            await sink.tool_progress({"id": "c1", "tool": "run_command", "preview": "compiling..."})
            await sink.tool_progress({"id": "c1", "tool": "run_command", "terminal_id": "term-9"})
            await sink.tool_end({"id": "c1", "tool": "run_command", "ok": True, "preview": "[exit code 0]\nhi"})
            await sink.tool_end({"id": "c2", "tool": "run_command", "ok": True, "preview": "[exit code 0]\nok"})

        with mock.patch.object(acp, "send", side_effect=fake_send):
            asyncio.run(_run())
        updates = [m["params"]["update"] for m in sent]
        self.assertEqual(updates[0]["content"], [{"type": "content", "content": {"type": "text", "text": "compiling..."}}])
        self.assertEqual(updates[1]["content"], [{"type": "terminal", "terminalId": "term-9"}])
        self.assertNotIn("content", updates[2])
        self.assertIn("content", updates[3])

    def test_acp_session_load_history_replay_security_and_active_guard(self) -> None:
        state_dir = self.ws / config.STATE_FOLDER
        (state_dir / "questions").mkdir(parents=True, exist_ok=True)
        (state_dir / "answers").mkdir(parents=True, exist_ok=True)
        (self.ws / "secret.md").write_text("TOP SECRET", encoding="utf-8")
        (state_dir / "questions" / "q1.md").write_text("What is 2+2?\n", encoding="utf-8")
        (state_dir / "answers" / "q1.md").write_text("4\n", encoding="utf-8")
        s = runner.Session(id="agyg-hist1", cwd=str(self.ws), started=True, qids=["../../secret", "q1"])
        s.save()

        sent_load: list[dict] = []
        sent_resume: list[dict] = []

        async def cap_load(msg: dict) -> None:
            sent_load.append(msg)

        async def cap_resume(msg: dict) -> None:
            sent_resume.append(msg)

        with mock.patch.object(acp, "send", side_effect=cap_load), mock.patch.object(acp, "_sync_bridge"):
            asyncio.run(acp.handle({"id": 10, "method": "session/load", "params": {"sessionId": "agyg-hist1", "cwd": str(self.ws)}}))

        texts = [
            (m["params"]["update"].get("sessionUpdate"), (m["params"]["update"].get("content") or {}).get("text"))
            for m in sent_load
            if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") in ("user_message_chunk", "agent_message_chunk")
        ]
        self.assertEqual(texts, [("user_message_chunk", "What is 2+2?"), ("agent_message_chunk", "4")])
        reply_idx = next(i for i, m in enumerate(sent_load) if m.get("id") == 10)
        user_idx = next(i for i, m in enumerate(sent_load) if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") == "user_message_chunk")
        self.assertLess(user_idx, reply_idx)

        # session/resume does not replay history.
        with mock.patch.object(acp, "send", side_effect=cap_resume), mock.patch.object(acp, "_sync_bridge"):
            asyncio.run(acp.handle({"id": 11, "method": "session/resume", "params": {"sessionId": "agyg-hist1", "cwd": str(self.ws)}}))
        self.assertNotIn("user_message_chunk", [m["params"]["update"].get("sessionUpdate") for m in sent_resume if m.get("method") == "session/update"])

        # session/load with a different cwd still reads history from the saved workspace, not the new project.
        other_ws = self.tmp / "other_project"
        (other_ws / config.STATE_FOLDER / "questions").mkdir(parents=True, exist_ok=True)
        (other_ws / config.STATE_FOLDER / "answers").mkdir(parents=True, exist_ok=True)
        (other_ws / config.STATE_FOLDER / "questions" / "q1.md").write_text("OTHER PROJECT SECRET\n", encoding="utf-8")
        (other_ws / config.STATE_FOLDER / "answers" / "q1.md").write_text("LEAKED\n", encoding="utf-8")
        sent_other: list[dict] = []

        async def cap_other(msg: dict) -> None:
            sent_other.append(msg)

        acp.sessions.pop("agyg-hist1", None)
        with mock.patch.object(acp, "send", side_effect=cap_other), mock.patch.object(acp, "_sync_bridge"):
            asyncio.run(acp.handle({"id": 13, "method": "session/load", "params": {"sessionId": "agyg-hist1", "cwd": str(other_ws)}}))
        other_texts = [
            (m["params"]["update"].get("content") or {}).get("text")
            for m in sent_other
            if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") in ("user_message_chunk", "agent_message_chunk")
        ]
        self.assertEqual(other_texts, ["What is 2+2?", "4"])

        # session/load skips replay when s.proc is active.
        acp.sessions["agyg-hist1"].proc = mock.Mock()
        sent_active: list[dict] = []

        async def cap_active(msg: dict) -> None:
            sent_active.append(msg)

        with mock.patch.object(acp, "send", side_effect=cap_active), mock.patch.object(acp, "_sync_bridge"):
            asyncio.run(acp.handle({"id": 12, "method": "session/load", "params": {"sessionId": "agyg-hist1", "cwd": str(self.ws)}}))
        self.assertNotIn("user_message_chunk", [m["params"]["update"].get("sessionUpdate") for m in sent_active if m.get("method") == "session/update"])

    def test_acp_session_cancel_aborts_pending_client_rpc(self) -> None:
        from agy_gemini.mcp import client_proxy

        async def _run() -> None:
            with mock.patch.object(acp, "send", new=mock.AsyncMock()), \
                 mock.patch.object(config, "mark_session_cancelled"):
                for method in ("session/cancel", "session/close", "session/delete"):
                    sid = f"agyg-canc-{method.split('/')[-1]}"
                    task = asyncio.create_task(
                        acp.call_client("terminal/wait_for_exit", {"sessionId": sid}, timeout=30.0)
                    )
                    await asyncio.sleep(0.05)
                    await acp.handle({"id": 1, "method": method, "params": {"sessionId": sid}})
                    with self.assertRaises(client_proxy.SessionCancelledError):
                        await task

        asyncio.run(_run())

    def test_acp_session_close_and_delete_close_chrome_tabs(self) -> None:
        chat_url = "https://gemini.google.com/app/abcdef1234567890"
        s = runner.Session(id="agyg-close1", cwd=str(self.ws), chat=chat_url)
        s.save()
        acp.sessions[s.id] = s
        with mock.patch.object(acp, "send", new=mock.AsyncMock()), \
             mock.patch.object(config, "mark_session_cancelled"), \
             mock.patch.object(config, "active_tab_targets", return_value={"T-ACTIVE"}), \
             mock.patch.object(acp.chrome, "close_chat_tabs", return_value=1) as m_close:
            asyncio.run(acp.handle({"id": 1, "method": "session/close", "params": {"sessionId": s.id}}))
            m_close.assert_called_once_with(chat_url, skip_targets={"T-ACTIVE"})
            m_close.reset_mock()
            # session/delete also finds saved chat URL even after session was popped from memory.
            asyncio.run(acp.handle({"id": 2, "method": "session/delete", "params": {"sessionId": s.id}}))
            m_close.assert_called_once_with(chat_url, skip_targets={"T-ACTIVE"})

    def test_acp_slash_commands_registry_status_and_usage_interception(self) -> None:
        advertised = commands.available_commands_payload()
        names = [c["name"] for c in advertised]
        for expected in ("new", "compact", "usage", "status"):
            self.assertIn(expected, names)

        self.assertIsNone(commands.match_local_command("/new hello"))
        self.assertIsNone(commands.match_local_command("/compact focus on tests"))
        self.assertIsNone(commands.match_local_command("hello /usage"))
        self.assertIsNone(commands.match_local_command("/unknown"))
        m = commands.match_local_command("  /USAGE refresh  ")
        self.assertIsNotNone(m)
        assert m is not None
        self.assertEqual((m[0].name, m[1]), ("usage", "refresh"))

        # /status refreshes persisted session fields and uses managed server settings port (ignoring inherited PORT).
        st_cmd, st_args = commands.match_local_command("/status") or (None, "")
        assert st_cmd is not None and st_cmd.handler is not None
        s = runner.Session(id="agyg-stat1", cwd=str(self.ws), model="deep", chat="https://gemini.google.com/app/1111222233334444", chat_turns=4)
        s.save()
        with mock.patch.object(config, "server_settings", return_value={"PORT": 8791}), \
             mock.patch.object(config, "http_health_ok", return_value=True):
            status_with_chat = asyncio.run(st_cmd.handler(s, st_args))
        self.assertIn("https://gemini.google.com/app/1111222233334444", status_with_chat)
        # Simulate TTL cleanup clearing chat on disk while in-memory session still holds old values.
        persisted = runner.Session.load("agyg-stat1", str(self.ws))
        persisted.chat, persisted.chat_turns = None, 0
        persisted.save()
        with mock.patch.dict(os.environ, {"PORT": "3000"}), \
             mock.patch.object(config, "server_settings", return_value={"PORT": 8791}), \
             mock.patch.object(config, "http_health_ok", return_value=True) as health_mock:
            status_out = asyncio.run(st_cmd.handler(s, st_args))
        self.assertIn("agyg-stat1", status_out)
        self.assertIn("0 / 30", status_out)
        self.assertIn("(none", status_out)
        self.assertIn("Compaction:", status_out)
        self.assertIn("fallback `chat/auto`", status_out)
        self.assertIn("127.0.0.1:8791", status_out)
        health_mock.assert_called_once_with("http://127.0.0.1:8791/health", 1.5, expect_app="agy-gemini")

        # /usage refresh is intercepted in session/prompt without starting an AI turn.
        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)

        snap = usage.parse_usage_text(SAMPLE_USAGE_TEXT, account="user@example.com")
        acp.sessions["agyg-usage1"] = runner.Session(id="agyg-usage1", cwd=str(self.ws), model="deep")
        with mock.patch.object(acp, "send", side_effect=fake_send), \
             mock.patch.object(usage, "fetch_usage", return_value=snap) as fetch_mock, \
             mock.patch.object(runner, "run_turn") as run_turn_mock, \
             mock.patch.object(acp, "_ensure_server_running") as srv_mock:
            asyncio.run(acp.handle({
                "id": 42, "method": "session/prompt",
                "params": {"sessionId": "agyg-usage1", "prompt": [{"type": "text", "text": "/usage refresh"}]},
            }))
        fetch_mock.assert_called_once_with(force_refresh=True, ensure_running=True)
        run_turn_mock.assert_not_called()
        srv_mock.assert_not_called()
        chunks = [m for m in sent if m.get("method") == "session/update" and m["params"]["update"]["sessionUpdate"] == "agent_message_chunk"]
        self.assertEqual(len(chunks), 1)
        self.assertIn("32%", chunks[0]["params"]["update"]["content"]["text"])

    def test_acp_prompt_text_attachments_and_temp_cleanup(self) -> None:
        # Preserves client harness XML tags verbatim.
        preserved = acp.prompt_text([
            {"type": "text", "text": "<t3_code_instructions>Default</t3_code_instructions>\n<pull_request_linking>link</pull_request_linking>\nFix bug"},
            {"type": "resource_link", "uri": "file:///a.py"},
        ])
        self.assertIn("<t3_code_instructions>", preserved)
        self.assertIn("Fix bug\n\n(see file:///a.py)", preserved)

        # Cleans up stale image-*, audio-*, and img-* files while preserving unrelated files, and extracts image/audio/video attachments.
        img_dir = self.tmp / "acp-images"
        img_dir.mkdir(parents=True, exist_ok=True)
        old_ts = time.time() - 7200
        for name in ("image-old.png", "audio-old.wav", "img-old.jpg", "keep.txt"):
            p = img_dir / name
            p.write_bytes(b"x")
            os.utime(p, (old_ts, old_ts))

        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
        wav_b64 = base64.b64encode(b"RIFF\x00\x00\x00\x00WAVE").decode("ascii")
        vid = self.tmp / "clip.mp4"
        vid.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        with mock.patch.object(config, "TMP_DIR", self.tmp):
            txt = acp.prompt_text([
                {"type": "text", "text": "Inspect media"},
                {"type": "image", "data": png_b64, "mimeType": "image/png"},
                {"type": "audio", "data": wav_b64, "mimeType": "audio/wav"},
                {"type": "resource_link", "uri": vid.as_uri()},
            ])
        for gone in ("image-old.png", "audio-old.wav", "img-old.jpg"):
            self.assertFalse((img_dir / gone).exists())
        self.assertTrue((img_dir / "keep.txt").exists())
        found = bridge._extract_attached_images(txt)
        self.assertEqual(len(found), 3)
        self.assertTrue(any(p.endswith(".png") for p in found))
        self.assertTrue(any(p.endswith(".wav") for p in found))
        self.assertTrue(any(p.endswith(".mp4") for p in found))

    def test_acp_config_options_cascading_and_in_place_updates(self) -> None:
        cache_file = self.tmp / "accounts.json"
        cache_file.write_text(json.dumps({
            "user@example.com": {
                "task_mode": True,
                "task_mode_ids": ["helium", "neon"],
                "thinking_levels": [
                    {"value": "low", "name": "Low", "description": "Fast and efficient"},
                    {"value": "medium", "name": "Medium", "description": "Balanced depth"},
                    {"value": "high", "name": "High", "description": "Extra thorough"},
                ],
                "modes_catalog": [
                    {"id": "auto", "label": "Auto", "model_name": "", "display_name": "Auto", "locked": False},
                    {"id": "helium", "label": "Everyday help", "model_name": "Helium", "display_name": "Helium", "locked": False},
                    {"id": "neon", "label": "Deeper analysis", "model_name": "Neon", "display_name": "Neon", "locked": False},
                    {"id": "carbon", "label": "Code and complex work", "model_name": "Carbon", "display_name": "Carbon", "locked": True, "has_lock": True},
                ],
            }
        }), encoding="utf-8")

        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)

        async def flow() -> None:
            await acp.handle({"id": 1, "method": "session/new", "params": {"cwd": str(self.ws)}})
            sid = next(m["result"]["sessionId"] for m in sent if m.get("id") == 1)
            live_obj = acp.sessions[sid]

            # 1. Default is chat/auto -> no separate mode option and no thought_level option yet.
            opts1 = {o["id"]: o for o in next(m["result"]["configOptions"] for m in sent if m.get("id") == 1)}
            self.assertNotIn("mode", opts1)
            self.assertEqual(opts1["model"]["currentValue"], "chat/auto")
            self.assertEqual(
                [(o["value"], o["name"]) for o in opts1["model"]["options"]],
                [
                    ("chat/auto", "Auto (Chat)"),
                    ("chat/helium", "Helium (Chat)"),
                    ("chat/neon", "Neon (Chat)"),
                    ("task/helium", "Helium (Task)"),
                    ("task/neon", "Neon (Task)"),
                ],
            )
            self.assertNotIn("thought_level", opts1)

            # 2. Switch model to chat/helium -> thought_level appears dynamically; Session object kept in place.
            await acp.handle({"id": 2, "method": "session/set_config_option",
                              "params": {"sessionId": sid, "configId": "model", "value": "chat/helium"}})
            self.assertIs(acp.sessions[sid], live_obj)
            opts2 = {o["id"]: o for o in next(m["result"]["configOptions"] for m in sent if m.get("id") == 2)}
            self.assertEqual(opts2["model"]["currentValue"], "chat/helium")
            self.assertIn("thought_level", opts2)
            self.assertEqual(opts2["thought_level"]["currentValue"], "medium")

            # 3. Set thought_level to high.
            await acp.handle({"id": 3, "method": "session/set_config_option",
                              "params": {"sessionId": sid, "configId": "thought_level", "value": "high"}})
            opts3 = {o["id"]: o for o in next(m["result"]["configOptions"] for m in sent if m.get("id") == 3)}
            self.assertEqual(opts3["thought_level"]["currentValue"], "high")

            # 4. Switch to chat/auto, then to task/helium -> mode becomes task, thought_level hidden.
            await acp.handle({"id": 4, "method": "session/set_config_option",
                              "params": {"sessionId": sid, "configId": "model", "value": "chat/auto"}})
            await acp.handle({"id": 5, "method": "session/set_config_option",
                              "params": {"sessionId": sid, "configId": "model", "value": "task/helium"}})
            opts5 = {o["id"]: o for o in next(m["result"]["configOptions"] for m in sent if m.get("id") == 5)}
            self.assertEqual(opts5["model"]["currentValue"], "task/helium")
            self.assertEqual(acp.sessions[sid].mode, "task")
            self.assertTrue(acp.sessions[sid].task)
            self.assertNotIn("thought_level", opts5)

            # 5. Reject thought_level while in task mode and reject unavailable/locked model.
            await acp.handle({"id": 6, "method": "session/set_config_option",
                              "params": {"sessionId": sid, "configId": "thought_level", "value": "medium"}})
            err6 = next(m for m in sent if m.get("id") == 6)
            self.assertIn("error", err6)
            await acp.handle({"id": 61, "method": "session/set_model",
                              "params": {"sessionId": sid, "modelId": "task/carbon"}})
            err61 = next(m for m in sent if m.get("id") == 61)
            self.assertIn("error", err61)

            # 5b. Bare legacy model ID unavailable in current mode falls back across modes; explicit mode/model stays strict.
            await acp.handle({"id": 611, "method": "session/set_config_option",
                              "params": {"sessionId": sid, "configId": "model", "value": "task/auto"}})
            self.assertIn("error", next(m for m in sent if m.get("id") == 611))
            await acp.handle({"id": 62, "method": "session/set_config_option",
                              "params": {"sessionId": sid, "configId": "model", "value": "auto"}})
            opts62 = {o["id"]: o for o in next(m["result"]["configOptions"] for m in sent if m.get("id") == 62)}
            self.assertEqual(opts62["model"]["currentValue"], "chat/auto")
            self.assertEqual(acp.sessions[sid].mode, "chat")
            self.assertFalse(acp.sessions[sid].task)
            await acp.handle({"id": 63, "method": "session/set_config_option",
                              "params": {"sessionId": sid, "configId": "model", "value": "task/helium"}})
            self.assertEqual(acp.sessions[sid].mode, "task")

            # 6. Switching mode preserves active chat + chat_mode so the next turn can compact/roll over cleanly.
            acp.sessions[sid].chat = "https://gemini.google.com/app/aaaabbbbccccdddd"
            acp.sessions[sid].chat_account = "user@example.com"
            acp.sessions[sid].chat_mode = "task"
            acp.sessions[sid].chat_turns = 3
            acp.sessions[sid].save()
            await acp.handle({"id": 7, "method": "session/set_mode",
                              "params": {"sessionId": sid, "modeId": "chat"}})
            updates = [m["params"]["update"] for m in sent if m.get("method") == "session/update"]
            self.assertTrue(any(u.get("sessionUpdate") == "current_mode_update" and u.get("currentModeId") == "chat" for u in updates))
            self.assertTrue(any(u.get("sessionUpdate") == "config_option_update" for u in updates))
            # Persisted state updates mode=chat while retaining chat/chat_mode="task" until next turn.
            reloaded = runner.Session.load(sid)
            self.assertEqual((reloaded.mode, reloaded.model, reloaded.thought_level), ("chat", "helium", "high"))
            self.assertEqual(reloaded.chat, "https://gemini.google.com/app/aaaabbbbccccdddd")
            self.assertEqual(reloaded.chat_account, "user@example.com")
            self.assertEqual(reloaded.chat_mode, "task")
            self.assertEqual(reloaded.chat_turns, 3)

            # 7. Reject mode change while a turn is running (s.proc set OR turn.lock held during startup).
            acp.sessions[sid].proc = mock.Mock()
            await acp.handle({"id": 71, "method": "session/set_mode",
                              "params": {"sessionId": sid, "modeId": "task"}})
            err71 = next(m for m in sent if m.get("id") == 71)
            self.assertEqual(err71["error"]["code"], acp.ACP_SESSION_BUSY)
            self.assertEqual(acp.sessions[sid].mode, "chat")
            acp.sessions[sid].proc = None
            with config.file_lock(config.SESS_DIR / f"{sid}.turn.lock", blocking=False):
                await acp.handle({"id": 72, "method": "session/set_config_option",
                                  "params": {"sessionId": sid, "configId": "model", "value": "task/helium"}})
            err72 = next(m for m in sent if m.get("id") == 72)
            self.assertEqual(err72["error"]["code"], acp.ACP_SESSION_BUSY)
            self.assertEqual(acp.sessions[sid].mode, "chat")

            # 8. session/load persists normalized model when saved model is now plan-locked.
            locked_s = runner.Session(id="agyg-locked1", cwd=str(self.ws), mode="chat", model="carbon")
            locked_s.save()
            await acp.handle({"id": 8, "method": "session/load",
                              "params": {"sessionId": "agyg-locked1", "cwd": str(self.tmp)}})
            res8 = next(m["result"] for m in sent if m.get("id") == 8)
            self.assertEqual(res8["models"]["currentModelId"], "chat/auto")
            disk_locked = json.loads((self.sess_dir / "agyg-locked1.json").read_text(encoding="utf-8"))
            self.assertEqual(disk_locked["model"], "auto")
            self.assertEqual(disk_locked["cwd"], str(self.ws))

        with mock.patch.object(config, "ACCOUNT_CACHE", cache_file), \
             mock.patch.object(config, "effective_setting", return_value=("", "default")), \
             mock.patch.object(config, "child_env", return_value={}), \
             mock.patch.object(acp, "send", side_effect=fake_send), \
             mock.patch.object(acp, "_sync_bridge"):
            asyncio.run(flow())

    def test_acp_compaction_update_capability_lifecycle_and_replay(self) -> None:
        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)

        async def flow() -> None:
            # 1. Without clientCapabilities.session.compaction, no compaction_update is emitted.
            await acp.handle({"id": 1, "method": "initialize", "params": {"clientCapabilities": {"session": {"compaction": None}}}})
            self.assertFalse(acp._client_supports_compaction())
            s_legacy = runner.Session(
                id="agyg-cmp-legacy",
                cwd=str(self.ws),
                mode="task",
                model="neon",
                started=True,
                chat="https://gemini.google.com/app/1111222233334444",
                chat_account="owner@example.com",
                chat_mode="task",
                chat_turns=5,
                qids=["q1"],
            )
            s_legacy.save()

            async def ok_run(*args, **kwargs):
                return "end_turn", 0, [], "<summary>## Primary Request, User Goals & Stopping Criteria\nLegacy client summary.</summary>"

            with mock.patch.object(runner, "_run", side_effect=ok_run):
                await runner.run_turn(s_legacy, "/compact", acp.ACPSink(s_legacy.id), persistent_chat=True)
            cmp_legacy = [m for m in sent if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") == "compaction_update"]
            self.assertEqual(cmp_legacy, [])
            msg_legacy = [m["params"]["update"]["content"]["text"] for m in sent if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") == "agent_message_chunk"]
            self.assertTrue(any("Legacy client summary." in t for t in msg_legacy))

            # 2. With clientCapabilities.session.compaction: {}, emits in_progress -> completed with summary and matching compactionId.
            sent.clear()
            await acp.handle({"id": 2, "method": "initialize", "params": {"clientCapabilities": {"session": {"compaction": {}}}}})
            self.assertTrue(acp._client_supports_compaction())
            s_cap = runner.Session(
                id="agyg-cmp-cap",
                cwd=str(self.ws),
                mode="task",
                model="neon",
                started=True,
                chat="https://gemini.google.com/app/2222333344445555",
                chat_account="owner@example.com",
                chat_mode="task",
                chat_turns=5,
                qids=["q1", "q2"],
            )
            s_cap.save()
            with mock.patch.object(runner, "_run", side_effect=ok_run):
                await runner.run_turn(s_cap, "/compact", acp.ACPSink(s_cap.id), persistent_chat=True)
            cmp_updates = [m["params"]["update"] for m in sent if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") == "compaction_update"]
            self.assertEqual([u["status"] for u in cmp_updates], ["in_progress", "completed"])
            self.assertEqual(cmp_updates[0]["compactionId"], cmp_updates[1]["compactionId"])
            self.assertTrue(cmp_updates[0]["compactionId"].startswith("cmp_"))
            self.assertEqual(cmp_updates[1]["summary"][0]["type"], "text")
            self.assertIn("Legacy client summary.", cmp_updates[1]["summary"][0]["text"])
            # Summary is not duplicated in agent_message_chunk when native compaction_update is active.
            msg_cap = [m["params"]["update"]["content"]["text"] for m in sent if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") == "agent_message_chunk"]
            self.assertEqual(len(msg_cap), 1)
            self.assertNotIn("Legacy client summary.", msg_cap[0])

            # 3. Failed and cancelled compactions always emit a terminal status.
            sent.clear()
            s_cap.chat = "https://gemini.google.com/app/2222333344445555"
            s_cap.chat_account = "owner@example.com"

            async def fail_run(*args, **kwargs):
                return "end_turn", 1, ["boom"], ""

            with mock.patch.object(runner, "_run", side_effect=fail_run):
                await runner.compact_session(s_cap, acp.ACPSink(s_cap.id), reason="manual", force=True)
            fail_updates = [m["params"]["update"] for m in sent if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") == "compaction_update"]
            self.assertEqual([u["status"] for u in fail_updates], ["in_progress", "failed"])
            self.assertEqual(fail_updates[0]["compactionId"], fail_updates[1]["compactionId"])
            self.assertTrue(bool(fail_updates[1].get("error")))

            sent.clear()

            async def cancel_run(*args, **kwargs):
                return "cancelled", 1, [], ""

            with mock.patch.object(runner, "_run", side_effect=cancel_run):
                await runner.compact_session(s_cap, acp.ACPSink(s_cap.id), reason="manual", force=True)
            canc_updates = [m["params"]["update"] for m in sent if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") == "compaction_update"]
            self.assertEqual([u["status"] for u in canc_updates], ["in_progress", "cancelled"])
            self.assertEqual(canc_updates[0]["compactionId"], canc_updates[1]["compactionId"])

            # 4. session/load replays compaction_update at the compacted_through_qid boundary and strips injected rollover headers.
            acp.inbox.ensure_state(self.ws)
            (self.ws / config.STATE_FOLDER / "questions" / "q1.md").write_text("Q1", encoding="utf-8")
            (self.ws / config.STATE_FOLDER / "answers" / "q1.md").write_text("A1", encoding="utf-8")
            injected_q2 = (
                "This session is being continued in a fresh Gemini thread. Resume seamlessly.\n\n"
                "[Compacted Session Context]\nOld summary\n\n[Current User Request]\nQ2 real prompt"
            )
            (self.ws / config.STATE_FOLDER / "questions" / "q2.md").write_text(injected_q2, encoding="utf-8")
            (self.ws / config.STATE_FOLDER / "answers" / "q2.md").write_text("A2", encoding="utf-8")
            s_cap.compacted_through_qid = "q1"
            s_cap.save()
            sent.clear()
            await acp.handle({"id": 3, "method": "session/load", "params": {"sessionId": s_cap.id, "cwd": str(self.ws)}})
            seq = [m["params"]["update"]["sessionUpdate"] for m in sent if m.get("method") == "session/update"]
            self.assertEqual(seq[:5], ["user_message_chunk", "agent_message_chunk", "compaction_update", "user_message_chunk", "agent_message_chunk"])
            user_chunks = [m["params"]["update"]["content"]["text"] for m in sent if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") == "user_message_chunk"]
            self.assertEqual(user_chunks, ["Q1", "Q2 real prompt"])

            # Without capability, session/load omits compaction_update.
            sent.clear()
            await acp.handle({"id": 4, "method": "initialize", "params": {"clientCapabilities": {}}})
            await acp.handle({"id": 5, "method": "session/load", "params": {"sessionId": s_cap.id, "cwd": str(self.ws)}})
            seq_no_cap = [m["params"]["update"]["sessionUpdate"] for m in sent if m.get("method") == "session/update"]
            self.assertNotIn("compaction_update", seq_no_cap)

        with mock.patch.object(acp, "send", side_effect=fake_send), mock.patch.object(acp, "_sync_bridge"):
            asyncio.run(flow())

    def test_acp_quota_error_reset_resolution_and_prompt_error_codes(self) -> None:
        import datetime

        now_utc = datetime.datetime(2026, 12, 25, 10, 0, 0, tzinfo=datetime.timezone.utc)
        # Future timestamp passes; past or offset-less timestamps are rejected.
        self.assertEqual(acp._future_iso_utc("2026-12-25T15:00:00+02:00", now=now_utc), "2026-12-25T13:00:00Z")
        self.assertIsNone(acp._future_iso_utc("2026-12-25T09:59:59Z", now=now_utc))
        self.assertIsNone(acp._future_iso_utc("2026-12-25T10:00:00Z", now=now_utc))
        self.assertIsNone(acp._future_iso_utc("2026-12-25T15:00:00", now=now_utc))

        # 1. Fast path parses relative AND wall-clock Gemini limit messages without calling fetch_usage.
        with mock.patch.object(usage, "fetch_usage") as mock_fetch:
            res = acp._resolve_quota_reset_at("Usage limit reached. Resets in 2 hours.", now=now_utc)
            res_wall = acp._resolve_quota_reset_at(
                "Neon has reached its Gemini usage limit. Limit resets 20 Dec 2030, 4:38 pm",
                now=now_utc,
            )
        self.assertEqual(res, "2026-12-25T12:00:00Z")
        self.assertIsNotNone(res_wall)
        self.assertRegex(str(res_wall), r"^2030-12-20T\d{2}:\d{2}:00Z$")
        mock_fetch.assert_not_called()

        # 2. Fallback picks the LATEST future resets_at across spent windows (>= 100%) and ignores past resets.
        snap = usage.UsageSnapshot(
            account="u@example.com",
            plan="PRO",
            fetched_at="2026-12-25T10:00:00Z",
            windows=(
                usage.UsageWindow(id="past", kind="other", label="Old limit", used_percent=100.0, resets_at="2026-12-25T09:00:00Z"),
                usage.UsageWindow(id="session", kind="session", label="Current usage", used_percent=100.0, resets_at="2026-12-25T14:00:00Z"),
                usage.UsageWindow(id="weekly", kind="weekly", label="Weekly limit", used_percent=100.0, resets_at="2026-12-30T08:00:00Z"),
                usage.UsageWindow(id="monthly", kind="monthly", label="Monthly limit", used_percent=50.0, resets_at="2027-01-10T00:00:00Z"),
            ),
        )
        with mock.patch.object(usage, "fetch_usage", return_value=snap) as mock_force:
            self.assertEqual(acp._resolve_quota_reset_at("Gemini usage limit reached.", now=now_utc), "2026-12-30T08:00:00Z")
        mock_force.assert_called_once_with(force_refresh=True, timeout=8.0, ensure_running=False, allow_stale=False)

        # 3. Unspent windows or fetch errors yield None (no bogus reset time).
        unspent = usage.UsageSnapshot(
            account="u@example.com",
            plan="PRO",
            fetched_at="2026-12-25T10:00:00Z",
            windows=(
                usage.UsageWindow(id="session", kind="session", label="Current usage", used_percent=40.0, resets_at="2026-12-25T14:00:00Z"),
            ),
        )
        with mock.patch.object(usage, "fetch_usage", return_value=unspent):
            self.assertIsNone(acp._resolve_quota_reset_at("Gemini usage limit reached.", now=now_utc))
        with mock.patch.object(usage, "fetch_usage", side_effect=usage.UsageError("offline")):
            self.assertIsNone(acp._resolve_quota_reset_at("Gemini usage limit reached.", now=now_utc))

        # 4. session/prompt wires -32003 (with & without data.resetsAt), -32000 verification, acp.ACP_SESSION_BUSY busy/lock, and -32603 MCP down.
        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)

        async def _run() -> None:
            await acp.handle({"id": 1, "method": "session/new", "params": {"cwd": str(self.ws)}})
            sid = next(m["result"]["sessionId"] for m in sent if m.get("id") == 1)

            with mock.patch.object(acp, "_ensure_server_running", return_value=False):
                await acp.handle({"id": 2, "method": "session/prompt", "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]}})

            acp.sessions[sid].proc = mock.Mock()
            await acp.handle({"id": 3, "method": "session/prompt", "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]}})
            acp.sessions[sid].proc = None

            with config.file_lock(config.SESS_DIR / f"{sid}.turn.lock", blocking=False):
                await acp.handle({"id": 31, "method": "session/prompt", "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]}})

            async def fake_quota_turn(session, text, sink, **kwargs):
                await sink.failed(runner.USAGE_LIMIT_EXIT, "Gemini usage limit reached.", ["[agy-gemini 10:00:00] error: Limit hit"], "")
                return "end_turn"

            async def fake_verify_turn(session, text, sink, **kwargs):
                await sink.failed(runner.GOOGLE_VERIFICATION_EXIT, runner.GOOGLE_VERIFICATION_HINT, ["[agy-gemini 10:00:00] error: Verify in Chrome"], "")
                return "end_turn"

            with mock.patch.object(acp, "_ensure_server_running", return_value=True), \
                 mock.patch.object(runner, "run_turn", side_effect=fake_quota_turn), \
                 mock.patch.object(acp, "_resolve_quota_reset_at", return_value="2030-01-01T00:00:00Z"):
                await acp.handle({"id": 4, "method": "session/prompt", "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]}})

            with mock.patch.object(acp, "_ensure_server_running", return_value=True), \
                 mock.patch.object(runner, "run_turn", side_effect=fake_quota_turn), \
                 mock.patch.object(acp, "_resolve_quota_reset_at", return_value=None):
                await acp.handle({"id": 5, "method": "session/prompt", "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]}})

            with mock.patch.object(acp, "_ensure_server_running", return_value=True), \
                 mock.patch.object(runner, "run_turn", side_effect=fake_verify_turn):
                await acp.handle({"id": 6, "method": "session/prompt", "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]}})

        with mock.patch.object(acp, "send", side_effect=fake_send), mock.patch.object(acp, "_sync_bridge"):
            asyncio.run(_run())
        by_id = {m["id"]: m for m in sent if "id" in m}
        self.assertEqual(by_id[2]["error"]["code"], -32603)
        self.assertEqual(by_id[3]["error"]["code"], acp.ACP_SESSION_BUSY)
        self.assertEqual(by_id[31]["error"]["code"], acp.ACP_SESSION_BUSY)
        self.assertEqual(by_id[4]["error"]["code"], -32003)
        self.assertEqual(by_id[4]["error"]["data"], {"resetsAt": "2030-01-01T00:00:00Z"})
        self.assertEqual(by_id[5]["error"]["code"], -32003)
        self.assertNotIn("data", by_id[5]["error"])
        self.assertEqual(by_id[6]["error"]["code"], -32000)
        self.assertEqual(by_id[6]["error"]["data"], {"reason": "verification_required"})
        self.assertEqual(by_id[6]["error"]["message"], "Verify in Chrome")

    def test_acp_usage_update_and_status_context_pressure(self) -> None:
        sent: list[dict] = []

        async def fake_send(obj: dict) -> None:
            sent.append(obj)

        async def flow() -> None:
            await acp.handle({"id": 1, "method": "initialize", "params": {"clientCapabilities": {}}})
            sent.clear()
            await acp.handle({"id": 2, "method": "session/new", "params": {"cwd": str(self.ws)}})
            sid = next(m["result"]["sessionId"] for m in sent if m.get("id") == 2)
            usage_new = [
                m["params"]["update"] for m in sent
                if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") == "usage_update"
            ]
            self.assertEqual(len(usage_new), 1)
            self.assertEqual(usage_new[0]["used"], 0)
            self.assertEqual(usage_new[0]["size"], 600_000)
            self.assertEqual(usage_new[0]["_meta"]["zone"], "green")

            # Persist non-zero telemetry and verify session/load + /status surface it accurately.
            s = acp.sessions[sid]
            s.chat_turns = 5
            s.chat_est_tokens = 486_000
            s.chat_tool_calls = 72
            s.chat_dom_chars = 120_000
            s.save()

            sent.clear()
            await acp.handle({"id": 3, "method": "session/load", "params": {"sessionId": sid, "cwd": str(self.ws)}})
            usage_load = [
                m["params"]["update"] for m in sent
                if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") == "usage_update"
            ]
            self.assertEqual(len(usage_load), 1)
            self.assertEqual(usage_load[0]["used"], 486_000)
            self.assertEqual(usage_load[0]["size"], 600_000)
            self.assertEqual(usage_load[0]["_meta"]["zone"], "yellow")
            self.assertEqual(usage_load[0]["_meta"]["toolCalls"], 72)

            sent.clear()
            with mock.patch.object(config, "http_health_ok", return_value=True):
                await acp.handle({"id": 4, "method": "session/prompt", "params": {
                    "sessionId": sid, "prompt": [{"type": "text", "text": "/status"}],
                }})
            status_text = "".join(
                m["params"]["update"]["content"]["text"] for m in sent
                if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
            )
            self.assertIn("Context pressure:", status_text)
            self.assertIn("81%", status_text)
            self.assertIn("486k/600k", status_text)
            self.assertIn("72/200", status_text)

            # When max_tokens == 0, usage_update is omitted per ACP spec.
            sent.clear()
            with mock.patch.object(config, "compact_max_tokens", return_value=0):
                await acp.handle({"id": 5, "method": "session/load", "params": {"sessionId": sid, "cwd": str(self.ws)}})
            usage_disabled = [
                m["params"]["update"] for m in sent
                if m.get("method") == "session/update" and m["params"]["update"].get("sessionUpdate") == "usage_update"
            ]
            self.assertEqual(usage_disabled, [])

        with mock.patch.object(acp, "send", side_effect=fake_send), mock.patch.object(acp, "_sync_bridge"):
            asyncio.run(flow())

    def test_set_title_preserves_live_session_state(self) -> None:
        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)

        async def flow() -> None:
            await acp.handle({"id": 1, "method": "session/new", "params": {"cwd": str(self.ws)}})
            sid = next(m["result"]["sessionId"] for m in sent if m.get("id") == 1)
            live = acp.sessions[sid]
            stop_thread = object()
            stop_abort = object()
            live.cancelled = True
            live._stop_sent = True
            live._stop_thread = stop_thread  # type: ignore[assignment]
            live._stop_abort = stop_abort  # type: ignore[assignment]
            live.run_key = "1234-agyg-live"

            await acp.handle({"id": 2, "method": "session/set_title", "params": {"sessionId": sid, "title": "Renamed Mid-Turn"}})

            self.assertIs(acp.sessions[sid], live)
            self.assertEqual(live.title, "Renamed Mid-Turn")
            self.assertTrue(live.cancelled)
            self.assertTrue(live._stop_sent)
            self.assertIs(live._stop_thread, stop_thread)
            self.assertIs(live._stop_abort, stop_abort)
            self.assertEqual(live.run_key, "1234-agyg-live")
            saved = config.read_json(config.SESS_DIR / f"{sid}.json", None)
            self.assertIsInstance(saved, dict)
            self.assertEqual(saved["title"], "Renamed Mid-Turn")

        with mock.patch.object(acp, "send", side_effect=fake_send), mock.patch.object(acp, "_sync_bridge"):
            asyncio.run(flow())


if __name__ == "__main__":
    unittest.main()
