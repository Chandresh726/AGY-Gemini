"""Tests for agy_gemini.cli, agy_gemini.commands (non-destructive), and agy_gemini.doctor."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout

import tests  # noqa: F401
from agy_gemini import VERSION, cli
from agy_gemini.cli import doctor, setup
from agy_gemini.core import config


class TestCLIDoctor(unittest.TestCase):
    def test_cli_help_version_and_unknown_command(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["--help"])
        self.assertEqual(rc, 0)
        self.assertIn("AGY-Gemini", buf.getvalue())
        self.assertIn("agy-gemini setup", buf.getvalue())

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["version"])
        self.assertEqual(rc, 0)
        self.assertIn(VERSION, buf.getvalue())

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["help", "config"])
        self.assertEqual(rc, 0)
        self.assertIn("config", buf.getvalue().lower())

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(["definitely-not-a-command"])
        self.assertNotEqual(rc, 0)
        self.assertIn("unknown", (out.getvalue() + err.getvalue()).lower())

    def test_config_set_get_unset_and_snippets(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["config", "set", "AGY_GEMINI_MODEL", "deep"])
        self.assertEqual(rc, 0)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["config", "get", "AGY_GEMINI_MODEL"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "deep")

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["config", "unset", "AGY_GEMINI_MODEL"])
        self.assertEqual(rc, 0)
        self.assertNotIn("AGY_GEMINI_MODEL", config.read_env_file(config.CONFIG))

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["config", "t3"])
        self.assertEqual(rc, 0)
        self.assertIn("agy-gemini", buf.getvalue())

        buf_acp = io.StringIO()
        with redirect_stdout(buf_acp):
            rc = cli.main(["config", "acp"])
        self.assertEqual(rc, 0)
        self.assertIn('"acp"', buf_acp.getvalue())

        buf_tools = io.StringIO()
        with redirect_stdout(buf_tools):
            rc = cli.main(["server", "tools", "--json"])
        self.assertEqual(rc, 0)
        tdata = json.loads(buf_tools.getvalue())
        self.assertIn("read_file", tdata["native"])
        self.assertIn("report_progress", tdata["native"])
        self.assertGreaterEqual(tdata["total"], len(tdata["native"]))

    def test_doctor_json_returns_structured_checks(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest import mock

        from agy_gemini.browser import chrome as browser
        from agy_gemini.cli import commands

        with tempfile.TemporaryDirectory(prefix="agyg-doc-") as td:
            state_dir = Path(td)
            (state_dir / "passphrase").write_text("secret-pass\n", encoding="utf-8")
            settings = {
                "PORT": 8791,
                "PUBLIC_URL": "http://127.0.0.1:8791",
                "ACCESS": "full",
                "WORKSPACE": td,
                "STATE_DIR": td,
            }
            healthy_srv = {
                "health": {"ok": True, "app": "agy-gemini", "mode": "full", "workspace": "/", "network": True},
                "pid": 1234,
                "pid_alive": True,
                "log": str(state_dir / "server.log"),
            }
            dead_srv = {"health": None, "pid": None, "pid_alive": False, "log": str(state_dir / "server.log")}

            with mock.patch.object(config, "server_settings", return_value=settings), \
                 mock.patch.object(commands, "tailscale_status", return_value={"exe": None, "funnel": ""}), \
                 mock.patch.object(browser, "browser_binary", return_value="C:/chrome.exe"), \
                 mock.patch.object(browser, "cdp_version", return_value=(False, "")):
                buf_ok = io.StringIO()
                with mock.patch.object(commands, "server_info", return_value=healthy_srv), redirect_stdout(buf_ok):
                    rc_ok = doctor.doctor(live=False, as_json=True)
                self.assertEqual(rc_ok, 0)
                data_ok = json.loads(buf_ok.getvalue())
                self.assertEqual(data_ok["failed"], 0)
                self.assertGreater(len(data_ok["results"]), 0)
                for item in data_ok["results"]:
                    self.assertIn("name", item)
                    self.assertIn("ok", item)
                    self.assertIn("detail", item)

                buf_fail = io.StringIO()
                with mock.patch.object(commands, "server_info", return_value=dead_srv), redirect_stdout(buf_fail):
                    rc_fail = doctor.doctor(live=False, as_json=True)
                self.assertEqual(rc_fail, 1)
                data_fail = json.loads(buf_fail.getvalue())
                self.assertGreaterEqual(data_fail["failed"], 1)

    def test_config_list_reports_config_env_source_accurately(self) -> None:
        import os
        from unittest import mock

        buf = io.StringIO()
        with mock.patch.object(config, "read_env_file", return_value={"AGY_GEMINI_MODEL": "deep"}), \
             mock.patch.dict(os.environ, {"AGY_GEMINI_MODEL": "deep"}, clear=False), \
             redirect_stdout(buf):
            rc = cli.main(["config", "list"])
        self.assertEqual(rc, 0)
        self.assertIn("AGY_GEMINI_MODEL=deep  (config.env)", buf.getvalue())

        buf2 = io.StringIO()
        with mock.patch.object(config, "read_env_file", return_value={"AGY_GEMINI_MODEL": "deep"}), \
             mock.patch.dict(os.environ, {"AGY_GEMINI_MODEL": "fast"}, clear=False), \
             redirect_stdout(buf2):
            rc2 = cli.main(["config", "list"])
        self.assertEqual(rc2, 0)
        self.assertIn("AGY_GEMINI_MODEL=fast  (env)", buf2.getvalue())

    def test_setup_status_json_and_non_tty_guard(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = setup.main(["--status", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertIn("steps", data)
        self.assertEqual([s["name"] for s in data["steps"]], [n for n, _ in setup.STEPS])

        err = io.StringIO()
        with redirect_stderr(err):
            rc2 = setup.main(["--json"])
        self.assertEqual(rc2, 2)


if __name__ == "__main__":
    unittest.main()
