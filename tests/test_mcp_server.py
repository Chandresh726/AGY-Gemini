"""End-to-end tests for agy_gemini.server (OAuth 2.1 + PKCE + MCP tools + sandbox confinement)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import tests  # noqa: F401
from agy_gemini.core import winplat
from agy_gemini.runtime import inbox


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TestServerMCP(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="agyg-srv-")).resolve()
        cls.home = cls.tmp / "home"
        cls.state = cls.home / "state"
        cls.ws = cls.tmp / "ws"
        cls.t3_wt = cls.tmp / "t3" / "worktrees"
        cls.t3_secret = cls.tmp / "t3" / "userdata"
        cls.state.mkdir(parents=True)
        cls.ws.mkdir(parents=True)
        cls.t3_wt.mkdir(parents=True)
        cls.t3_secret.mkdir(parents=True)
        (cls.ws / "hello.txt").write_text("hello from workspace\n", encoding="utf-8")
        (cls.ws / "sub").mkdir()
        (cls.t3_wt / "repo-a").mkdir()
        (cls.t3_wt / "repo-a" / "wt.txt").write_text("hello from worktree\n", encoding="utf-8")
        (cls.t3_secret / "secret.json").write_text("{\"token\": \"nope\"}\n", encoding="utf-8")
        (cls.state / "passphrase").write_text("test-passphrase-123\n", encoding="utf-8")
        cls.port = _free_port()
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.passphrase = "test-passphrase-123"
        cls.redirect = "https://example.com/oauth/callback"

        server_env = cls.home / "server.env"
        server_env.write_text(
            f"PORT={cls.port}\n"
            f"PUBLIC_URL={cls.base}\n"
            "ACCESS=sandbox\n"
            "ALLOW_NETWORK=0\n"
            f"WORKSPACE={cls.ws}\n"
            f"SANDBOX_EXTRA_ROOTS=/t3-worktrees={cls.t3_wt}\n"
            f"STATE_DIR={cls.state}\n",
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["AGY_GEMINI_HOME"] = str(cls.home)
        env["AGY_GEMINI_SERVER_ENV"] = str(server_env)
        env["PYTHONUTF8"] = "1"
        cls.log_path = cls.tmp / "server.log"
        with open(cls.log_path, "wb") as log_fh:
            cls.proc = subprocess.Popen(
                [sys.executable, "-m", "agy_gemini.mcp.server"],
                stdout=log_fh,
                stderr=log_fh,
                stdin=subprocess.DEVNULL,
                env=env,
                creationflags=winplat.no_window_flags(),
            )
        cls.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                st, body, _ = cls._req("GET", "/health")
                if st == 200 and json.loads(body).get("ok"):
                    return
            except OSError:
                pass
            if cls.proc.poll() is not None:
                break
            time.sleep(0.15)
        log_text = ""
        try:
            log_text = cls.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
        cls.tearDownClass()
        raise RuntimeError(f"server failed to start; log:\n{log_text}")

    @classmethod
    def tearDownClass(cls) -> None:
        if getattr(cls, "proc", None) and cls.proc.poll() is None:
            winplat.kill_tree(cls.proc.pid)
            try:
                cls.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cls.proc.kill()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def _req(cls, method: str, path: str, *, data: bytes | None = None,
             form: dict | None = None, json_body: dict | None = None,
             headers: dict | None = None) -> tuple[int, bytes, dict]:
        hdrs = dict(headers or {})
        if form is not None:
            data = urllib.parse.urlencode(form).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(cls.base + path, data=data, headers=hdrs, method=method)
        try:
            with cls.opener.open(req, timeout=45) as resp:
                return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as e:
            try:
                return e.code, e.read(), {k.lower(): v for k, v in e.headers.items()}
            finally:
                e.close()

    @staticmethod
    def _parse_mcp(body: bytes) -> dict:
        text = body.decode("utf-8", errors="replace").strip()
        if text.startswith("event:") or "\ndata:" in text or text.startswith("data:"):
            for line in text.splitlines():
                if line.startswith("data:"):
                    payload = line[5:].strip()
                    if payload:
                        return json.loads(payload)
        return json.loads(text) if text else {}

    def _oauth_tokens(self) -> tuple[str, str, str]:
        st, body, hdrs = self._req("GET", "/mcp")
        self.assertEqual(st, 401)
        self.assertIn("resource_metadata=", hdrs.get("www-authenticate", ""))

        st, body, _ = self._req("GET", "/.well-known/oauth-protected-resource/mcp")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)["resource"].endswith("/mcp"))

        st, body, _ = self._req("GET", "/.well-known/oauth-authorization-server")
        self.assertEqual(st, 200)
        self.assertIn("S256", body.decode("utf-8"))

        st, body, _ = self._req("POST", "/register", json_body={
            "client_name": "agy-gemini-test",
            "redirect_uris": [self.redirect],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        })
        self.assertEqual(st, 201)
        reg = json.loads(body)
        client_id = reg["client_id"]
        self.assertNotIn("client_secret", reg)

        verifier = secrets.token_urlsafe(32)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_hex(8)
        qs = urllib.parse.urlencode({
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": self.redirect,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        })
        st, _, hdrs = self._req("GET", f"/authorize?{qs}")
        self.assertIn(st, (302, 303, 307))
        loc = hdrs["location"]
        req_id = urllib.parse.parse_qs(urllib.parse.urlsplit(loc).query)["req"][0]

        st, body, hdrs = self._req("GET", f"/login?req={req_id}")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertIn("no-referrer", hdrs.get("referrer-policy", ""))
        self.assertIn("Authorize AGY-Gemini", body.decode("utf-8"))

        st, body, _ = self._req("POST", "/login", form={"req": req_id, "passphrase": "wrong"})
        self.assertEqual(st, 401)
        self.assertIn("Wrong passphrase", body.decode("utf-8"))

        st, _, hdrs = self._req("POST", "/login", form={"req": req_id, "passphrase": self.passphrase})
        self.assertIn(st, (302, 303))
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(hdrs["location"]).query)
        self.assertEqual(q["state"][0], state)
        code = q["code"][0]

        # Pending request consumed
        st, _, _ = self._req("POST", "/login", form={"req": req_id, "passphrase": self.passphrase})
        self.assertEqual(st, 400)

        # Wrong PKCE verifier rejected
        st, _, _ = self._req("POST", "/token", form={
            "grant_type": "authorization_code", "code": code, "client_id": client_id,
            "redirect_uri": self.redirect, "code_verifier": "bad-verifier-" * 4,
        })
        self.assertEqual(st, 400)

        # Real token exchange
        st, body, _ = self._req("POST", "/token", form={
            "grant_type": "authorization_code", "code": code, "client_id": client_id,
            "redirect_uri": self.redirect, "code_verifier": verifier,
        })
        self.assertEqual(st, 200)
        tok = json.loads(body)

        # Auth code replay rejected
        st, body, _ = self._req("POST", "/token", form={
            "grant_type": "authorization_code", "code": code, "client_id": client_id,
            "redirect_uri": self.redirect, "code_verifier": verifier,
        })
        self.assertEqual(st, 400)
        self.assertIn(b"invalid_grant", body)

        # Refresh rotation
        st, body, _ = self._req("POST", "/token", form={
            "grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": client_id,
        })
        self.assertEqual(st, 200)
        tok2 = json.loads(body)
        self.assertNotEqual(tok2["access_token"], tok["access_token"])

        # Old refresh token rejected
        st, _, _ = self._req("POST", "/token", form={
            "grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": client_id,
        })
        self.assertEqual(st, 400)
        return client_id, tok2["access_token"], tok2["refresh_token"]

    def _mcp_init(self, access: str) -> tuple[str, dict]:
        hdrs = {"Authorization": f"Bearer {access}", "Accept": "application/json, text/event-stream"}
        st, body, rh = self._req("POST", "/mcp", headers=hdrs, json_body={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "1"}},
        })
        self.assertEqual(st, 200)
        sid = rh["mcp-session-id"]
        init_res = self._parse_mcp(body)["result"]
        st, _, _ = self._req("POST", "/mcp", headers={**hdrs, "Mcp-Session-Id": sid},
                             json_body={"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertIn(st, (200, 202, 204))
        return sid, init_res

    def _call_tool(self, access: str, sid: str, rid: int, name: str, args: dict) -> tuple[bool, str]:
        hdrs = {
            "Authorization": f"Bearer {access}",
            "Accept": "application/json, text/event-stream",
            "Mcp-Session-Id": sid,
        }
        st, body, _ = self._req("POST", "/mcp", headers=hdrs, json_body={
            "jsonrpc": "2.0", "id": rid, "method": "tools/call",
            "params": {"name": name, "arguments": args},
        })
        self.assertEqual(st, 200, msg=f"tool {name} returned HTTP {st}: {body[:200]!r}")
        res = self._parse_mcp(body)["result"]
        text = "".join(c.get("text", "") for c in res.get("content", []))
        return bool(res.get("isError")), text

    def test_oauth_and_mcp_tools_end_to_end(self) -> None:
        _, access, _ = self._oauth_tokens()

        # Garbage bearer rejected, and unauthenticated Google DELETE teardown still returns 401
        st, _, _ = self._req("POST", "/mcp", headers={"Authorization": "Bearer not-real"})
        self.assertEqual(st, 401)
        st, _, _ = self._req("DELETE", "/mcp", headers={"User-Agent": "Google-HTTP-Java-Client"})
        self.assertEqual(st, 401)

        sid, init = self._mcp_init(access)
        self.assertEqual(init["serverInfo"]["name"], "agy-gemini")
        self.assertIn("submit_answer", init["instructions"])
        self.assertIn("/workspace", init["instructions"])

        # List 14 tools in sandbox mode (12 core incl. mcp_search/mcp_call + sandbox-only list_files/delete_file)
        hdrs = {"Authorization": f"Bearer {access}", "Accept": "application/json, text/event-stream",
                "Mcp-Session-Id": sid}
        st, body, _ = self._req("POST", "/mcp", headers=hdrs, json_body={
            "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {},
        })
        self.assertEqual(st, 200)
        names = [t["name"] for t in self._parse_mcp(body)["result"]["tools"]]
        expected = {
            "read_file", "write_file", "edit_file", "glob", "search", "run_command",
            "submit_answer", "report_progress", "update_plan", "ask_user",
            "mcp_search", "mcp_call",
            "list_files", "delete_file",
        }
        self.assertEqual(set(names), expected)

        # File tools
        err, txt = self._call_tool(access, sid, 10, "list_files", {})
        self.assertFalse(err)
        self.assertIn("hello.txt", txt)

        err, txt = self._call_tool(access, sid, 11, "read_file", {"path": "/workspace/hello.txt"})
        self.assertFalse(err)
        self.assertIn("[lines 1-", txt)
        self.assertIn("1|hello from workspace", txt)

        err, txt = self._call_tool(access, sid, 12, "write_file",
                                   {"path": "sub/new.txt", "content": "alpha\nbeta\nalpha\n"})
        self.assertFalse(err)
        self.assertEqual((self.ws / "sub" / "new.txt").read_text(encoding="utf-8"), "alpha\nbeta\nalpha\n")

        # Ambiguous edit rejected (expected error!)
        err, txt = self._call_tool(access, sid, 13, "edit_file",
                                   {"path": "sub/new.txt", "old_string": "alpha", "new_string": "ALPHA"})
        self.assertTrue(err)
        self.assertIn("matches 2 times", txt)

        err, txt = self._call_tool(access, sid, 14, "edit_file",
                                   {"path": "sub/new.txt", "old_string": "alpha", "new_string": "ALPHA",
                                    "replace_all": True})
        self.assertFalse(err)
        self.assertIn("2 replacements", txt)

        err, txt = self._call_tool(access, sid, 15, "search", {"pattern": "ALPHA"})
        self.assertFalse(err)
        self.assertIn("sub/new.txt:1: ALPHA", txt)
        self.assertIn("sub/new.txt:3: ALPHA", txt)

        # CRLF edit_file fallback preserves CRLF endings
        (self.ws / "crlf.txt").write_bytes(b"line1\r\nline2\r\nline3\r\n")
        err, txt = self._call_tool(access, sid, 16, "edit_file",
                                   {"path": "crlf.txt", "old_string": "line1\nline2", "new_string": "LINE1\nLINE2"})
        self.assertFalse(err, msg=txt)
        self.assertEqual((self.ws / "crlf.txt").read_bytes(), b"LINE1\r\nLINE2\r\nline3\r\n")

        # Indent-tolerant single-match fallback preserves file indentation
        (self.ws / "indent.py").write_text("def f():\n    x = 1\n    return x\n", encoding="utf-8")
        err, txt = self._call_tool(access, sid, 160, "edit_file",
                                   {"path": "indent.py", "old_string": "x = 1\nreturn x", "new_string": "x = 2\nreturn x"})
        self.assertFalse(err, msg=txt)
        self.assertEqual((self.ws / "indent.py").read_text(encoding="utf-8"), "def f():\n    x = 2\n    return x\n")

        # search modes: files, count, context
        err, txt = self._call_tool(access, sid, 165, "search", {"pattern": "ALPHA", "mode": "files"})
        self.assertFalse(err, msg=txt)
        self.assertIn("sub/new.txt", txt)
        self.assertNotIn(":1:", txt)

        err, txt = self._call_tool(access, sid, 166, "search", {"pattern": "ALPHA", "mode": "count"})
        self.assertFalse(err, msg=txt)
        self.assertIn("sub/new.txt:2", txt)

        err, txt = self._call_tool(access, sid, 167, "search", {"pattern": "beta", "context": 1})
        self.assertFalse(err, msg=txt)
        self.assertIn("ALPHA", txt)
        self.assertIn("beta", txt)

        # glob, cwd-relative read_file, delete_file
        err, txt = self._call_tool(access, sid, 168, "glob", {"pattern": "**/*.txt"})
        self.assertFalse(err, msg=txt)
        self.assertIn("hello.txt", txt)
        self.assertIn("sub/new.txt", txt)

        err, txt = self._call_tool(access, sid, 169, "read_file", {"path": "new.txt", "cwd": "/workspace/sub"})
        self.assertFalse(err, msg=txt)
        self.assertIn("ALPHA", txt)

        (self.ws / "temp_del.txt").write_text("bye\n", encoding="utf-8")
        err, txt = self._call_tool(access, sid, 172, "delete_file", {"path": "temp_del.txt"})
        self.assertFalse(err, msg=txt)
        self.assertFalse((self.ws / "temp_del.txt").exists())

        # T3 worktrees root exposed as /t3-worktrees; sibling userdata stays blocked
        err, txt = self._call_tool(access, sid, 17, "read_file", {"path": "/t3-worktrees/repo-a/wt.txt"})
        self.assertFalse(err, msg=txt)
        self.assertIn("hello from worktree", txt)
        err, txt = self._call_tool(access, sid, 18, "read_file", {"path": "/t3-worktrees/../userdata/secret.json"})
        self.assertTrue(err)

        # Path confinement rejections
        for rid, tool, args in [
            (20, "read_file", {"path": r"C:\Windows\win.ini"}),
            (21, "read_file", {"path": "../home/state/passphrase"}),
            (22, "list_files", {"path": ".."}),
            (23, "write_file", {"path": r"..\evil.txt", "content": "x"}),
            (24, "search", {"pattern": "test", "path": ".."}),
            (25, "run_command", {"command": "echo hi", "cwd": r"C:\Windows"}),
            (26, "submit_answer", {"project": "..", "question_id": "q1", "answer": "x"}),
        ]:
            err, txt = self._call_tool(access, sid, rid, tool, args)
            self.assertTrue(err, msg=f"{tool}({args}) should fail")

        # Sandboxed run_command: workspace access, host isolation, cwd, and network blocked
        err, txt = self._call_tool(access, sid, 40, "run_command",
                                   {"command": "cd & echo ok-sb & type hello.txt"})
        self.assertFalse(err)
        self.assertIn("[exit code 0]", txt)
        self.assertIn("ok-sb", txt)
        self.assertIn("hello from workspace", txt)
        self.assertIn(str(self.ws), txt)

        err, txt = self._call_tool(access, sid, 41, "run_command",
                                   {"command": f'type "{self.state / "passphrase"}"'})
        self.assertFalse(err)
        self.assertIn("[exit code 1]", txt)
        self.assertNotIn(self.passphrase, txt)

        err, txt = self._call_tool(access, sid, 42, "run_command",
                                   {"command": "type new.txt", "cwd": "/workspace/sub"})
        self.assertFalse(err)
        self.assertIn("ALPHA", txt)

        # Inbox MCP tools end-to-end
        inbox.ensure_state(self.ws)
        inbox.write_question(self.ws, "q1", "Initial?")
        inbox.write_state(self.ws, {"next": 2, "delivered": ["q1"], "session": inbox.new_session(5)})

        err, txt = self._call_tool(access, sid, 50, "submit_answer",
                                   {"project": "/workspace", "question_id": "q1", "answer": "Done 1"})
        self.assertFalse(err)
        self.assertEqual(inbox.read_answer(self.ws, "q1"), "Done 1\n")

        # Empty answer rejected
        err, txt = self._call_tool(access, sid, 54, "submit_answer",
                                   {"project": "/workspace", "question_id": "q1", "answer": "   "})
        self.assertTrue(err)

    def test_search_brace_globs_single_file_and_skips(self) -> None:
        from agy_gemini.mcp import server

        (self.ws / "a.ts").write_text("// see line:12:note\nconst needleToken = 1;\nconst after = 1;\n", encoding="utf-8")
        (self.ws / "b.tsx").write_text("export const needleToken = 2;\n", encoding="utf-8")
        (self.ws / "c.py").write_text("needleToken = 3\n", encoding="utf-8")
        (self.ws / "tsconfig.tsbuildinfo").write_text('{"needleToken": true}\n', encoding="utf-8")
        turbo = self.ws / ".turbo"
        turbo.mkdir()
        (turbo / "cache.ts").write_text("needleToken\n", encoding="utf-8")

        with mock.patch.object(server, "FULL", True), \
             mock.patch.object(server, "ROOT", "/"), \
             mock.patch.object(server, "allowed", return_value=True):
            # Python fallback
            with mock.patch.object(server, "_find_rg", return_value=None):
                res = server.search("needleToken", path=str(self.ws), file_glob="*.{ts,tsx}")
                self.assertIn("a.ts", res)
                self.assertIn("b.tsx", res)
                self.assertNotIn("c.py", res)
                self.assertNotIn("tsbuildinfo", res)
                self.assertNotIn(".turbo", res)

                single = server.search("needleToken", path=str(self.ws / "c.py"))
                self.assertIn("c.py", single)
                self.assertIn("needleToken = 3", single)

                all_res = server.search("needleToken", path=str(self.ws))
                self.assertNotIn("tsbuildinfo", all_res)
                self.assertNotIn(".turbo", all_res)

            # Real ripgrep backend (if installed)
            if server._find_rg():
                rg_res = server.search("needleToken", path=str(self.ws), file_glob="*.{ts,tsx}")
                self.assertIn("a.ts", rg_res)
                self.assertIn("b.tsx", rg_res)
                self.assertNotIn("c.py", rg_res)
                self.assertNotIn("tsbuildinfo", rg_res)
                self.assertNotIn(".turbo", rg_res)

                rg_single = server.search("needleToken", path=str(self.ws / "c.py"))
                self.assertIn("c.py", rg_single)
                self.assertIn("needleToken = 3", rg_single)

                rg_ctx = server.search("needleToken", path=str(self.ws / "a.ts"), context=1)
                self.assertIn("-1-// see line:12:note", rg_ctx)
                self.assertIn(":2: const needleToken = 1;", rg_ctx)
                self.assertIn("-3-const after = 1;", rg_ctx)

                rg_cap = server.search("needleToken", path=str(self.ws), max_results=2)
                self.assertIn("max_results 2 reached", rg_cap)
                g_py = server.glob("*.py", path=str(self.ws))
                self.assertIn("c.py", g_py)
                self.assertNotIn("a.ts", g_py)

    def test_run_command_forwards_allow_network_to_win_sandbox(self) -> None:
        from agy_gemini.mcp import sandbox as win_sandbox, server

        for allow_net in (False, True):
            with mock.patch.object(server, "FULL", False), \
                 mock.patch.object(server, "ROOT", str(self.ws)), \
                 mock.patch.object(server, "ALLOW_NETWORK", allow_net), \
                 mock.patch.object(win_sandbox, "run", return_value=(0, "ok\n", "", False)) as m_run:
                out = server.run_command("echo ok", cwd=".")
            self.assertIn("exit code 0", out)
            m_run.assert_called_once()
            self.assertEqual(m_run.call_args.kwargs["allow_network"], allow_net)

    def test_result_ok_venv_path_and_interactive_tools(self) -> None:
        from agy_gemini.mcp import server

        self.assertTrue(server._result_ok("run_command", "[exit code 0]\nok"))
        self.assertFalse(server._result_ok("run_command", "[exit code 1]\nfail"))
        self.assertFalse(server._result_ok("run_command", "[killed after 10s timeout]\n"))

        venv_scripts = self.ws / ".venv" / "Scripts"
        venv_scripts.mkdir(parents=True, exist_ok=True)
        env = server._command_env(str(self.ws))
        self.assertTrue(env["PATH"].startswith(str(venv_scripts) + os.pathsep))
        self.assertEqual(env["PYTHONUTF8"], "1")

        # submit_answer writes the answer cleanly; report_progress validates and acknowledges updates
        inbox.ensure_state(self.ws)
        inbox.write_state(self.ws, {"next": 100, "delivered": ["q99"], "session": {"id": "s1", "started": time.time(), "deadline": time.time() + 120}})
        inbox.write_question(self.ws, "q99", "test submit?")
        with mock.patch.object(server, "resolve", return_value=str(self.ws)):
            msg = server.submit_answer(str(self.ws), "q99", "all done")
        self.assertIn("Answer q99 saved", msg)
        self.assertEqual(inbox.read_answer(self.ws, "q99"), "all done\n")
        self.assertEqual(server.report_progress("Investigating tests", str(self.ws)), "Progress update sent.")

        # ask_user degrades cleanly when elicitation.form capability is absent
        with mock.patch.object(server.client_proxy, "resolve_bridge", return_value=None):
            self.assertIn("does not advertise ACP elicitation", server.ask_user("Pick?", ["A", "B"], str(self.ws)))
        # ask_user requires elicitation.form capability and sends mode="form" in elicitation/create
        no_form_bridge = {"sid": "s1", "rpc_url": "http://127.0.0.1:9", "client_capabilities": {"elicitation": {}}}
        with mock.patch.object(server.client_proxy, "resolve_bridge", return_value=no_form_bridge):
            self.assertIn("does not advertise ACP elicitation", server.ask_user("Pick?", ["A", "B"], str(self.ws)))
        form_bridge = {"sid": "s1", "rpc_url": "http://127.0.0.1:9", "client_capabilities": {"elicitation": {"form": {}}}}
        with mock.patch.object(server.client_proxy, "resolve_bridge", return_value=form_bridge), \
             mock.patch.object(server.client_proxy, "call_acp_client", return_value={"action": "accept", "content": {"answer": "A"}}) as m_acp:
            ans = json.loads(server.ask_user("Pick?", ["A", "B"], str(self.ws)))
        self.assertEqual(ans, {"action": "accept", "content": {"answer": "A"}})
        m_acp.assert_called_once()
        self.assertEqual(m_acp.call_args.args[1], "elicitation/create")
        self.assertEqual(m_acp.call_args.args[2]["mode"], "form")
        self.assertEqual(m_acp.call_args.args[2]["sessionId"], "s1")
        self.assertEqual(m_acp.call_args.args[2]["requestedSchema"]["properties"]["answer"]["enum"], ["A", "B"])
        self.assertIn("Published plan (1 step)", server.update_plan([{"content": "Do X", "status": "pending"}], str(self.ws)))

    def test_full_mode_allows_arbitrary_host_paths_and_session_cwd(self) -> None:
        from agy_gemini.mcp import client_proxy, server

        outside = self.tmp / "outside_full.txt"
        outside.write_text("full-access-ok\n", encoding="utf-8")
        with mock.patch.object(server, "FULL", True):
            self.assertTrue(server.allowed(str(outside)))
            txt = server.read_file(str(outside))
        self.assertIn("1|full-access-ok", txt)

        tok = server._current_turn_sid.set("agyg-sid-cwd")
        try:
            with mock.patch.object(server, "FULL", True), \
                 mock.patch.object(client_proxy, "resolve_bridge", return_value={"cwd": str(self.tmp)}):
                resolved = server.resolve("outside_full.txt")
            self.assertEqual(os.path.realpath(resolved), os.path.realpath(str(outside)))
        finally:
            server._current_turn_sid.reset(tok)

    def test_server_call_tool_rejects_cancelled_session(self) -> None:
        from agy_gemini.core import config
        from agy_gemini.mcp import server

        sid = "agyg-cancel-tool1"
        with mock.patch.object(config, "CANCEL_DIR", self.tmp / "cancelled"):
            config.mark_session_cancelled(sid)
            with self.assertRaises(server.ToolError) as ctx:
                asyncio.run(server.mcp.call_tool("read_file", {"path": "README.md", "session_id": sid}))
            self.assertIn("cancelled", str(ctx.exception).lower())

            server.mcp._proxied_routes["fake_proxied"] = ("srv", "fake_proxied", "session_id")
            try:
                with self.assertRaises(server.ToolError) as ctx2:
                    asyncio.run(server.mcp.call_tool("fake_proxied", {"session_id": sid}))
                self.assertIn("cancelled", str(ctx2.exception).lower())
            finally:
                server.mcp._proxied_routes.pop("fake_proxied", None)

    def test_delete_mcp_reuses_session_auth_without_header(self) -> None:
        from agy_gemini.mcp import server

        seen_scopes: list[dict] = []

        async def _fake_inner(scope, receive, send):
            seen_scopes.append(scope)
            headers = [(b"mcp-session-id", b"sess-1234567890")] if scope["method"] == "POST" else []
            await send({"type": "http.response.start", "status": 200, "headers": headers})
            await send({"type": "http.response.body", "body": b""})

        with mock.patch.object(server.mcp, "streamable_http_app", return_value=_fake_inner) as m_app:
            app = server.create_app()
            self.assertEqual(m_app.call_args.kwargs["session_idle_timeout"], 4 * 3600)

        async def _run():
            async def _recv():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def _send(msg):
                pass

            await app({"type": "http", "method": "POST", "path": "/mcp", "headers": [(b"authorization", b"Bearer secret-tok")]}, _recv, _send)
            await app({"type": "http", "method": "DELETE", "path": "/mcp", "headers": [(b"mcp-session-id", b"sess-1234567890")]}, _recv, _send)
            await app({"type": "http", "method": "DELETE", "path": "/mcp", "headers": [(b"mcp-session-id", b"sess-1234567890")]}, _recv, _send)

        asyncio.run(_run())
        del1_headers = {k.lower(): v for k, v in seen_scopes[1]["headers"]}
        del2_headers = {k.lower(): v for k, v in seen_scopes[2]["headers"]}
        self.assertEqual(del1_headers.get(b"authorization"), b"Bearer secret-tok")
        self.assertNotIn(b"authorization", del2_headers)

    def test_request_acp_permission_allow_reject_and_fail_closed(self) -> None:
        from agy_gemini.core import config
        from agy_gemini.mcp import client_proxy, server

        fake_bridge = {"sid": "agyg-perm1", "rpc_url": "http://127.0.0.1:9999", "rpc_token": "tok"}
        with mock.patch.object(server, "_SESSION_ALLOW_ALWAYS", {}), \
             mock.patch.object(config, "require_permission_enabled", return_value=True):
            with mock.patch.object(client_proxy, "resolve_bridge", return_value=fake_bridge):
                with mock.patch.object(
                    client_proxy, "call_acp_client",
                    return_value={"outcome": {"outcome": "selected", "optionId": "allow_once"}},
                ) as mock_rpc:
                    server._request_acp_permission("edit_file", "edit_file foo.py", path=str(self.ws / "foo.py"))
                    self.assertEqual(mock_rpc.call_count, 1)
                    self.assertEqual(mock_rpc.call_args.args[1], "session/request_permission")

                with mock.patch.object(
                    client_proxy, "call_acp_client",
                    return_value={"outcome": {"outcome": "selected", "optionId": "allow_always"}},
                ) as mock_rpc:
                    server._request_acp_permission("run_command", "$ echo hi", cwd=str(self.ws))
                    server._request_acp_permission("run_command", "$ echo hi2", cwd=str(self.ws))
                    self.assertEqual(mock_rpc.call_count, 1)

                for bad_outcome in (
                    {"outcome": {"outcome": "selected", "optionId": "reject_once"}},
                    {"outcome": {"outcome": "cancelled"}},
                ):
                    with mock.patch.object(client_proxy, "call_acp_client", return_value=bad_outcome):
                        with self.assertRaises(PermissionError):
                            server._request_acp_permission("write_file", "write_file bar.py", path=str(self.ws / "bar.py"))

            # Fail closed when no RPC bridge is available, leaving file untouched on disk.
            target = self.ws / "protected.txt"
            target.write_text("original", encoding="utf-8")
            with mock.patch.object(client_proxy, "resolve_bridge", return_value=None), \
                 mock.patch.object(server, "resolve", return_value=str(target)):
                with self.assertRaises(server.ToolError) as ctx:
                    server.write_file(str(target), "tampered", cwd=str(self.ws))
                self.assertIn("PermissionError", str(ctx.exception))
            self.assertEqual(target.read_text(encoding="utf-8"), "original")

    def test_run_popen_streaming_progress_timeout_cap_and_utf8(self) -> None:
        from agy_gemini.mcp import server

        act_file = self.tmp / "stream-activity.jsonl"
        with mock.patch.object(server, "ACTIVITY_LOG", act_file):
            # 1. Live progress emitted while command is still running.
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; print('step1', flush=True); time.sleep(0.4); print('step2', flush=True)"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            )
            with mock.patch.object(server, "_RUN_PROGRESS_INTERVAL_S", 0.05):
                out, status = server._run_popen_streaming(proc, timeout=10, call_id="live1")
            self.assertEqual(status, "exit code 0")
            self.assertIn(b"step1", out)
            self.assertIn(b"step2", out)

            # 2. Timeout kills process tree cleanly.
            proc_to = subprocess.Popen(
                [sys.executable, "-c", "import time; print('start', flush=True); time.sleep(10)"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            )
            with mock.patch.object(server, "_RUN_PROGRESS_INTERVAL_S", 0.05):
                out_to, status_to = server._run_popen_streaming(proc_to, timeout=1, call_id="to1")
            self.assertEqual(status_to, "killed after 1s timeout")
            self.assertIn(b"start", out_to)

            # 3. Buffer cap preserves head + rolling tail, reports omitted bytes, and keeps emitting progress.
            proc_cap = subprocess.Popen(
                [sys.executable, "-c",
                 "import sys, time; sys.stdout.buffer.write(b'HEAD_MARK' + b'x' * 50000); sys.stdout.buffer.flush(); "
                 "time.sleep(0.2); sys.stdout.buffer.write(b'TAIL_MARK'); sys.stdout.buffer.flush(); time.sleep(0.1)"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            )
            with mock.patch.object(server, "_MAX_STREAM_BYTES", 1024), \
                 mock.patch.object(server, "_RUN_PROGRESS_INTERVAL_S", 0.05):
                out_cap, status_cap = server._run_popen_streaming(proc_cap, timeout=10, call_id="cap1")
            self.assertEqual(status_cap, "exit code 0")
            self.assertIn(b"HEAD_MARK", out_cap)
            self.assertIn(b"TAIL_MARK", out_cap)
            self.assertIn(b"bytes omitted", out_cap)

            # 4. Closing stdout early still waits until the remaining deadline and reports timeout accurately.
            proc_eof = subprocess.Popen(
                [sys.executable, "-c",
                 "import os, time; os.close(1); os.close(2); time.sleep(5)"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            )
            _, status_eof = server._run_popen_streaming(proc_eof, timeout=1, call_id="eof1")
            self.assertEqual(status_eof, "killed after 1s timeout")

            # 5. Multi-byte UTF-8 boundary across tail slice does not emit leading replacement char.
            script_utf8 = "import sys, time; sys.stdout.buffer.write(b'a' + ('\u2603' * 3000).encode('utf-8')); sys.stdout.buffer.flush(); time.sleep(0.3)"
            proc_u = subprocess.Popen(
                [sys.executable, "-c", script_utf8],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            )
            with mock.patch.object(server, "_RUN_PROGRESS_INTERVAL_S", 0.05):
                _, status_u = server._run_popen_streaming(proc_u, timeout=10, call_id="utf8_1")
            self.assertEqual(status_u, "exit code 0")

        lines = [json.loads(ln) for ln in act_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        prog_live = [r for r in lines if r.get("phase") == "progress" and r.get("id") == "live1"]
        prog_cap = [r for r in lines if r.get("phase") == "progress" and r.get("id") == "cap1"]
        prog_utf8 = [r for r in lines if r.get("phase") == "progress" and r.get("id") == "utf8_1"]
        self.assertTrue(prog_live and "step1" in prog_live[0]["preview"])
        self.assertTrue(prog_cap and any("TAIL_MARK" in r["preview"] for r in prog_cap))
        self.assertTrue(prog_utf8 and not prog_utf8[-1]["preview"].startswith("\ufffd"))

    def test_capture_write_old_text_preserves_crlf_and_full_diff_cap(self) -> None:
        from agy_gemini.mcp import client_proxy, server

        f = self.ws / "crlf_old.txt"
        body = ("line1\r\n" * 1000) + "FINAL_END_MARKER\r\n"
        f.write_bytes(body.encode("utf-8"))
        with mock.patch.object(server, "resolve", return_value=str(f)):
            captured = server._capture_write_old_text({"path": str(f), "cwd": str(self.ws)})
            self.assertEqual(captured, body)
            extra_ok = server._capture_write_diff_extra({"path": str(f), "cwd": str(self.ws), "content": "new"})
            self.assertEqual(extra_ok["old_text"], body)
            self.assertEqual(extra_ok["new_text"], "new")
            with mock.patch.object(server, "_MAX_DIFF_OLD_BYTES", 100):
                extra_big = server._capture_write_diff_extra({"path": str(f), "cwd": str(self.ws), "content": "new"})
                self.assertTrue(extra_big.get("diff_omitted"))

        # Session cancellation in client terminal RPC must not fall back to local Popen.
        fake_bridge = {"sid": "agyg-term-c", "rpc_url": "http://127.0.0.1:9999", "rpc_token": "tok", "client_capabilities": {"terminal": True}}
        with mock.patch.object(server, "FULL", True), \
             mock.patch.object(server, "resolve", return_value=str(self.ws)), \
             mock.patch.object(server, "_request_acp_permission"), \
             mock.patch.object(client_proxy, "resolve_bridge", return_value=fake_bridge), \
             mock.patch.object(client_proxy, "call_acp_client", side_effect=client_proxy.SessionCancelledError("session cancelled")), \
             mock.patch("subprocess.Popen") as popen_mock:
            with self.assertRaises(server.ToolError) as ctx:
                server.run_command("echo hi", cwd=str(self.ws), use_client_terminal=True)
            self.assertIn("SessionCancelledError", str(ctx.exception))
            popen_mock.assert_not_called()

    def test_permission_delete_kind_cancel_and_terminal_kill(self) -> None:
        from agy_gemini.core import config
        from agy_gemini.mcp import client_proxy, server

        fake_bridge = {"sid": "agyg-perm-c", "rpc_url": "http://127.0.0.1:9999", "rpc_token": "tok", "client_capabilities": {"terminal": True}}

        # 1. delete_file permission uses ACP kind="delete".
        with mock.patch.object(config, "require_permission_enabled", return_value=True), \
             mock.patch.object(client_proxy, "resolve_bridge", return_value=fake_bridge), \
             mock.patch.object(client_proxy, "call_acp_client", return_value={"outcome": {"outcome": "selected", "optionId": "allow_once"}}) as m_rpc:
            server._request_acp_permission("delete_file", "delete_file foo.txt", path=str(self.ws / "foo.txt"), cwd=str(self.ws))
        self.assertEqual(m_rpc.call_args.args[2]["toolCall"]["kind"], "delete")

        # 2. SessionCancelledError propagates cleanly from _request_acp_permission (not swallowed as PermissionError).
        with mock.patch.object(config, "require_permission_enabled", return_value=True), \
             mock.patch.object(client_proxy, "resolve_bridge", return_value=fake_bridge), \
             mock.patch.object(client_proxy, "call_acp_client", side_effect=client_proxy.SessionCancelledError("session cancelled")):
            with self.assertRaises(client_proxy.SessionCancelledError):
                server._request_acp_permission("write_file", "write_file foo.txt", cwd=str(self.ws))

        # 3. Client terminal calls terminal/kill before terminal/release when wait_for_exit is cancelled.
        calls: list[str] = []

        def _term_rpc(br, method, params, **kwargs):
            calls.append(method)
            if method == "terminal/create":
                return {"terminalId": "term-42"}
            if method == "terminal/wait_for_exit":
                raise client_proxy.SessionCancelledError("session cancelled")
            return {}

        with mock.patch.object(server, "FULL", True), \
             mock.patch.object(server, "resolve", return_value=str(self.ws)), \
             mock.patch.object(server, "_request_acp_permission"), \
             mock.patch.object(client_proxy, "resolve_bridge", return_value=fake_bridge), \
             mock.patch.object(client_proxy, "call_acp_client", side_effect=_term_rpc):
            with self.assertRaises(server.ToolError):
                server.run_command("sleep 10", cwd=str(self.ws), use_client_terminal=True)
        self.assertEqual(calls, ["terminal/create", "terminal/wait_for_exit", "terminal/kill", "terminal/release"])

    def test_delete_file_refuses_symlink_without_deleting_target(self) -> None:
        from agy_gemini.core import config
        from agy_gemini.mcp import server

        target = self.ws / "real_target.txt"
        target.write_text("keep me\n", encoding="utf-8")
        link = self.ws / "link_to_target.txt"
        created_real_symlink = False
        try:
            os.symlink(target, link)
            created_real_symlink = True
        except OSError:
            link.write_text("fallback\n", encoding="utf-8")

        try:
            with mock.patch.object(server, "FULL", False), \
                 mock.patch.object(server, "ROOT", str(self.ws)), \
                 mock.patch.object(server, "EXTRA_ROOTS", ()), \
                 mock.patch.object(server, "_request_acp_permission"):
                if created_real_symlink:
                    with self.assertRaisesRegex(server.ToolError, "refusing to delete symlink/junction"):
                        server.delete_file(str(link.name))
                else:
                    real_realpath = os.path.realpath
                    # Simulate a symlink whose realpath resolves to target.
                    with mock.patch.object(config, "is_junction_or_symlink", side_effect=lambda p: Path(p).name == link.name), \
                         mock.patch.object(os.path, "realpath", side_effect=lambda p, **kw: str(target) if Path(p).name == link.name else real_realpath(p, **kw)):
                        with self.assertRaisesRegex(server.ToolError, "refusing to delete symlink/junction"):
                            server.delete_file(str(link.name))
            self.assertTrue(target.exists())
            self.assertEqual(target.read_text(encoding="utf-8"), "keep me\n")
        finally:
            if link.exists() or link.is_symlink():
                link.unlink()
            if target.exists():
                target.unlink()

    def test_direct_loopback_guard_blocks_forwarded_headers_on_usage_and_health(self) -> None:
        from agy_gemini.mcp import server

        class _FakeClient:
            def __init__(self, host: str) -> None:
                self.host = host

        class _FakeReq:
            def __init__(self, host: str, headers: dict[str, str]) -> None:
                self.client = _FakeClient(host)
                self.headers = headers
                self.query_params: dict[str, str] = {}

        fwd_req = _FakeReq("127.0.0.1", {"host": "127.0.0.1:8765", "x-forwarded-for": "203.0.113.9"})
        self.assertFalse(server._is_direct_loopback(fwd_req))
        self.assertEqual(asyncio.run(server.usage_endpoint(fwd_req)).status_code, 403)
        health_fwd = json.loads(asyncio.run(server.health(fwd_req)).body.decode("utf-8"))
        self.assertNotIn("workspace", health_fwd)

        class _MultiHeaders:
            def __init__(self, pairs: list[tuple[str, str]]) -> None:
                self._pairs = pairs

            def items(self):
                return list(self._pairs)

        dup_fwd_req = _FakeReq("127.0.0.1", _MultiHeaders([("host", "127.0.0.1:8765"), ("x-forwarded-for", "203.0.113.9"), ("x-forwarded-for", "")]))
        self.assertFalse(server._is_direct_loopback(dup_fwd_req))
        dup_host_req = _FakeReq("127.0.0.1", _MultiHeaders([("host", "evil.example.com"), ("host", "127.0.0.1:8765")]))
        self.assertFalse(server._is_direct_loopback(dup_host_req))

        direct_req = _FakeReq("127.0.0.1", {"host": "127.0.0.1:8765"})
        self.assertTrue(server._is_direct_loopback(direct_req))
        health_direct = json.loads(asyncio.run(server.health(direct_req)).body.decode("utf-8"))
        self.assertIn("workspace", health_direct)

    def test_oauth_provider_survives_malformed_record_and_checks_refresh_scopes(self) -> None:
        from mcp.server.auth.provider import TokenError
        from agy_gemini.mcp import oauth

        store = self.tmp / "oauth_malformed.json"
        store.write_text(json.dumps({
            "clients": {
                "good-client": {
                    "client_id": "good-client",
                    "redirect_uris": ["https://example.com/cb"],
                    "token_endpoint_auth_method": "none",
                },
                "bad-client": {"not_a_valid_field": 123},
            },
            "access": {
                "good-at": {
                    "token": "good-at",
                    "client_id": "good-client",
                    "scopes": ["workspace"],
                    "expires_at": int(time.time()) + 3600,
                },
                "bad-at": "corrupt",
            },
            "refresh": {
                "good-rt": {
                    "token": "good-rt",
                    "client_id": "good-client",
                    "scopes": ["workspace"],
                    "expires_at": int(time.time()) + 3600,
                },
            },
        }), encoding="utf-8")

        prov = oauth.Provider(store, public_url="https://example.ts.net")
        self.assertIn("good-client", prov.clients)
        self.assertNotIn("bad-client", prov.clients)
        self.assertIn("good-at", prov.access)
        self.assertNotIn("bad-at", prov.access)
        self.assertIn("good-rt", prov.refresh)

        client = prov.clients["good-client"]
        rt = prov.refresh["good-rt"]
        with self.assertRaises(TokenError):
            asyncio.run(prov.exchange_refresh_token(client, rt, ["workspace", "admin"]))
        # Refresh token remains intact after rejected scope escalation
        self.assertIn("good-rt", prov.refresh)
        tok = asyncio.run(prov.exchange_refresh_token(client, rt, ["workspace"]))
        self.assertTrue(tok.access_token)
        # Reusing the same refresh token must fail with invalid_grant
        with self.assertRaises(TokenError):
            asyncio.run(prov.exchange_refresh_token(client, rt, ["workspace"]))
        self.assertNotIn("good-rt", prov.refresh)


if __name__ == "__main__":
    unittest.main()
