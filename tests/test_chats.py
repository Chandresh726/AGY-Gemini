"""Unit tests for Gemini web UI chat cleanup queue, triggers, and CLI."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
from agy_gemini.cli import commands
from agy_gemini.core import config
from agy_gemini.runtime import acp, chats, runner


class TestChatsCleanup(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.cache_dir = self.tmp / "cache"
        self.sess_dir = self.cache_dir / "sessions"
        self.active_dir = self.cache_dir / "active"
        self.sess_dir.mkdir(parents=True, exist_ok=True)
        self.active_dir.mkdir(parents=True, exist_ok=True)
        self.queue_file = self.cache_dir / "delete-queue.json"
        self._patches = [
            mock.patch.object(config, "CACHE_DIR", self.cache_dir),
            mock.patch.object(config, "SESS_DIR", self.sess_dir),
            mock.patch.object(config, "ACTIVE_DIR", self.active_dir),
            mock.patch.object(config, "DELETE_QUEUE_FILE", self.queue_file),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._td.cleanup()

    def _write_session(self, sid: str, *, chat: str | None = None, prior: list[str] | None = None,
                       account: str = "user@example.com", age_hours: float = 0.0) -> Path:
        fp = self.sess_dir / f"{sid}.json"
        fp.write_text(json.dumps({
            "cwd": str(self.tmp),
            "model": "auto",
            "started": True,
            "chat": chat,
            "chat_account": account,
            "qids": ["q1"],
            "chat_turns": 1,
            "prior_chats": list(prior or []),
            "title": "",
        }), encoding="utf-8")
        if age_hours > 0:
            ts = time.time() - (age_hours * 3600.0)
            os.utime(fp, (ts, ts))
        return fp

    def test_enqueue_deduplicates_and_validates_urls(self) -> None:
        url = "https://gemini.google.com/app/abcdef0123456789?authuser=user@example.com"
        self.assertTrue(chats.enqueue_chat(url, account="user@example.com", reason="rollover"))
        self.assertFalse(chats.enqueue_chat(url, account="user@example.com", reason="rollover"))
        self.assertFalse(chats.enqueue_chat("https://gemini.google.com/app", reason="invalid"))
        self.assertFalse(chats.enqueue_chat("https://example.com/not-gemini", reason="invalid"))

        q = chats.read_queue()
        self.assertEqual(list(q.keys()), ["abcdef0123456789"])
        self.assertEqual(q["abcdef0123456789"]["url"], "https://gemini.google.com/app/abcdef0123456789")
        self.assertEqual(q["abcdef0123456789"]["account"], "user@example.com")

    def test_enqueue_stale_sessions_respects_ttl_and_active_runs(self) -> None:
        old_fp = self._write_session(
            "agyg-old",
            chat="https://gemini.google.com/app/1111111111111111",
            prior=["https://gemini.google.com/app/2222222222222222"],
            age_hours=30.0,
        )
        fresh_fp = self._write_session(
            "agyg-fresh",
            chat="https://gemini.google.com/app/3333333333333333",
            prior=["https://gemini.google.com/app/4444444444444444"],
            age_hours=1.0,
        )
        active_fp = self._write_session(
            "agyg-active",
            chat="https://gemini.google.com/app/5555555555555555",
            age_hours=48.0,
        )
        (self.active_dir / f"{os.getpid()}-agyg-active").write_text(str(self.tmp), encoding="utf-8")

        res = chats.enqueue_stale_sessions(ttl_hours=24.0)
        self.assertEqual(res["sessions_scanned"], 3)
        self.assertEqual(res["skipped_active"], 1)
        self.assertEqual(res["queued"], 3)  # old chat + old prior + fresh prior

        q = chats.read_queue()
        self.assertEqual(set(q.keys()), {"1111111111111111", "2222222222222222", "4444444444444444"})

        # Expired session's chat & prior_chats are cleared; fresh session keeps active chat; active untouched.
        old_data = json.loads(old_fp.read_text(encoding="utf-8"))
        self.assertIsNone(old_data["chat"])
        self.assertEqual(old_data["prior_chats"], [])

        fresh_data = json.loads(fresh_fp.read_text(encoding="utf-8"))
        self.assertEqual(fresh_data["chat"], "https://gemini.google.com/app/3333333333333333")
        self.assertEqual(fresh_data["prior_chats"], [])

        active_data = json.loads(active_fp.read_text(encoding="utf-8"))
        self.assertEqual(active_data["chat"], "https://gemini.google.com/app/5555555555555555")

    def test_drain_delete_queue_handles_success_retries_and_active_yield(self) -> None:
        chats.enqueue_chat("https://gemini.google.com/app/aaaaaaaaaaaaaaaa", reason="manual")
        chats.enqueue_chat("https://gemini.google.com/app/bbbbbbbbbbbbbbbb", reason="manual")
        chats.enqueue_chat("https://gemini.google.com/app/cccccccccccccccc", reason="manual")

        results = {
            "https://gemini.google.com/app/aaaaaaaaaaaaaaaa": (True, "deleted"),
            "https://gemini.google.com/app/bbbbbbbbbbbbbbbb": (True, "already_gone"),
            "https://gemini.google.com/app/cccccccccccccccc": (False, "menu_not_found"),
        }
        with mock.patch.object(chats, "delete_chat_in_browser", side_effect=lambda url, **kw: results[url]):
            summary = chats.drain_delete_queue(max_items=10)
        self.assertEqual(summary["deleted"], 1)
        self.assertEqual(summary["already_gone"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["remaining"], 1)
        self.assertEqual(chats.read_queue()["cccccccccccccccc"]["attempts"], 1)

        # Yields immediately when a live turn is active.
        (self.active_dir / f"{os.getpid()}-agyg-live").write_text(str(self.tmp), encoding="utf-8")
        with mock.patch.object(chats, "delete_chat_in_browser") as mock_del:
            yielded = chats.drain_delete_queue(max_items=10)
        self.assertEqual(yielded["yielded"], 1)
        mock_del.assert_not_called()

    def test_acp_session_delete_enqueues_chats_and_spawns_drainer(self) -> None:
        self._write_session(
            "agyg-delme",
            chat="https://gemini.google.com/app/9999999999999999",
            prior=["https://gemini.google.com/app/8888888888888888"],
        )
        sent: list[dict] = []

        async def fake_send(msg: dict) -> None:
            sent.append(msg)

        with mock.patch.object(acp, "send", side_effect=fake_send), \
             mock.patch.object(chats, "spawn_drain_background", return_value=True) as mock_spawn:
            asyncio.run(acp.handle({"id": 42, "method": "session/delete", "params": {"sessionId": "agyg-delme"}}))

        self.assertFalse((self.sess_dir / "agyg-delme.json").exists())
        q = chats.read_queue()
        self.assertEqual(set(q.keys()), {"9999999999999999", "8888888888888888"})
        mock_spawn.assert_called_once()

    def test_runner_archive_chat_enqueues_rollover_chat(self) -> None:
        s = runner.Session(id="agyg-roll", cwd=str(self.tmp), chat_account="user@example.com")
        runner._archive_chat(s, "https://gemini.google.com/app/7777777777777777")
        q = chats.read_queue()
        self.assertIn("7777777777777777", q)
        self.assertEqual(q["7777777777777777"]["reason"], "rollover")

    def test_cmd_chats_clean_all_no_drain(self) -> None:
        self._write_session("agyg-c1", chat="https://gemini.google.com/app/1234567890abcdef")
        rc = commands.cmd_chats(["clean", "--all", "--no-drain"])
        self.assertEqual(rc, 0)
        self.assertEqual(chats.pending_count(), 1)
        self.assertEqual(commands.cmd_chats(["status"]), 0)

    def test_spawn_drain_background_dedups_when_lock_held_and_logs_stderr(self) -> None:
        chats.enqueue_chat("https://gemini.google.com/app/1234567890abcdef")
        lock_path = self.cache_dir / "delete-drain.lock"
        with config.file_lock(lock_path, blocking=False), \
             mock.patch.object(chats.winplat, "popen_detached") as mock_popen:
            self.assertFalse(chats.spawn_drain_background(max_items=10))
            mock_popen.assert_not_called()

        with mock.patch.object(chats.winplat, "popen_detached") as mock_popen:
            self.assertTrue(chats.spawn_drain_background(max_items=10))
            mock_popen.assert_called_once()
            argv = mock_popen.call_args.args[0]
            self.assertIn("--drain-delete-queue", argv)
            self.assertIn("10", argv)
            self.assertIsInstance(mock_popen.call_args.kwargs["stderr"], int)


if __name__ == "__main__":
    unittest.main()
