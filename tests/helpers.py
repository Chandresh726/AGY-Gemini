"""Shared test doubles, fixtures, and constants for the AGY-Gemini test suite."""

from __future__ import annotations

import copy
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from agy_gemini.runtime import runner

FAKE_BRIDGE: list[str] = [sys.executable, str(Path(__file__).with_name("fake_bridge.py"))]

SAMPLE_USAGE_TEXT = """\
Usage limits
PRO

Your plan's limits determine how much you can use Gemini over time. Advanced models and features can take up more usage. Learn more

Updated just now

Current usage
info
32% used
Resets at 9:38 pm
Weekly limit
Resets on 26 Dec at 2:38 pm
15% used
Get 5x more usage with AI Ultra
₹6,500/month
Upgrade
Usage settings
Extra usage
Off
arrow_forward_ios
"""

SAMPLE_ACCOUNTS_CATALOG: dict[str, dict[str, Any]] = {
    "user@example.com": {
        "task_mode": True,
        "task_mode_ids": ["helium", "neon"],
        "thinking_levels": [
            {"value": "low", "name": "Low", "description": "Fast and efficient"},
            {"value": "medium", "name": "Medium", "description": "Balanced depth"},
            {"value": "high", "name": "High", "description": "Extra thorough"},
            {"value": "extra_high", "name": "Extra High", "description": "Max"},
        ],
        "modes_catalog": [
            {"id": "auto", "label": "Auto", "model_name": "", "display_name": "Auto", "locked": False},
            {"id": "fast", "label": "Everyday help", "model_name": "Helium", "display_name": "Helium (Everyday help)", "locked": False},
            {"id": "deep", "label": "Deeper analysis", "model_name": "Neon", "display_name": "Neon (Deeper analysis)", "locked": False},
            {"id": "code", "label": "Code and complex work", "model_name": "Carbon", "display_name": "Carbon (Code and complex work)", "locked": True, "has_lock": True},
        ],
    }
}


def sample_accounts_catalog() -> dict[str, dict[str, Any]]:
    """Return a mutable deep copy of SAMPLE_ACCOUNTS_CATALOG."""
    return copy.deepcopy(SAMPLE_ACCOUNTS_CATALOG)


class RecordingSink(runner.Sink):
    def __init__(self) -> None:
        self.progress_lines: list[str] = []
        self.starts: list[dict[str, Any]] = []
        self.ends: list[dict[str, Any]] = []
        self.answers: list[tuple[str, str | None]] = []
        self.failures: list[tuple[int, str, list[str], str]] = []
        self.usage_events: list[Any] = []

    async def progress(self, line: str) -> None:
        self.progress_lines.append(line)

    async def tool_start(self, rec: dict[str, Any]) -> None:
        self.starts.append(rec)

    async def tool_end(self, rec: dict[str, Any]) -> None:
        self.ends.append(rec)

    async def answer(self, text: str, chat: str | None) -> None:
        self.answers.append((text, chat))

    async def failed(self, code: int, hint: str, stderr_tail: list[str], partial: str) -> None:
        self.failures.append((code, hint, stderr_tail, partial))

    async def usage_update(self, pressure: Any) -> None:
        self.usage_events.append(pressure)


class NullSink(runner.Sink):
    async def progress(self, line: str) -> None:
        pass

    async def answer(self, text: str, chat: str | None) -> None:
        pass

    async def failed(self, code: int, hint: str, stderr_tail: list[str], partial: str) -> None:
        pass


class FakeStdin:
    def __init__(self, captured: list[str] | None = None) -> None:
        self.buf = bytearray()
        self._captured = captured

    def write(self, data: bytes) -> None:
        self.buf.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        if self._captured is not None:
            self._captured.append(self.buf.decode("utf-8"))


class FakeStream:
    def __init__(self, lines: list[bytes] | None = None, read_data: bytes = b"") -> None:
        self._lines = list(lines or [])
        self._read_data = read_data

    async def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""

    async def read(self) -> bytes:
        return self._read_data


class FakeProc:
    def __init__(
        self,
        *,
        pid: int = 999999,
        rc: int = 0,
        stdout: bytes = b"",
        stderr_lines: list[bytes] | None = None,
        stdin_captured: list[str] | None = None,
        on_wait: Callable[[], None] | None = None,
    ) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.stdin = FakeStdin(stdin_captured)
        self.stdout = FakeStream(read_data=stdout)
        self.stderr = FakeStream(lines=stderr_lines)
        self._rc = rc
        self._on_wait = on_wait

    async def wait(self) -> int:
        if self._on_wait is not None:
            self._on_wait()
        self.returncode = self._rc
        return self._rc


def make_fake_send() -> tuple[list[dict[str, Any]], Callable[[dict[str, Any]], Awaitable[None]]]:
    sent: list[dict[str, Any]] = []

    async def fake_send(msg: dict[str, Any]) -> None:
        sent.append(msg)

    return sent, fake_send
