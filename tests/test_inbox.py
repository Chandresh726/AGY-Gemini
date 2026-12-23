"""Tests for agy_gemini.inbox."""

from __future__ import annotations

import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
from agy_gemini.runtime import inbox


class TestInbox(unittest.TestCase):
    def setUp(self) -> None:
        self.project = Path(tempfile.mkdtemp(prefix="agyg-inbox-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.project, ignore_errors=True)

    def _open_session(self, window_minutes: float = 5, delivered: list[str] | None = None) -> dict:
        inbox.ensure_state(self.project)
        sess = inbox.new_session(window_minutes)
        st = {"next": 2, "delivered": delivered or ["q1"], "session": sess}
        inbox.write_state(self.project, st)
        return st

    def test_question_and_answer_lifecycle(self) -> None:
        self._open_session(delivered=["q1"])
        inbox.write_question(self.project, "q1", "What is 2+2?")
        self.assertEqual(inbox.read_question(self.project, "q1"), "What is 2+2?")
        self.assertEqual(inbox.question_ids(self.project), [1])

        msg = inbox.submit_answer(self.project, "q1", "Four")
        self.assertIn("q1", msg)
        self.assertTrue(inbox.answer_exists(self.project, "q1"))
        self.assertEqual(inbox.read_answer(self.project, "q1"), "Four\n")

        inbox.remove_question(self.project, "q1")
        self.assertIsNone(inbox.read_question(self.project, "q1"))

    def test_submit_answer_validations(self) -> None:
        with self.assertRaises(ValueError):
            inbox.submit_answer(self.project / "missing", "q1", "hi")
        with self.assertRaises(ValueError):
            inbox.submit_answer(self.project, "bad", "hi")
        with self.assertRaises(ValueError):
            inbox.submit_answer(self.project, "q1", "hi")

        self._open_session(delivered=["q1"])
        inbox.write_question(self.project, "q1", "Q1")
        with self.assertRaises(ValueError):
            inbox.submit_answer(self.project, "q2", "missing q2")
        with self.assertRaises(ValueError):
            inbox.submit_answer(self.project, "q1", "")
        with self.assertRaises(ValueError):
            inbox.submit_answer(self.project, "q1", "   \n\t  ")

    def test_submit_answer_updates_heartbeat_inside_deadline_margin(self) -> None:
        inbox.ensure_state(self.project)
        now = time.time()
        st = {
            "next": 2,
            "delivered": ["q1"],
            "session": {"id": "abc12345", "started": now - 60, "deadline": now + 20, "heartbeat": 0},
        }
        inbox.write_state(self.project, st)
        inbox.write_question(self.project, "q1", "Late answer?")
        inbox.submit_answer(self.project, "q1", "Yes")
        updated = inbox.read_state(self.project)
        self.assertGreater(updated["session"]["heartbeat"], now - 1)

    def test_per_qid_sessions_heartbeat_independently(self) -> None:
        inbox.ensure_state(self.project)
        now = time.time()
        st = {
            "next": 3,
            "delivered": ["q1", "q2"],
            "sessions": {
                "q1": {"id": "s1", "started": now - 10, "deadline": now + 120, "heartbeat": 0, "chat": "u1"},
                "q2": {"id": "s2", "started": now - 10, "deadline": now + 120, "heartbeat": 0, "chat": "u2"},
            },
        }
        inbox.write_state(self.project, st)
        inbox.write_question(self.project, "q1", "Q1")
        inbox.touch_heartbeat(self.project, "s1", qid="q1")
        after = inbox.read_state(self.project)
        self.assertGreater(after["sessions"]["q1"]["heartbeat"], now - 1)
        self.assertEqual(after["sessions"]["q2"]["heartbeat"], 0)
        self.assertEqual(after["sessions"]["q2"]["chat"], "u2")

    def test_prune_state_caps_delivered_and_sessions(self) -> None:
        st = {
            "delivered": [f"q{i}" for i in range(1, 81)],
            "sessions": {f"q{i}": {"id": f"s{i}"} for i in range(1, 81)},
        }
        inbox.prune_state(st, max_entries=50)
        self.assertEqual(len(st["delivered"]), 50)
        self.assertEqual(st["delivered"][0], "q31")
        self.assertEqual(st["delivered"][-1], "q80")
        self.assertEqual(len(st["sessions"]), 50)
        self.assertNotIn("q30", st["sessions"])
        self.assertIn("q31", st["sessions"])
        self.assertIn("q80", st["sessions"])

    def test_read_answer_returns_none_on_permission_error(self) -> None:
        self._open_session(delivered=["q1"])
        inbox.write_question(self.project, "q1", "Q1")
        inbox.submit_answer(self.project, "q1", "Done")
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("WinError 5")):
            self.assertIsNone(inbox.read_answer(self.project, "q1"))


if __name__ == "__main__":
    unittest.main()
