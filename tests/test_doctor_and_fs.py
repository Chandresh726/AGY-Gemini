"""Unit tests for agy_gemini.cli.doctor and agy_gemini.mcp.fs_tools."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests  # noqa: F401
from agy_gemini.browser import chrome
from agy_gemini.cli import commands
from agy_gemini.cli import doctor as doctor_mod
from agy_gemini.core import config
from agy_gemini.mcp import fs_tools
from agy_gemini.runtime import bridge


def _walk_dir(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in fs_tools.SKIP_DIRS]
        yield dirpath, dirnames, filenames


class DoctorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.state_dir = self.tmp_root / "state"
        self.state_dir.mkdir()
        (self.state_dir / "passphrase").write_text("secret-pass\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _base_settings(self, **overrides):
        base = {
            "PORT": "8791",
            "PUBLIC_URL": "https://my-host.ts.net",
            "ACCESS": "full",
            "WORKSPACE": str(self.tmp_root),
            "STATE_DIR": str(self.state_dir),
        }
        base.update(overrides)
        return base

    def _run_with_mocks(
        self,
        *,
        settings=None,
        server_info=None,
        http_get=None,
        tailscale=None,
        binary="C:/Chrome/chrome.exe",
        cdp=(True, "Chrome/130"),
        signed_in="user@example.com",
        live=False,
        probe_result=None,
        probe_exc=None,
        env_browser="",
    ):
        st = settings or self._base_settings()
        if http_get is None:
            http_get = (200, json.dumps({"ok": True, "app": "agy-gemini"}))
        s_info = server_info or {
            "pid": 1234,
            "pid_alive": True,
            "log": str(self.tmp_root / "server.log"),
            "health": {"ok": True, "mode": "full", "workspace": "/", "network": False},
        }
        ts = tailscale or {
            "exe": "C:/Tailscale/tailscale.exe",
            "backend": "Running",
            "dns_name": "my-host.ts.net",
            "funnel_on": True,
            "funnel_ports": [8791],
        }
        probe_kwargs = {"side_effect": probe_exc} if probe_exc else {"return_value": probe_result or {"account": "user@example.com", "modes": {"neon": True}, "task_mode": True, "connector": "AGY-Gemini"}}

        with (
            patch.dict(os.environ, {"AGY_GEMINI_BROWSER": env_browser}, clear=False),
            patch.object(config, "server_settings", return_value=st),
            patch.object(commands, "server_info", return_value=s_info),
            patch.object(config, "http_get", return_value=http_get),
            patch.object(commands, "tailscale_status", return_value=ts),
            patch.object(chrome, "browser_binary", return_value=binary),
            patch.object(chrome, "cdp_version", return_value=cdp),
            patch.object(chrome, "profile_dir", return_value=self.tmp_root / "profile"),
            patch.object(bridge, "detect_signed_in_account", return_value=signed_in),
            patch.object(bridge, "probe_account", **probe_kwargs),
            patch.object(bridge, "remember_plan") as remember_mock,
            patch.object(commands, "self_command", return_value="agy-gemini"),
        ):
            results = doctor_mod.run_checks(live=live)
            return {r.name: r for r in results}, remember_mock

    def test_result_formatting(self) -> None:
        self.assertTrue(doctor_mod.Result("A", True, "good").line().startswith("[ok]  "))
        self.assertTrue(doctor_mod.Result("B", None, "meh").line().startswith("[warn]"))
        self.assertTrue(doctor_mod.Result("C", False, "bad").line().startswith("[FAIL]"))
        self.assertEqual(doctor_mod.Result("A", True, "good").as_dict(), {"name": "A", "ok": True, "detail": "good"})

    def test_run_checks_all_pass_and_live_probe(self) -> None:
        by_name, remember_mock = self._run_with_mocks(live=True)
        self.assertTrue(all(r.ok is True for r in by_name.values()), [r.line() for r in by_name.values()])
        self.assertIn("Live Gemini probe", by_name)
        remember_mock.assert_called_once_with("user@example.com", True)

    def test_run_checks_failure_and_warning_branches(self) -> None:
        # Missing sandbox workspace, server pid alive without health, wrong remote app,
        # Tailscale missing, browser missing (configured), passphrase missing, CDP down, live probe fails
        (self.state_dir / "passphrase").unlink()
        by_name, _ = self._run_with_mocks(
            settings=self._base_settings(ACCESS="sandbox", WORKSPACE=str(self.tmp_root / "missing-ws")),
            server_info={"pid": 999, "pid_alive": True, "log": "s.log", "health": None},
            http_get=(200, json.dumps({"ok": True, "app": "other-app"})),
            tailscale={"exe": "", "backend": "", "dns_name": "", "funnel_ports": []},
            binary=None,
            cdp=(False, ""),
            env_browser="C:/missing/chrome.exe",
            live=True,
            probe_exc=RuntimeError("cdp offline"),
        )
        self.assertIs(by_name["Settings"].ok, False)
        self.assertIs(by_name["MCP server"].ok, False)
        self.assertIn("does not answer", by_name["MCP server"].detail)
        self.assertIs(by_name["Public URL"].ok, False)
        self.assertIn("not from AGY-Gemini", by_name["Public URL"].detail)
        self.assertIs(by_name["Tailscale"].ok, False)
        self.assertIs(by_name["Browser"].ok, False)
        self.assertIn("configured browser", by_name["Browser"].detail)
        self.assertIs(by_name["Passphrase"].ok, False)
        self.assertIs(by_name["Google sign-in"].ok, None)
        self.assertIs(by_name["Live Gemini probe"].ok, False)

    def test_run_checks_local_url_and_funnel_warnings(self) -> None:
        by_name, _ = self._run_with_mocks(
            settings=self._base_settings(PUBLIC_URL="http://127.0.0.1:8791"),
            server_info={"pid": None, "pid_alive": False, "log": "s.log", "health": None},
            tailscale={"exe": "ts.exe", "backend": "Stopped", "dns_name": "", "funnel_ports": [9999]},
            binary=None,
            cdp=(False, ""),
        )
        self.assertIs(by_name["MCP server"].ok, False)
        self.assertIn("not running", by_name["MCP server"].detail)
        self.assertIs(by_name["Public URL"].ok, False)
        self.assertIn("local only", by_name["Public URL"].detail)
        self.assertIs(by_name["Tailscale"].ok, None)
        self.assertIs(by_name["Funnel"].ok, None)
        self.assertIn("no Funnel mapping", by_name["Funnel"].detail)
        self.assertIn("no Chrome/Edge", by_name["Browser"].detail)

    def test_doctor_cli_json_and_text_exit_codes(self) -> None:
        ok_results = [doctor_mod.Result("A", True, "ok"), doctor_mod.Result("B", None, "warn")]
        fail_results = [doctor_mod.Result("A", False, "bad")]

        buf = io.StringIO()
        with patch.object(doctor_mod, "run_checks", return_value=ok_results), contextlib.redirect_stdout(buf):
            rc = doctor_mod.main(["--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual((payload["passed"], payload["failed"], payload["warnings"]), (1, 0, 1))

        buf2 = io.StringIO()
        with patch.object(doctor_mod, "run_checks", return_value=fail_results), contextlib.redirect_stdout(buf2):
            rc2 = doctor_mod.main([])
        self.assertEqual(rc2, 1)
        self.assertIn("[FAIL] A: bad", buf2.getvalue())


class FsToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_apply_edit_text_exact_crlf_indent_ambiguous_and_replace_all(self) -> None:
        # Empty old_string
        with self.assertRaises(ValueError):
            fs_tools.apply_edit_text("abc", "", "x")

        # Exact single match
        out, n = fs_tools.apply_edit_text("hello world\n", "world", "gemini")
        self.assertEqual((out, n), ("hello gemini\n", 1))

        # Ambiguous match without replace_all -> ValueError; with replace_all -> replaces all
        with self.assertRaises(ValueError):
            fs_tools.apply_edit_text("a b a\n", "a", "z")
        out_all, n_all = fs_tools.apply_edit_text("a b a\n", "a", "z", replace_all=True)
        self.assertEqual((out_all, n_all), ("z b z\n", 2))

        # CRLF preservation when old_string uses LF
        crlf_src = "line1\r\nline2\r\nline3\r\n"
        out_crlf, n_crlf = fs_tools.apply_edit_text(crlf_src, "line1\nline2", "L1\nL2")
        self.assertEqual((out_crlf, n_crlf), ("L1\r\nL2\r\nline3\r\n", 1))

        # Indent-tolerant single match preserves file indentation
        indented = "def f():\n    x = 1\n    y = 2\n    return x + y\n"
        out_ind, n_ind = fs_tools.apply_edit_text(indented, "x = 1\ny = 2", "x = 10\ny = 20")
        self.assertEqual(n_ind, 1)
        self.assertEqual(out_ind, "def f():\n    x = 10\n    y = 20\n    return x + y\n")

        # Ambiguous indent-tolerant match -> ValueError
        dup_ind = "    foo()\n  foo()\n"
        with self.assertRaises(ValueError):
            fs_tools.apply_edit_text(dup_ind, "foo()", "bar()")

        # Missing text includes closest line hint
        with self.assertRaises(ValueError) as not_found:
            fs_tools.apply_edit_text("alpha = 1\nbeta_value = 2\n", "beta_value = 99", "x")
        self.assertIn("closest line(s): 2", str(not_found.exception))

    def test_expand_brace_globs(self) -> None:
        self.assertEqual(fs_tools.expand_brace_globs(""), ["*"])
        self.assertEqual(fs_tools.expand_brace_globs("*.py"), ["*.py"])
        self.assertEqual(fs_tools.expand_brace_globs("*.{py, ts}"), ["*.py", "*.ts"])
        self.assertEqual(
            fs_tools.expand_brace_globs("{a,b}/*.{js,ts}"),
            ["a/*.js", "a/*.ts", "b/*.js", "b/*.ts"],
        )

    def test_search_python_modes_context_cap_and_globs(self) -> None:
        (self.root / "a.py").write_text("zero\nhit one\ntwo\nthree\nfour\nhit two\nend\n", encoding="utf-8")
        (self.root / "b.txt").write_text("hit in txt\n", encoding="utf-8")
        (self.root / "bundle.min.js").write_text("hit in minified\n", encoding="utf-8")
        base = str(self.root)

        # Content mode with context lines & file_glob
        res = fs_tools.search_python(
            base, base, re.compile(r"hit \w+"), "*.py", "content", 1, 50,
            full=False, allowed_fn=lambda _: True, walker_fn=_walk_dir,
        )
        self.assertIn("a.py-1- zero", res)
        self.assertIn("a.py:2: hit one", res)
        self.assertIn("--", res)
        self.assertIn("a.py:6: hit two", res)
        self.assertNotIn("b.txt", res)

        # Count mode & SKIP_FILE_GLOBS skips *.min.js
        res_cnt = fs_tools.search_python(
            base, base, re.compile(r"hit"), "*", "count", 0, 50,
            full=False, allowed_fn=lambda _: True, walker_fn=_walk_dir,
        )
        self.assertIn("a.py:2", res_cnt)
        self.assertIn("b.txt:1", res_cnt)
        self.assertNotIn("bundle.min.js", res_cnt)

        # Files mode + max_results cap
        res_cap = fs_tools.search_python(
            base, base, re.compile(r"hit"), "*", "files", 0, 1,
            full=False, allowed_fn=lambda _: True, walker_fn=_walk_dir,
        )
        self.assertIn("... (max_results 1 reached)", res_cap)

        # No matches
        res_none = fs_tools.search_python(
            base, base, re.compile(r"nonexistent_xyz"), "*", "content", 0, 10,
            full=False, allowed_fn=lambda _: True, walker_fn=_walk_dir,
        )
        self.assertEqual(res_none, "No matches")

    def test_glob_python_nested_skip_dirs_and_cap(self) -> None:
        (self.root / "top.py").write_text("1", encoding="utf-8")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "nested.py").write_text("2", encoding="utf-8")
        (self.root / "sub" / "note.md").write_text("3", encoding="utf-8")
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "ignored.py").write_text("4", encoding="utf-8")
        base = str(self.root)

        res = fs_tools.glob_python(
            base, base, ["**/*.py"], 50,
            full=False, allowed_fn=lambda _: True, walker_fn=_walk_dir,
        )
        lines = set(res.splitlines())
        self.assertEqual(lines, {"top.py", "sub/nested.py"})

        # Cap enforcement
        res_cap = fs_tools.glob_python(
            base, base, ["**/*.py"], 1,
            full=False, allowed_fn=lambda _: True, walker_fn=_walk_dir,
        )
        self.assertIn("... (max_results 1 reached)", res_cap)

        # No matches
        res_none = fs_tools.glob_python(
            base, base, ["*.rs"], 10,
            full=False, allowed_fn=lambda _: True, walker_fn=_walk_dir,
        )
        self.assertEqual(res_none, "No matches")


if __name__ == "__main__":
    unittest.main()
