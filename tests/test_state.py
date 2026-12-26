"""Unit tests for agy_gemini.core.state locking and runtime markers."""

from __future__ import annotations

import tests  # noqa: F401

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_gemini.core import config, state


class SafeMarkerNameTests(unittest.TestCase):
    def test_safe_marker_name_sanitizes_and_bounds(self) -> None:
        self.assertEqual(state._safe_marker_name("  sess/123:abc  "), "sess_123_abc")
        self.assertEqual(state._safe_marker_name("..--valid.name--.."), "valid.name")
        self.assertEqual(state._safe_marker_name("///...---"), "")
        self.assertEqual(state._safe_marker_name(""), "")
        self.assertEqual(len(state._safe_marker_name("a" * 200)), 120)


class FileLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.lock_path = Path(self._tmp.name) / "sub" / "test.lock"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_file_lock_nonblocking_and_timeout(self) -> None:
        with state.file_lock(self.lock_path):
            with self.assertRaises(BlockingIOError):
                with state.file_lock(self.lock_path, blocking=False):
                    pass

            with self.assertRaises(TimeoutError):
                with state.file_lock(self.lock_path, blocking=True, timeout=0.06):
                    pass

        # Released cleanly after context exits
        with state.file_lock(self.lock_path, blocking=False):
            pass

    def test_file_lock_mutual_exclusion_across_threads(self) -> None:
        events: list[str] = []
        entered = threading.Event()

        def worker() -> None:
            entered.wait(timeout=2.0)
            with state.file_lock(self.lock_path, blocking=True, timeout=2.0):
                events.append("worker_acquired")

        t = threading.Thread(target=worker)
        t.start()
        with state.file_lock(self.lock_path):
            events.append("main_acquired")
            entered.set()
            time.sleep(0.04)
            events.append("main_releasing")
        t.join(timeout=2.0)
        self.assertEqual(events, ["main_acquired", "main_releasing", "worker_acquired"])

    def test_file_lock_releases_on_exception(self) -> None:
        with self.assertRaises(RuntimeError):
            with state.file_lock(self.lock_path):
                raise RuntimeError("boom")

        with state.file_lock(self.lock_path, blocking=False):
            pass


class RuntimeMarkersTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.active_dir = root / "active"
        self.tabs_dir = root / "active-tabs"
        self.cancel_dir = root / "cancelled"
        self.active_dir.mkdir()
        self.tabs_dir.mkdir()
        self.cancel_dir.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_active_session_ids_filters_dead_and_malformed(self) -> None:
        live_pid = os.getpid()
        dead_pid = 99999991
        (self.active_dir / f"{live_pid}-sess-live").write_text("", encoding="utf-8")
        (self.active_dir / f"{dead_pid}-sess-dead").write_text("", encoding="utf-8")
        (self.active_dir / "notapid-sess-bad").write_text("", encoding="utf-8")
        (self.active_dir / f"{live_pid}-").write_text("", encoding="utf-8")

        with (
            patch.object(config, "ACTIVE_DIR", self.active_dir),
            patch.object(state, "pid_alive", side_effect=lambda p: p == live_pid),
        ):
            self.assertEqual(state.active_session_ids(), {"sess-live"})

    def test_active_tab_registration_and_dead_pid_pruning(self) -> None:
        live_pid = os.getpid()
        dead_pid = 99999992

        with (
            patch.object(config, "ACTIVE_TABS_DIR", self.tabs_dir),
            patch.object(state, "pid_alive", side_effect=lambda p: p == live_pid),
        ):
            # Empty inputs are no-ops
            state.register_active_tab("", "T0")
            state.register_active_tab("run-empty", "   ")
            self.assertEqual(state.active_tab_for_run(""), "")

            state.register_active_tab("run/1", "TARGET-1")
            state.register_active_tab("run/2", "TARGET-2")
            self.assertEqual(state.active_tab_for_run("run/1"), "TARGET-1")

            # Seed dead-PID and malformed marker files
            dead_file = self.tabs_dir / "dead_run"
            dead_file.write_text(f"{dead_pid}:TARGET-DEAD\n", encoding="utf-8")
            bad_file = self.tabs_dir / "bad_run"
            bad_file.write_text("not-a-pid:TARGET-BAD\n", encoding="utf-8")

            targets = state.active_tab_targets(exclude_run_key="run/1")
            self.assertEqual(targets, {"TARGET-2"})
            # Dead and malformed marker files must be pruned
            self.assertFalse(dead_file.exists())
            self.assertFalse(bad_file.exists())

            state.unregister_active_tab("run/1")
            self.assertEqual(state.active_tab_for_run("run/1"), "")

    def test_cancel_markers_and_ttl_expiration(self) -> None:
        with patch.object(config, "CANCEL_DIR", self.cancel_dir):
            self.assertIsNone(state.cancel_marker_path("///"))
            self.assertFalse(state.is_session_cancelled("///"))

            state.mark_session_cancelled("sid-1")
            self.assertTrue(state.is_session_cancelled("sid-1"))

            state.clear_session_cancelled("sid-1")
            self.assertFalse(state.is_session_cancelled("sid-1"))

            # Expired marker is pruned and returns False
            marker = state.cancel_marker_path("sid-old")
            assert marker is not None
            marker.write_text(f"{time.time() - 5000:.3f}\n", encoding="utf-8")
            self.assertFalse(state.is_session_cancelled("sid-old", ttl_s=60.0))
            self.assertFalse(marker.exists())

            # Corrupt marker returns False
            corrupt = state.cancel_marker_path("sid-bad")
            assert corrupt is not None
            corrupt.write_text("not-a-float\n", encoding="utf-8")
            self.assertFalse(state.is_session_cancelled("sid-bad"))


if __name__ == "__main__":
    unittest.main()
