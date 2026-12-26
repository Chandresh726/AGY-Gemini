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
        self.failed_file = self.cache_dir / "delete-failed.json"
        self._patches = [
            mock.patch.object(config, "CONFIG", self.tmp / "config.env"),
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(config, "CACHE_DIR", self.cache_dir),
            mock.patch.object(config, "SESS_DIR", self.sess_dir),
            mock.patch.object(config, "ACTIVE_DIR", self.active_dir),
            mock.patch.object(config, "DELETE_QUEUE_FILE", self.queue_file),
            mock.patch.object(config, "DELETE_FAILED_FILE", self.failed_file),
            mock.patch.object(chats.chrome, "cdp_up", return_value=False),
            mock.patch.object(chats.chrome, "verification_active", return_value=False),
            mock.patch.object(config, "auto_delete_delay", return_value=0.0),
        ]
        for p in self._patches:
            p.start()
        for key in (
            "AGY_GEMINI_AUTO_DELETE_CHATS",
            "AGY_GEMINI_AUTO_DELETE_MAX_TABS",
            "AGY_GEMINI_AUTO_DELETE_MAX_ITEMS",
            "AGY_GEMINI_AUTO_DELETE_DELAY",
        ):
            os.environ.pop(key, None)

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

    def test_enqueue_stale_sessions_preserves_mtime_and_prunes_only_stale_empty(self) -> None:
        old_fp = self._write_session(
            "agyg-ancient",
            chat="https://gemini.google.com/app/1111222233334444",
            age_hours=200.0,
        )
        fresh_empty = self._write_session("agyg-fresh-empty", chat=None, age_hours=0.0)
        orig_mtime = old_fp.stat().st_mtime
        res = chats.enqueue_stale_sessions(ttl_hours=24.0)
        self.assertEqual(res["queued"], 1)
        self.assertAlmostEqual(old_fp.stat().st_mtime, orig_mtime, delta=1.0)
        # Stale session that still owns a chat must be kept.
        old_with_chat = self._write_session(
            "agyg-old-chat",
            chat="https://gemini.google.com/app/5555666677778888",
            age_hours=200.0,
        )
        # Because mtime was preserved (> 7 days), prune_empty_sessions removes only the stale chatless file.
        self.assertEqual(chats.prune_empty_sessions(max_age_days=7.0), 1)
        self.assertFalse(old_fp.exists())
        self.assertTrue(old_with_chat.exists())
        self.assertTrue(fresh_empty.exists())

    def test_drain_dead_letters_after_max_attempts_and_cli_retry(self) -> None:
        url = "https://gemini.google.com/app/dddddddddddddddd"
        chats.enqueue_chat(url, account="user@example.com", reason="ttl")
        with mock.patch.object(chats, "delete_chat_in_browser", return_value=(False, "menu_not_found")):
            for _ in range(chats._MAX_ATTEMPTS):
                summary = chats.drain_delete_queue(max_items=10)
        self.assertEqual(summary["dropped"], 1)
        self.assertEqual(chats.pending_count(), 0)
        failed = chats.read_failed()
        self.assertIn("dddddddddddddddd", failed)
        self.assertEqual(failed["dddddddddddddddd"]["last_error"], "menu_not_found")
        self.assertEqual(failed["dddddddddddddddd"]["attempts"], chats._MAX_ATTEMPTS)

        # CLI status and retry --no-drain move it back to the queue cleanly.
        self.assertEqual(commands.cmd_chats(["status"]), 0)
        self.assertEqual(commands.cmd_chats(["retry", "--no-drain"]), 0)
        self.assertEqual(chats.failed_count(), 0)
        q = chats.read_queue()
        self.assertIn("dddddddddddddddd", q)
        self.assertEqual(q["dddddddddddddddd"]["attempts"], 0)

    def test_bridge_drain_delete_queue_logs_items_and_summary(self) -> None:
        import io
        from agy_gemini.runtime import bridge

        chats.enqueue_chat("https://gemini.google.com/app/eeeeeeeeeeeeeeee", reason="ttl")
        buf = io.StringIO()
        with mock.patch.object(chats, "delete_chat_in_browser", return_value=(True, "deleted")), \
             mock.patch.object(runner, "prune_idle_browser", return_value=True), \
             mock.patch("sys.stderr", buf):
            rc = bridge._main(["--drain-delete-queue", "--max-items", "5"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("delete eeeeeeeeeeeeeeee: ok (deleted)", out)
        self.assertIn("drain summary: deleted=1 already_gone=0 failed=0 dropped=0 remaining=0 yielded=0", out)

    def test_post_turn_housekeeping_sweeps_stale_even_when_busy(self) -> None:
        s = runner.Session(id="agyg-hk", cwd=str(self.tmp))
        with mock.patch.object(runner, "prune_idle_browser", return_value=False), \
             mock.patch.object(chats, "enqueue_stale_sessions") as mock_sweep, \
             mock.patch.object(chats, "spawn_drain_background") as mock_spawn:
            asyncio.run(runner._post_turn_housekeeping(s, cancelled=False, account=None))
        mock_sweep.assert_called_once()
        mock_spawn.assert_not_called()

    def test_run_enqueues_leaked_new_chat_on_failure_and_cancel(self) -> None:
        class _FakeStream:
            def __init__(self, lines: list[bytes]) -> None:
                self._lines = list(lines)

            async def readline(self) -> bytes:
                return self._lines.pop(0) if self._lines else b""

            async def read(self) -> bytes:
                return b""

        class _FakeStdin:
            def write(self, _data: bytes) -> None:
                pass

            async def drain(self) -> None:
                pass

            def close(self) -> None:
                pass

        class _FakeProc:
            def __init__(self, url: str, rc: int) -> None:
                self.pid = 999999
                self.returncode = None
                self.stdin = _FakeStdin()
                self.stdout = _FakeStream([])
                self.stderr = _FakeStream([
                    b"[agy-gemini 10:00:00] chat account: user@example.com\n",
                    f"[agy-gemini 10:00:01] q1: chat: {url}\n".encode("utf-8"),
                ])
                self._rc = rc

            async def wait(self) -> int:
                self.returncode = self._rc
                return self._rc

        class _NullSink(runner.Sink):
            async def progress(self, line: str) -> None:
                pass

            async def answer(self, text: str, chat: str | None) -> None:
                pass

            async def failed(self, code: int, hint: str, tail: list[str], out: str) -> None:
                pass

        # 1. Non-zero exit on a brand-new chat enqueues it with reason="failed".
        s_fail = runner.Session(id="agyg-fail1", cwd=str(self.tmp))
        proc_fail = _FakeProc("https://gemini.google.com/app/f111111111111111", rc=1)
        with mock.patch("asyncio.create_subprocess_exec", return_value=proc_fail), \
             mock.patch.object(runner, "tail_activity", new=mock.AsyncMock()), \
             mock.patch.object(runner, "close_tab"):
            asyncio.run(runner._run(
                s_fail, ["fake"], 0, "hi", "0", _NullSink(),
                persistent_chat=True, resume=None,
            ))
        q = chats.read_queue()
        self.assertIn("f111111111111111", q)
        self.assertEqual(q["f111111111111111"]["reason"], "failed")
        self.assertEqual(q["f111111111111111"]["account"], "user@example.com")

        # 2. Cancelled brand-new persistent chat is preserved for in-thread steer (not enqueued),
        # while a cancelled non-persistent chat IS enqueued with reason="cancelled".
        s_cancel = runner.Session(id="agyg-cancel1", cwd=str(self.tmp))
        proc_cancel = _FakeProc("https://gemini.google.com/app/f222222222222222", rc=1)

        async def _cancel_wait() -> int:
            s_cancel.cancelled = True
            proc_cancel.returncode = 1
            return 1

        proc_cancel.wait = _cancel_wait  # type: ignore[method-assign]
        with mock.patch("asyncio.create_subprocess_exec", return_value=proc_cancel), \
             mock.patch.object(runner, "tail_activity", new=mock.AsyncMock()), \
             mock.patch.object(runner, "close_tab"):
            status, *_ = asyncio.run(runner._run(
                s_cancel, ["fake"], 0, "hi", "0", _NullSink(),
                persistent_chat=True, resume=None,
            ))
        self.assertEqual(status, "cancelled")
        self.assertEqual(s_cancel.chat, "https://gemini.google.com/app/f222222222222222")
        self.assertNotIn("f222222222222222", chats.read_queue())

        s_cancel_np = runner.Session(id="agyg-cancel2", cwd=str(self.tmp))
        proc_cancel_np = _FakeProc("https://gemini.google.com/app/f222222222222223", rc=1)

        async def _cancel_wait_np() -> int:
            s_cancel_np.cancelled = True
            proc_cancel_np.returncode = 1
            return 1

        proc_cancel_np.wait = _cancel_wait_np  # type: ignore[method-assign]
        with mock.patch("asyncio.create_subprocess_exec", return_value=proc_cancel_np), \
             mock.patch.object(runner, "tail_activity", new=mock.AsyncMock()), \
             mock.patch.object(runner, "close_tab"):
            status_np, *_ = asyncio.run(runner._run(
                s_cancel_np, ["fake"], 0, "hi", "0", _NullSink(),
                persistent_chat=False, resume=None,
            ))
        self.assertEqual(status_np, "cancelled")
        q = chats.read_queue()
        self.assertIn("f222222222222223", q)
        self.assertEqual(q["f222222222222223"]["reason"], "cancelled")

        # 3. Windowed reuse (non-resume with existing saved chat) failing before creating a new chat must NOT enqueue it.
        s_win = runner.Session(id="agyg-win1", cwd=str(self.tmp), chat="https://gemini.google.com/app/f333333333333333")
        proc_win = _FakeProc("https://gemini.google.com/app/f333333333333333", rc=8)
        proc_win.stderr = _FakeStream([b"[agy-gemini 10:00:00] error: MCP server unreachable\n"])
        with mock.patch("asyncio.create_subprocess_exec", return_value=proc_win), \
             mock.patch.object(runner, "tail_activity", new=mock.AsyncMock()), \
             mock.patch.object(runner, "close_tab"):
            asyncio.run(runner._run(
                s_win, ["fake"], 0, "hi", "10", _NullSink(),
                persistent_chat=False, resume=None,
            ))
        self.assertNotIn("f333333333333333", chats.read_queue())

        # 4. Stale-session sweep skips an expired session whose turn.lock is held.
        s_locked = runner.Session(id="agyg-locked1", cwd=str(self.tmp), chat="https://gemini.google.com/app/f444444444444444")
        s_locked.save()
        fp_locked = config.SESS_DIR / "agyg-locked1.json"
        old = time.time() - 48 * 3600
        os.utime(fp_locked, (old, old))
        with config.file_lock(config.SESS_DIR / "agyg-locked1.turn.lock", blocking=False):
            stats = chats.enqueue_stale_sessions(ttl_hours=24.0)
        self.assertEqual(stats["queued"], 0)
        self.assertGreaterEqual(stats["skipped_active"], 1)
        self.assertNotIn("f444444444444444", chats.read_queue())

    def test_can_auto_drain_tab_gate_and_verification_backoff(self) -> None:
        # 1. Tab gate blocks auto-drain when non-warm Gemini tabs exceed max_tabs (default 2).
        pages_busy = [
            {"id": "t1", "url": "https://gemini.google.com/app/1111111111111111"},
            {"id": "t2", "url": "https://gemini.google.com/app/2222222222222222"},
            {"id": "t3", "url": "https://gemini.google.com/app/3333333333333333"},
            {"id": "tw", "url": "https://gemini.google.com/app"},
        ]
        warm_state = {"target_id": "tw", "busy": False, "pid": 0, "account": ""}
        with mock.patch.object(chats.chrome, "cdp_up", return_value=True), \
             mock.patch.object(chats.chrome, "cdp_pages", return_value=pages_busy), \
             mock.patch.object(chats.chrome, "read_warm_state", return_value=warm_state), \
             mock.patch.object(config, "auto_delete_max_tabs", return_value=2):
            self.assertEqual(chats.chrome.open_gemini_tab_count(exclude_warm=True), 3)
            self.assertFalse(chats.can_auto_drain())

        # 2. Idle warm tab is excluded, so 2 real chat tabs + 1 idle warm tab passes the <= 2 gate.
        pages_ok = [
            {"id": "t1", "url": "https://gemini.google.com/app/1111111111111111"},
            {"id": "t2", "url": "https://gemini.google.com/app/2222222222222222"},
            {"id": "tw", "url": "https://gemini.google.com/app"},
        ]
        with mock.patch.object(chats.chrome, "cdp_up", return_value=True), \
             mock.patch.object(chats.chrome, "cdp_pages", return_value=pages_ok), \
             mock.patch.object(chats.chrome, "read_warm_state", return_value=warm_state), \
             mock.patch.object(config, "auto_delete_max_tabs", return_value=2):
            self.assertEqual(chats.chrome.open_gemini_tab_count(exclude_warm=True), 2)
            self.assertTrue(chats.can_auto_drain())

        # 3. drain_delete_queue yields when tab gate is exceeded unless force=True.
        chats.enqueue_chat("https://gemini.google.com/app/aaaaaaaaaaaaaaaa", reason="ttl")
        with mock.patch.object(chats, "can_auto_drain", return_value=False), \
             mock.patch.object(chats, "delete_chat_in_browser") as mock_del:
            res = chats.drain_delete_queue(max_items=5, force=False)
        self.assertEqual(res["yielded"], 1)
        self.assertEqual(res["deleted"], 0)
        mock_del.assert_not_called()

        # 4. verification_required aborts cleanly without incrementing attempts or dead-lettering.
        with mock.patch.object(chats, "delete_chat_in_browser", return_value=(False, "verification_required")):
            res_v = chats.drain_delete_queue(max_items=5)
        self.assertEqual(res_v["yielded"], 1)
        self.assertEqual(res_v["failed"], 0)
        self.assertEqual(res_v["dropped"], 0)
        self.assertEqual(chats.read_queue()["aaaaaaaaaaaaaaaa"]["attempts"], 0)

    def test_drain_delete_queue_respects_default_batch_cap_and_inter_item_delay(self) -> None:
        for i in range(7):
            chats.enqueue_chat(f"https://gemini.google.com/app/{i:016x}", reason="ttl")
        sleeps: list[float] = []
        with mock.patch.object(chats, "delete_chat_in_browser", return_value=(True, "deleted")), \
             mock.patch.object(chats, "_sleep_interruptible", side_effect=lambda s, **kw: (sleeps.append(s), True)[1]):
            summary = chats.drain_delete_queue(delay=10.0)
        # Default AGY_GEMINI_AUTO_DELETE_MAX_ITEMS is 5, leaving 2 remaining and sleeping 4 times between items.
        self.assertEqual(summary["deleted"], 5)
        self.assertEqual(summary["remaining"], 2)
        self.assertEqual(sleeps, [10.0, 10.0, 10.0, 10.0])

        # force=True bypasses can_auto_drain() gate.
        with mock.patch.object(chats, "can_auto_drain", return_value=False), \
             mock.patch.object(chats, "delete_chat_in_browser", return_value=(True, "deleted")):
            forced = chats.drain_delete_queue(max_items=2, force=True, delay=0.0)
        self.assertEqual(forced["deleted"], 2)
        self.assertEqual(forced["yielded"], 0)
        self.assertEqual(forced["remaining"], 0)

        # _sleep_interruptible aborts early when abort_fn flips to True.
        checks = iter([False, True])
        with mock.patch.object(chats.time, "sleep", return_value=None):
            self.assertFalse(chats._sleep_interruptible(5.0, abort_fn=lambda: next(checks)))


if __name__ == "__main__":
    unittest.main()
