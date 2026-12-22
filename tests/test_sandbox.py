"""Tests for agy_gemini.win_sandbox (Windows AppContainer isolation)."""

from __future__ import annotations

import base64
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
from agy_gemini.mcp import sandbox as win_sandbox


def _ps_encoded(script: str) -> str:
    enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return f"powershell.exe -NoProfile -NonInteractive -EncodedCommand {enc}"


@unittest.skipUnless(os.name == "nt", "AppContainer sandbox is Windows-only")
class TestWinSandbox(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="agyg-sb-"))
        self.ws = self.root / "ws"
        self.sub = self.ws / "sub"
        self.outside = self.root / "outside"
        self.sub.mkdir(parents=True)
        self.outside.mkdir(parents=True)
        (self.ws / "hello.txt").write_text("hello from sandbox", encoding="utf-8")
        (self.outside / "secret.txt").write_text("top-secret", encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_workspace_read_write_and_host_isolation(self) -> None:
        code, out, err, timed_out = win_sandbox.run(
            "type hello.txt & echo written>out.txt",
            str(self.ws),
            timeout=20,
            allow_network=False,
            grant_root=str(self.ws),
        )
        self.assertFalse(timed_out)
        self.assertEqual(code, 0, msg=err)
        self.assertIn("hello from sandbox", out)
        self.assertEqual((self.ws / "out.txt").read_text(encoding="utf-8").strip(), "written")

        secret = self.outside / "secret.txt"
        code2, out2, err2, _ = win_sandbox.run(
            f'type "{secret}"',
            str(self.ws),
            timeout=20,
            allow_network=False,
            grant_root=str(self.ws),
        )
        self.assertNotEqual(code2, 0)
        self.assertNotIn("top-secret", out2)

    def test_subdir_inherits_grant_without_redundant_icacls(self) -> None:
        with mock.patch.object(win_sandbox, "grant_modify", wraps=win_sandbox.grant_modify) as gm:
            code, out, err, timed_out = win_sandbox.run(
                "echo sub-ok",
                str(self.sub),
                timeout=20,
                allow_network=False,
                grant_root=str(self.ws),
            )
        self.assertFalse(timed_out)
        self.assertEqual(code, 0, msg=err)
        self.assertIn("sub-ok", out)
        called_paths = [os.path.normcase(os.path.realpath(c.args[0])) for c in gm.call_args_list]
        self.assertIn(os.path.normcase(os.path.realpath(str(self.ws))), called_paths)
        self.assertNotIn(os.path.normcase(os.path.realpath(str(self.sub))), called_paths)

    def test_sandbox_temp_dir_is_writable(self) -> None:
        # Windows redirects %TEMP% to Packages\<container>\AC\Temp; direct File.Delete avoids del metadata ACL error.
        code, out, err, timed_out = win_sandbox.run(
            r'echo sb-temp>"%TEMP%\agyg_sb_tmp.txt" & type "%TEMP%\agyg_sb_tmp.txt" & '
            r'powershell.exe -NoProfile -NonInteractive -Command "[IO.File]::Delete(\"$env:TEMP\agyg_sb_tmp.txt\")"',
            str(self.ws),
            timeout=20,
            allow_network=False,
            grant_root=str(self.ws),
        )
        self.assertFalse(timed_out)
        self.assertEqual(code, 0, msg=err)
        self.assertIn("sb-temp", out)

    def test_network_blocked_by_default_and_allowed_when_enabled(self) -> None:
        script = r'''
$PSModuleAutoLoadingPreference = 'None'
$ErrorActionPreference = 'Stop'
try {
  $c = [Net.Sockets.TcpClient]::new()
  $iar = $c.BeginConnect([Net.IPAddress]::Parse('1.1.1.1'), 80, $null, $null)
  if ($iar.AsyncWaitHandle.WaitOne(4000)) {
    $c.EndConnect($iar)
    [Console]::WriteLine('CONNECTED')
  } else {
    [Console]::WriteLine('TIMEOUT-BLOCKED')
  }
  $c.Close()
} catch {
  [Console]::WriteLine('BLOCKED: ' + $_.Exception.Message)
}
'''
        cmd = _ps_encoded(script)
        code_no, out_no, err_no, to_no = win_sandbox.run(
            cmd, str(self.ws), timeout=45, allow_network=False, grant_root=str(self.ws)
        )
        self.assertFalse(to_no, msg=f"out={out_no!r} err={err_no!r}")
        self.assertEqual(code_no, 0, msg=err_no)
        self.assertIn("BLOCKED", out_no)
        self.assertNotIn("CONNECTED", out_no)

        if not os.environ.get("AGY_GEMINI_TEST_NETWORK"):
            return
        code_yes, out_yes, err_yes, to_yes = win_sandbox.run(
            cmd, str(self.ws), timeout=45, allow_network=True, grant_root=str(self.ws)
        )
        self.assertFalse(to_yes, msg=f"out={out_yes!r} err={err_yes!r}")
        self.assertEqual(code_yes, 0, msg=err_yes)
        self.assertIn("CONNECTED", out_yes)

    def test_quoted_commands_preserved(self) -> None:
        code, out, err, timed_out = win_sandbox.run(
            'powershell.exe -NoProfile -NonInteractive -Command "[Console]::WriteLine(\'12345\')"',
            str(self.ws),
            timeout=20,
            allow_network=False,
            grant_root=str(self.ws),
        )
        self.assertFalse(timed_out)
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(out.strip(), "12345")

        code2, out2, err2, _ = win_sandbox.run(
            'type "hello.txt" | findstr /i "sandbox"',
            str(self.ws),
            timeout=20,
            allow_network=False,
            grant_root=str(self.ws),
        )
        self.assertEqual(code2, 0, msg=err2)
        self.assertIn("hello from sandbox", out2)

    def test_timeout_terminates_command(self) -> None:
        code, out, err, timed_out = win_sandbox.run(
            "powershell.exe -NoProfile -NonInteractive -Command \"Start-Sleep -Seconds 20\"",
            str(self.ws),
            timeout=2.0,
            allow_network=False,
            grant_root=str(self.ws),
        )
        self.assertTrue(timed_out, msg=f"code={code} out={out!r} err={err!r}")

    def test_sandbox_env_excludes_private_profile_path_entries(self) -> None:
        fake_path = os.pathsep.join([
            r"C:\Windows\System32",
            r"C:\Users\someone\AppData\Local\secret\bin",
            r"C:\Program Files\Example",
        ])
        with mock.patch.dict(os.environ, {"PATH": fake_path, "ProgramFiles": r"C:\Program Files"}):
            env = win_sandbox.sandbox_env(str(self.ws))
        self.assertNotIn("secret\\bin", env["PATH"])
        self.assertIn(r"C:\Program Files\Example", env["PATH"])
        self.assertEqual(env["USERPROFILE"], str(self.ws))

    def test_extra_rx_allows_read_and_denies_write(self) -> None:
        rx_dir = self.root / "ro_tools"
        rx_dir.mkdir()
        (rx_dir / "tool.cmd").write_text("@echo rx-tool-ok\r\n", encoding="utf-8")
        code, out, err, timed_out = win_sandbox.run(
            'tool.cmd & echo bad>"' + str(rx_dir / "nope.txt") + '"',
            str(self.ws),
            timeout=20,
            allow_network=False,
            grant_root=str(self.ws),
            extra_rx=[str(rx_dir)],
        )
        self.assertFalse(timed_out)
        self.assertIn("rx-tool-ok", out)
        self.assertFalse((rx_dir / "nope.txt").exists())
        self.assertNotEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
