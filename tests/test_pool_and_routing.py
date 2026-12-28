"""Unit tests for Phase 3: load balancer, union catalog, session affinity, and failover."""

from __future__ import annotations

import asyncio
import datetime
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
from agy_gemini.browser import usage
from agy_gemini.core import accounts, config
from agy_gemini.runtime import activity, commands, pool, runner
from agy_gemini.runtime.acp import config_sync


class _CaptureSink(runner.Sink):
    def __init__(self) -> None:
        self.progress_lines: list[str] = []
        self.answers: list[tuple[str, str | None]] = []
        self.failures: list[tuple[int, str]] = []

    async def progress(self, line: str) -> None:
        self.progress_lines.append(line)

    async def answer(self, text: str, chat: str | None) -> None:
        self.answers.append((text, chat))

    async def failed(self, code: int, hint: str, stderr_tail: list[str], partial: str) -> None:
        self.failures.append((code, hint))


class PoolAndRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.cache = self.root / "cache"
        self.home = self.root / "home"
        self.sess_dir = self.state / "sessions"
        self.active_dir = self.state / "active"
        for d in (self.state, self.cache, self.home, self.sess_dir, self.active_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.patches = [
            mock.patch.object(config, "HOME", self.home),
            mock.patch.object(config, "STATE_DIR", self.state),
            mock.patch.object(config, "CACHE_DIR", self.cache),
            mock.patch.object(config, "SESS_DIR", self.sess_dir),
            mock.patch.object(config, "ACTIVE_DIR", self.active_dir),
            mock.patch.object(config, "ACTIVE_TABS_DIR", self.state / "active-tabs"),
            mock.patch.object(config, "ACCOUNTS_REGISTRY", self.state / "accounts.json"),
            mock.patch.object(config, "ACCOUNT_CACHE", self.cache / "account-cache.json"),
            mock.patch.object(config, "USAGE_CACHE", self.cache / "usage-cache.json"),
            mock.patch.object(config, "DELETE_QUEUE_FILE", self.cache / "delete-queue.json"),
            mock.patch.object(config, "DELETE_FAILED_FILE", self.cache / "delete-failed.json"),
            mock.patch.object(config, "CONFIG", self.state / "config.env"),
            mock.patch.object(config, "BROWSER_PROFILE", self.state / "browser-profile"),
            mock.patch.object(config, "BROWSER_PID", self.cache / "browser.pid"),
        ]
        for p in self.patches:
            p.start()
        accounts.add_account("work", email="work@example.com", priority=2)
        accounts.add_account("extra", email="extra@example.com", priority=3)
        accounts.update_account("primary", email="primary@example.com")
        self.primary = accounts.resolve_account("primary")
        self.work = accounts.resolve_account("work")
        self.extra = accounts.resolve_account("extra")

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()
        self._tmp.cleanup()

    def _write_usage(
        self,
        ctx: accounts.AccountContext,
        session_pct: int,
        weekly_pct: int = 10,
        resets_at: str = "",
    ) -> None:
        snap = usage.UsageSnapshot(
            account=ctx.email,
            account_id=ctx.id,
            plan="Pro",
            fetched_at="2026-12-28T00:00:00Z",
            windows=(
                usage.UsageWindow(
                    id="session",
                    kind="session",
                    label="Current session",
                    used_percent=float(session_pct),
                    resets_at=resets_at,
                ),
                usage.UsageWindow(id="weekly", kind="weekly", label="Weekly limit", used_percent=float(weekly_pct)),
            ),
            source="live",
        )
        usage._write_cache(snap, acct=ctx)

    def test_load_balancer_strategies(self) -> None:
        self._write_usage(self.primary, 60, 20)
        self._write_usage(self.work, 15, 10)
        self._write_usage(self.extra, 40, 30)

        with mock.patch.object(pool.chrome, "verification_active", return_value=False):
            # least_used picks 'work' (15%)
            self.assertEqual(pool.select_account(strategy="least_used").id, "work")
            # priority picks 'primary' (priority 1)
            self.assertEqual(pool.select_account(strategy="priority").id, "primary")
            # least_busy picks account with 0 active tabs when primary is busy
            config.register_active_tab("r1", "T1", account_id="primary")
            try:
                self.assertEqual(pool.select_account(strategy="least_busy").id, "work")
            finally:
                config.unregister_active_tab("r1")
            # round_robin cycles through primary -> work -> extra -> primary
            rr = [pool.select_account(strategy="round_robin").id for _ in range(4)]
            self.assertEqual(rr, ["primary", "work", "extra", "primary"])

    def test_cooldown_verification_and_model_filtering(self) -> None:
        self._write_usage(self.primary, 10, 10)
        self._write_usage(self.work, 20, 10)
        self._write_usage(self.extra, 100, 10)  # exhausted

        # primary has neon cooldown, work is verifying -> model=helium still allows primary, model=neon falls back
        pool.mark_account_cooldown("primary", reason="usage_limit", seconds=600, model="neon")
        with mock.patch.object(pool.chrome, "verification_active", side_effect=lambda acct=None: acct.id == "work"):
            self.assertEqual(pool.select_account(model="helium", strategy="least_used").id, "primary")
            # For neon: primary is cooled down, work is verifying, extra is 100% -> soft fallback picks primary (non-verifying)
            chosen = pool.select_account(model="neon", strategy="least_used")
            self.assertIn(chosen.id, ("primary", "extra"))
            self.assertNotEqual(chosen.id, "work")

        pool.clear_account_cooldown("primary")
        self.assertIsNone(pool.get_account_cooldown("primary"))

    def test_union_catalog_and_capability_filtering(self) -> None:
        # primary: free (no task mode, only auto/helium); work: pro (task mode + carbon)
        config.ACCOUNT_CACHE.write_text(
            json.dumps({
                "primary@example.com": {
                    "task_mode": False,
                    "modes_catalog": [
                        {"id": "auto", "label": "Auto", "locked": False},
                        {"id": "helium", "label": "Everyday help", "model_name": "Helium", "locked": False},
                        {"id": "carbon", "label": "Code", "model_name": "Carbon", "locked": True, "has_lock": True},
                    ],
                },
                "work@example.com": {
                    "task_mode": True,
                    "modes_catalog": [
                        {"id": "auto", "label": "Auto", "locked": False},
                        {"id": "helium", "label": "Everyday help", "model_name": "Helium", "locked": False},
                        {"id": "carbon", "label": "Code", "model_name": "Carbon", "locked": False},
                    ],
                    "task_modes_catalog": [
                        {"id": "carbon", "label": "Code", "model_name": "Carbon", "locked": False},
                    ],
                },
            }),
            encoding="utf-8",
        )
        # Disable extra so only primary + work are in pool
        accounts.update_account("extra", enabled=False)
        modes = config_sync.available_modes()
        self.assertEqual([m["value"] for m in modes], ["chat", "task"])
        combined_ids = [m["modelId"] for m in config_sync.available_models(None)]
        self.assertIn("chat/carbon", combined_ids)
        self.assertIn("task/carbon", combined_ids)

        # Requesting task/carbon must route to 'work' (primary doesn't support task or carbon)
        with mock.patch.object(pool.chrome, "verification_active", return_value=False):
            chosen = pool.select_account(mode="task", model="carbon", strategy="priority")
            self.assertIsNotNone(chosen)
            self.assertEqual(chosen.id, "work")

    def test_reap_idle_browsers(self) -> None:
        now = 10_000.0
        pool.touch_account_used("work", now=now - 2000.0)  # idle > 1800s
        pool.touch_account_used("extra", now=now - 100.0)  # recently used
        stopped: list[str] = []
        with mock.patch.object(pool.chrome, "verification_active", return_value=False), \
             mock.patch.object(pool.chrome, "cdp_up", return_value=True), \
             mock.patch.object(pool.chrome, "stop_browser", side_effect=lambda acct=None: stopped.append(acct.id)):
            reaped = pool.reap_idle_browsers(ttl=1800, now=now)
        self.assertEqual(reaped, ["work"])
        self.assertEqual(stopped, ["work"])

    def test_runner_affinity_and_failover(self) -> None:
        self._write_usage(self.primary, 50, 10)
        self._write_usage(self.work, 10, 10)
        accounts.update_account("extra", enabled=False)

        sess = runner.Session(id="s-multi-1", cwd=str(self.root), mode="chat", model="helium")
        sink = _CaptureSink()
        calls: list[tuple[list[str], str]] = []

        async def fake_run(session, argv, start, text, window, sink_arg, **kw):
            aid = kw.get("account_id", "")
            calls.append((list(argv), aid))
            if len(calls) == 1:
                # First attempt on 'work' hits usage limit (exit 7)
                return "end_turn", runner.USAGE_LIMIT_EXIT, ["limit reached"], ""
            # Second attempt fails over to 'primary' and succeeds
            session.started = True
            session.chat = "https://gemini.google.com/app/abcdef1234567890"
            session.chat_account = "primary@example.com"
            session.chat_account_id = aid
            session.save()
            await sink_arg.answer("ok from primary", session.chat)
            return "end_turn", 0, [], "ok from primary"

        with mock.patch.object(pool.chrome, "verification_active", return_value=False), \
             mock.patch.object(runner, "_run", side_effect=fake_run), \
             mock.patch.object(runner, "_post_turn_housekeeping", new=mock.AsyncMock()):
            status = asyncio.run(runner.run_turn(sess, "hello", sink, persistent_chat=True))

        self.assertEqual(status, "end_turn")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1], "work")
        self.assertIn("--account-id", calls[0][0])
        self.assertEqual(calls[1][1], "primary")
        self.assertEqual(sess.chat_account_id, "primary")
        self.assertTrue(any("failing over to 'primary'" in p for p in sink.progress_lines))
        self.assertIsNotNone(pool.get_account_cooldown("work"))

        # Next turn resumes on 'primary' (sticky affinity even if work cooldown is cleared)
        pool.clear_account_cooldown("work")
        calls.clear()

        async def fake_resume(session, argv, start, text, window, sink_arg, **kw):
            calls.append((list(argv), kw.get("account_id", "")))
            return "end_turn", 0, [], "resumed"

        with mock.patch.object(pool.chrome, "verification_active", return_value=False), \
             mock.patch.object(runner, "_run", side_effect=fake_resume), \
             mock.patch.object(runner, "_post_turn_housekeeping", new=mock.AsyncMock()):
            status2 = asyncio.run(runner.run_turn(sess, "follow up", sink, persistent_chat=True))
        self.assertEqual(status2, "end_turn")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], "primary")
        self.assertIn("--resume-chat", calls[0][0])

        # /status shows bound account and pool info
        with mock.patch.object(config, "http_health_ok", return_value=True):
            status_md = asyncio.run(commands._handle_status(sess, ""))
        self.assertIn("`primary` (primary@example.com)", status_md)
        self.assertIn("pool `2` enabled", status_md)

    def test_review_regressions(self):
        from agy_gemini.runtime import bridge

        accounts.update_account("extra", enabled=False)
        work = accounts.resolve_account("work")
        # 1. _browser_pid_dead uses acct.browser_pid without AttributeError
        self.assertFalse(bridge._browser_pid_dead(work))

        # 2. _build_bridge_argv prefers account_email over session.account on failover
        sess = runner.Session(id="s_reg", cwd=str(self.root), mode="chat", model="helium", account="primary@example.com")
        argv_fb = runner._build_bridge_argv(
            sess, "0", "300", persistent_chat=True, resume=None,
            account_id="work", account_email="work@example.com",
        )
        self.assertIn("--account", argv_fb)
        self.assertEqual(argv_fb[argv_fb.index("--account") + 1], "work@example.com")
        # Un-emailed secondary account does not inherit session.account
        argv_unemailed = runner._build_bridge_argv(
            sess, "0", "300", persistent_chat=True, resume=None,
            account_id="work", account_email="",
        )
        self.assertNotIn("--account", argv_unemailed)

        # 3. Unprobed secondary account does not inherit primary's restricted catalog
        config.ACCOUNT_CACHE.write_text(json.dumps({
            "primary@example.com": {
                "task_mode": False,
                "modes_catalog": [
                    {"id": "helium", "label": "Fast", "model_name": "Helium", "locked": False},
                    {"id": "carbon", "label": "Pro", "model_name": "Carbon", "locked": True, "has_lock": True},
                ],
            },
        }), encoding="utf-8")
        self.assertFalse(config.account_supports_mode_model("primary@example.com", "task", "helium", strict=True))
        self.assertTrue(config.account_supports_mode_model("work@example.com", "task", "helium", strict=True))
        self.assertTrue(config.account_supports_mode_model(None, "chat", "carbon", strict=True))

        # 4. accounts.registry_strategy() is respected by pool.effective_strategy()
        reg_data = json.loads(config.ACCOUNTS_REGISTRY.read_text(encoding="utf-8"))
        reg_data["strategy"] = "round_robin"
        config.ACCOUNTS_REGISTRY.write_text(json.dumps(reg_data), encoding="utf-8")
        self.assertEqual(pool.effective_strategy(), "round_robin")

        # 5. Soft fallback excludes verification cooldowns, and unknown explicit_account returns None
        pool.mark_account_cooldown("primary", reason="verification", seconds=600)
        pool.mark_account_cooldown("work", reason="verification", seconds=600)
        with mock.patch.object(pool.chrome, "verification_active", return_value=False):
            self.assertIsNone(pool.select_account(mode="chat", model="helium"))
        self.assertIsNone(pool.select_account(explicit_account="does-not-exist"))

        # 6. prune_idle_browser returns False for unknown account ID instead of raising KeyError
        self.assertFalse(runner.prune_idle_browser("does-not-exist"))

    def test_per_account_concurrency_and_busy_healthy_does_not_spill_to_exhausted(self) -> None:
        import os

        from agy_gemini.runtime import activity

        accounts.update_account("extra", enabled=False)
        self._write_usage(self.primary, 10, 10)
        self._write_usage(self.work, 50, 10)
        pid = os.getpid()

        # Fill primary to 2/2 active turns; work has 0/2 -> pool slot picks work immediately.
        activity.write_active_run_marker(config.ACTIVE_DIR / f"{pid}-r1", str(self.root), "primary")
        activity.write_active_run_marker(config.ACTIVE_DIR / f"{pid}-r2", str(self.root), "primary")
        self.assertEqual(activity.active_runs()[f"{pid}-r1"], os.path.normpath(str(self.root)))
        self.assertEqual(activity.active_run_accounts()[f"{pid}-r1"], "primary")

        sess = runner.Session(id="s-conc-1", cwd=str(self.root), mode="chat", model="helium")
        sess.run_key = f"{pid}-s-conc-1"
        marker = config.ACTIVE_DIR / sess.run_key
        sink = _CaptureSink()
        with mock.patch.object(pool.chrome, "verification_active", return_value=False), \
             mock.patch.object(config, "max_concurrent_turns", return_value=2):
            ok, chosen = asyncio.run(
                runner._acquire_pool_slot(sess, marker, sink, mode="chat", model="helium")
            )
        self.assertTrue(ok)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.id, "work")
        self.assertEqual(activity.active_run_accounts()[sess.run_key], "work")

        # Now mark primary exhausted (100%) and fill work to 2/2 -> must NOT spill to exhausted primary.
        self._write_usage(self.primary, 100, 10)
        activity.write_active_run_marker(config.ACTIVE_DIR / f"{pid}-r3", str(self.root), "work")
        sess2 = runner.Session(id="s-conc-2", cwd=str(self.root), mode="chat", model="helium")
        sess2.run_key = f"{pid}-s-conc-2"
        marker2 = config.ACTIVE_DIR / sess2.run_key

        async def _cancel_on_sleep(_delay: float) -> None:
            sess2.cancelled = True

        with mock.patch.object(pool.chrome, "verification_active", return_value=False), \
             mock.patch.object(config, "max_concurrent_turns", return_value=2), \
             mock.patch.object(runner.asyncio, "sleep", side_effect=_cancel_on_sleep):
            ok2, chosen2 = asyncio.run(
                runner._acquire_pool_slot(sess2, marker2, sink, mode="chat", model="helium")
            )
        self.assertFalse(ok2)
        self.assertIsNone(chosen2)
        self.assertFalse(marker2.exists())

    def test_proactive_rollover_on_disabled_or_cooldown_resumed_account(self) -> None:
        self._write_usage(self.primary, 100, 10)
        self._write_usage(self.work, 10, 10)
        accounts.update_account("extra", enabled=False)
        pool.mark_account_cooldown("primary", reason="usage_limit", seconds=3600, model="helium")

        sess = runner.Session(
            id="s-proactive-1",
            cwd=str(self.root),
            mode="chat",
            model="helium",
            started=True,
            chat="https://gemini.google.com/app/deadbeef12345678",
            chat_mode="chat",
            chat_account="primary@example.com",
            chat_account_id="primary",
        )
        sink = _CaptureSink()
        calls: list[tuple[str, str | None]] = []

        async def fake_run(session, argv, start, text, window, sink_arg, **kw):
            calls.append((kw.get("account_id", ""), kw.get("resume")))
            await sink_arg.answer("ok from work", None)
            return "end_turn", 0, [], "ok from work"

        with mock.patch.object(pool.chrome, "verification_active", return_value=False), \
             mock.patch.object(runner, "_run", side_effect=fake_run), \
             mock.patch.object(runner, "_post_turn_housekeeping", new=mock.AsyncMock()), \
             mock.patch.object(config, "auto_compact_enabled", return_value=False):
            status = asyncio.run(runner.run_turn(sess, "continue", sink, persistent_chat=True))

        self.assertEqual(status, "end_turn")
        self.assertEqual(calls, [("work", None)])
        self.assertEqual(sink.failures, [])
        self.assertTrue(any("rolling over to 'work'" in p for p in sink.progress_lines))

    def test_reset_aware_cooldown_and_earliest_pool_reset(self) -> None:
        import datetime

        from agy_gemini.runtime.acp import sink as acp_sink

        accounts.update_account("extra", enabled=False)
        now = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
        t_early_dt = now + datetime.timedelta(minutes=30)
        t_late_dt = now + datetime.timedelta(hours=2)
        t_early = t_early_dt.timestamp()
        t_late = t_late_dt.timestamp()

        pool.mark_account_cooldown("primary", reason="usage_limit", until=t_late)
        pool.mark_account_cooldown("work", reason="usage_limit", until=t_early)

        earliest = pool.earliest_pool_reset_iso(now=now)
        self.assertEqual(earliest, t_early_dt.isoformat().replace("+00:00", "Z"))

        # _parse_reset_until extracts future reset time from bridge error line
        ref_now = datetime.datetime(2026, 12, 28, 12, 0, 0, tzinfo=datetime.UTC)
        parsed_until = runner._parse_reset_until(
            ["[agy-gemini 17:30:00] error: Limit resets 28 Dec, 7:38 pm"],
            now=ref_now.timestamp(),
        )
        self.assertIsNotNone(parsed_until)
        assert parsed_until is not None
        self.assertGreater(parsed_until, ref_now.timestamp() + 60.0)

        # _parse_reset_until must NEVER match the [agy-gemini HH:MM:SS] log prefix
        self.assertIsNone(
            runner._parse_reset_until(
                ["[agy-gemini 17:30:00] error: You've reached your usage limit"],
                now=ref_now.timestamp(),
            )
        )
        self.assertIsNone(
            runner._parse_reset_until(
                ["[agy-gemini 17:30:00] closing tab cleanly"],
                now=ref_now.timestamp(),
            )
        )

        # earliest_pool_reset_iso must not let a short 600s cooldown mask a longer spent usage.json window
        future_6h = (now + datetime.timedelta(hours=6)).replace(microsecond=0)
        usage._write_cache(
            usage.UsageSnapshot(
                account=self.primary.email,
                account_id=self.primary.id,
                plan="Pro",
                fetched_at=now.isoformat().replace("+00:00", "Z"),
                windows=(
                    usage.UsageWindow(
                        id="session",
                        kind="session",
                        label="Current usage",
                        used_percent=100.0,
                        resets_at=future_6h.isoformat().replace("+00:00", "Z"),
                    ),
                ),
                source="live",
            ),
            acct=self.primary,
        )
        pool.mark_account_cooldown("primary", reason="usage_limit", seconds=600)
        pool.mark_account_cooldown("work", reason="usage_limit", until=(now + datetime.timedelta(hours=8)).timestamp())
        self.assertEqual(pool.earliest_pool_reset_iso(now=now), future_6h.isoformat().replace("+00:00", "Z"))

        # ACPSink.failed prefers earliest pool reset for unpinned sessions, keeps own reset for pinned sessions
        s = acp_sink.ACPSink("sid-1")
        with mock.patch.object(acp_sink, "_parse_quota_reset_from_message", return_value="2026-12-28T14:00:00Z"), \
             mock.patch.object(pool, "earliest_pool_reset_iso", return_value="2026-12-28T12:30:00Z"):
            asyncio.run(s.failed(runner.USAGE_LIMIT_EXIT, "usage limit", ["error: Limit resets 28 Dec, 7:30 pm"], ""))
        self.assertEqual(s.error_code, acp_sink.ACP_QUOTA_EXCEEDED)
        self.assertEqual(s.error_data, {"resetsAt": "2026-12-28T12:30:00Z"})

        pinned_sess = runner.Session(id="sid-pinned", cwd=str(self.root), account="primary@example.com")
        fake_srv = mock.Mock(sessions={"sid-pinned": pinned_sess})
        s_pinned = acp_sink.ACPSink("sid-pinned", server=fake_srv)
        with mock.patch.object(acp_sink, "_parse_quota_reset_from_message", return_value="2026-12-28T14:00:00Z"), \
             mock.patch.object(pool, "earliest_pool_reset_iso", return_value="2026-12-28T12:30:00Z"):
            asyncio.run(s_pinned.failed(runner.USAGE_LIMIT_EXIT, "usage limit", ["error: Limit resets 28 Dec, 7:30 pm"], ""))
        self.assertEqual(s_pinned.error_data, {"resetsAt": "2026-12-28T14:00:00Z"})

    def test_proactive_rollover_guards_same_account_and_compaction_fails_clean_when_no_fallback(self) -> None:
        from agy_gemini.runtime import compaction

        accounts.update_account("extra", enabled=False)
        self._write_usage(self.primary, 100, 10)
        self._write_usage(self.work, 10, 10)

        # 1. If the other healthy account disappears before _acquire_pool_slot, do NOT wipe/roll over onto resumed_id.
        sess = runner.Session(
            id="s-guard-1",
            cwd=str(self.root),
            mode="chat",
            model="helium",
            started=True,
            chat="https://gemini.google.com/app/1234567890abcdef",
            chat_mode="chat",
            chat_account="primary@example.com",
            chat_account_id="primary",
        )
        sink = _CaptureSink()
        seen_resumes: list[str | None] = []

        async def fake_run_keep(session, argv, start, text, window, sink_arg, **kw):
            seen_resumes.append(kw.get("resume"))
            await sink_arg.answer("kept", session.chat)
            return "end_turn", 0, [], "kept"

        with mock.patch.object(pool.chrome, "verification_active", return_value=False), \
             mock.patch.object(runner, "_acquire_pool_slot", new=mock.AsyncMock(return_value=(True, self.primary))), \
             mock.patch.object(runner, "_run", side_effect=fake_run_keep), \
             mock.patch.object(runner, "_post_turn_housekeeping", new=mock.AsyncMock()):
            status = asyncio.run(runner.run_turn(sess, "keep chat", sink, persistent_chat=True))
        self.assertEqual(status, "end_turn")
        self.assertEqual(seen_resumes, ["https://gemini.google.com/app/1234567890abcdef"])
        self.assertFalse(any("rolling over" in p for p in sink.progress_lines))

        # 2. Tier 1 compaction failure with NO fallback account fails cleanly without spawning Tier 2 on primary.
        pool.mark_account_cooldown("work", reason="verification", seconds=600)
        cmp_calls: list[str] = []

        async def fake_cmp_run(session, argv, start, text, window, sink_arg, **kw):
            cmp_calls.append(kw.get("account_id", ""))
            return "end_turn", runner.USAGE_LIMIT_EXIT, ["error: Limit resets 28 Dec, 7:38 pm"], ""

        with mock.patch.object(pool.chrome, "verification_active", return_value=False):
            outcome, _ = asyncio.run(
                compaction.run_compaction(
                    sess,
                    sink,
                    reason="manual",
                    force=True,
                    allow_in_place=True,
                    allow_fallback=True,
                    active_qids_fn=lambda _s: ["q1", "q2", "q3"],
                    uncompacted_qids_fn=lambda _s, **_kw: ["q1", "q2", "q3"],
                    activity_offset_fn=lambda: 0,
                    build_argv_fn=lambda _s, _w, _t, **kw: ["bridge", kw.get("account_id", "")],
                    run_turn_fn=fake_cmp_run,
                )
            )
        self.assertEqual(outcome, "failed")
        self.assertEqual(cmp_calls, ["primary"])

    def test_compaction_tier1_uses_bound_account_and_falls_back_on_usage_limit(self) -> None:
        from agy_gemini.runtime import compaction

        accounts.update_account("extra", enabled=False)
        self._write_usage(self.primary, 100, 10)
        self._write_usage(self.work, 10, 10)

        sess = runner.Session(
            id="s-cmp-1",
            cwd=str(self.root),
            mode="chat",
            model="helium",
            started=True,
            chat="https://gemini.google.com/app/aaaa111122223333",
            chat_mode="chat",
            chat_account="primary@example.com",
            chat_account_id="primary",
        )
        sink = _CaptureSink()
        run_accts: list[str] = []

        def fake_build_argv(session, window, timeout_s, **kw):
            return ["bridge", kw.get("account_id", "")]

        async def fake_run(session, argv, start, text, window, sink_arg, **kw):
            aid = kw.get("account_id", "")
            run_accts.append(aid)
            if len(run_accts) == 1:
                return "end_turn", runner.USAGE_LIMIT_EXIT, ["error: usage limit"], ""
            return (
                "end_turn",
                0,
                [],
                "<summary>\n## Goal\nSummary text covering completed multi-account failover verification and next steps.\n</summary>",
            )

        with mock.patch.object(pool.chrome, "verification_active", return_value=False):
            outcome, summary = asyncio.run(
                compaction.run_compaction(
                    sess,
                    sink,
                    reason="manual",
                    force=True,
                    allow_in_place=True,
                    allow_fallback=True,
                    active_qids_fn=lambda _s: ["q1", "q2", "q3"],
                    uncompacted_qids_fn=lambda _s, **_kw: ["q1", "q2", "q3"],
                    activity_offset_fn=lambda: 0,
                    build_argv_fn=fake_build_argv,
                    run_turn_fn=fake_run,
                )
            )
        self.assertEqual(outcome, "compacted")
        self.assertIn("Summary text", summary)
        self.assertEqual(run_accts, ["primary", "work"])
        self.assertIsNotNone(pool.get_account_cooldown("primary"))

    def test_compaction_tier2_excludes_own_run_key_and_fails_cleanly_when_no_eligible_account(self) -> None:
        import os

        from agy_gemini.runtime import compaction

        accounts.update_account("extra", enabled=False)
        self._write_usage(self.primary, 10, 10)
        self._write_usage(self.work, 10, 10)

        pid = os.getpid()
        sess = runner.Session(
            id="s-cmp-2",
            cwd=str(self.root),
            mode="chat",
            model="helium",
            started=True,
            account="work",
        )
        sess.run_key = f"{pid}-rk-cmp-own"
        # Hold this session's own concurrency slot on work with max_concurrent_turns=1.
        activity.write_active_run_marker(config.ACTIVE_DIR / sess.run_key, str(self.root), "work")
        sink = _CaptureSink()
        run_accts: list[str] = []

        def fake_build_argv(session, window, timeout_s, **kw):
            return ["bridge", kw.get("account_id", "")]

        async def fake_run(session, argv, start, text, window, sink_arg, **kw):
            run_accts.append(kw.get("account_id", ""))
            return (
                "end_turn",
                0,
                [],
                "<summary>\n## Goal\nSummary text from pinned account while holding own slot.\n</summary>",
            )

        with (
            mock.patch.object(pool.chrome, "verification_active", return_value=False),
            mock.patch.object(config, "max_concurrent_turns", return_value=1),
        ):
            outcome, _summary = asyncio.run(
                compaction.run_compaction(
                    sess,
                    sink,
                    reason="account_failover",
                    force=True,
                    allow_in_place=False,
                    allow_fallback=True,
                    active_qids_fn=lambda _s: ["q1", "q2", "q3"],
                    uncompacted_qids_fn=lambda _s, **_kw: ["q1", "q2", "q3"],
                    activity_offset_fn=lambda: 0,
                    build_argv_fn=fake_build_argv,
                    run_turn_fn=fake_run,
                )
            )
        self.assertEqual(outcome, "compacted")
        self.assertEqual(run_accts, ["work"])

        # Now fill work's slot with another run: pinned Tier 2 must fail cleanly instead of falling back to c_acct_id="".
        activity.write_active_run_marker(config.ACTIVE_DIR / f"{pid}-rk-other", str(self.root), "work")
        run_accts.clear()
        with (
            mock.patch.object(pool.chrome, "verification_active", return_value=False),
            mock.patch.object(config, "max_concurrent_turns", return_value=1),
        ):
            outcome2, _summary2 = asyncio.run(
                compaction.run_compaction(
                    sess,
                    sink,
                    reason="account_failover",
                    force=True,
                    allow_in_place=False,
                    allow_fallback=True,
                    active_qids_fn=lambda _s: ["q1", "q2", "q3"],
                    uncompacted_qids_fn=lambda _s, **_kw: ["q1", "q2", "q3"],
                    activity_offset_fn=lambda: 0,
                    build_argv_fn=fake_build_argv,
                    run_turn_fn=fake_run,
                )
            )
        self.assertEqual(outcome2, "failed")
        self.assertEqual(run_accts, [])

    def test_earliest_pool_reset_respects_longer_cooldown_over_shorter_usage_window(self) -> None:
        accounts.update_account("extra", enabled=False)
        now = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
        t_1h = (now + datetime.timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        t_2h = (now + datetime.timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        t_3h_ts = (now + datetime.timedelta(hours=3)).timestamp()
        # primary has a 1h spent window in usage.json, but a 3h usage_limit cooldown.
        # work has a 2h spent window in usage.json.
        # Earliest reset across enabled accounts should be work's 2h window, not primary's 1h window.
        self._write_usage(self.primary, 100, 10, resets_at=t_1h)
        self._write_usage(self.work, 100, 10, resets_at=t_2h)
        pool.mark_account_cooldown(
            "primary",
            reason="usage_limit",
            until=t_3h_ts,
        )
        self.assertEqual(pool.earliest_pool_reset_iso(now=now), t_2h)

    def test_cdp_up_uses_short_loopback_timeout(self) -> None:
        from agy_gemini.browser import launcher

        with mock.patch.object(launcher, "cdp_version", return_value=(False, "")) as m_ver:
            self.assertFalse(launcher.cdp_up())
            m_ver.assert_called_once_with(timeout=0.5)
            m_ver.reset_mock()
            self.assertFalse(launcher.cdp_up(acct=self.primary, timeout=0.25))
            m_ver.assert_called_once_with(None, timeout=0.25, acct=self.primary)

    def test_winplat_kill_pid_does_not_pass_tree_flag(self) -> None:
        from agy_gemini.core import winplat

        self.assertFalse(winplat.kill_pid(0))
        self.assertFalse(winplat.kill_pid(-1))
        fake_cp = mock.Mock(returncode=0)
        with (
            mock.patch.object(winplat, "IS_WINDOWS", True),
            mock.patch.object(winplat, "run_hidden", return_value=fake_cp) as m_run,
        ):
            self.assertTrue(winplat.kill_pid(12345))
            argv = m_run.call_args[0][0]
            self.assertEqual(argv, ["taskkill", "/PID", "12345", "/F"])
            self.assertNotIn("/T", argv)
        with (
            mock.patch.object(winplat, "IS_WINDOWS", True),
            mock.patch.object(winplat, "run_hidden", side_effect=OSError("boom")),
        ):
            self.assertFalse(winplat.kill_pid(12345))

    def test_inspect_pool_parallel_verification_handles_worker_exception(self) -> None:
        def flaky_verify(*, acct=None):
            if acct is not None and acct.id == "work":
                raise RuntimeError("transient probe error")
            return False

        with mock.patch.object(pool.chrome, "verification_active", side_effect=flaky_verify):
            healths = pool.inspect_pool()
        by_id = {h.ctx.id: h for h in healths}
        self.assertEqual(set(by_id.keys()), {"primary", "work", "extra"})
        self.assertFalse(by_id["work"].verification_active)
        self.assertTrue(by_id["primary"].eligible)

    def test_reap_idle_browsers_skips_cdp_probes_within_ttl(self) -> None:
        now = 2_000_000.0
        pool.touch_account_used("work", now=now - 60.0)
        pool.touch_account_used("extra", now=now - 30.0)
        with (
            mock.patch.object(pool.chrome, "verification_active") as m_ver,
            mock.patch.object(pool.chrome, "cdp_up") as m_up,
            mock.patch.object(pool.chrome, "stop_browser") as m_stop,
        ):
            reaped = pool.reap_idle_browsers(ttl=600, now=now)
        self.assertEqual(reaped, [])
        m_ver.assert_not_called()
        m_up.assert_not_called()
        m_stop.assert_not_called()

    def test_stop_server_uses_kill_pid_not_kill_tree(self) -> None:
        from agy_gemini.mcp import lifecycle

        pid_file = self.root / "server.pid"
        pid_file.write_text("42424", encoding="utf-8")
        with (
            mock.patch.object(lifecycle._paths, "SERVER_PID", pid_file),
            mock.patch.object(lifecycle, "server_info", return_value={"port": 8791}),
            mock.patch.object(lifecycle, "server_health", return_value=None),
            mock.patch.object(lifecycle.winplat, "pid_alive", return_value=True),
            mock.patch.object(lifecycle.winplat, "kill_pid", return_value=True) as m_kill_pid,
            mock.patch.object(lifecycle.winplat, "kill_tree") as m_kill_tree,
            mock.patch.object(lifecycle.winplat, "wait_pid_gone", return_value=True),
        ):
            rc = lifecycle.stop_server(quiet=True)
        self.assertEqual(rc, 0)
        m_kill_pid.assert_called_once_with(42424)
        m_kill_tree.assert_not_called()

    def test_can_auto_drain_returns_false_for_disabled_account(self) -> None:
        from agy_gemini.runtime import chats

        accounts.update_account("work", enabled=False)
        disabled_ctx = accounts.resolve_account("work")
        with mock.patch.object(chats.chrome, "cdp_up", return_value=True) as m_up:
            self.assertFalse(chats.can_auto_drain(acct=disabled_ctx))
        m_up.assert_not_called()

    def test_snapshot_usage_pcts_resets_expired_windows(self) -> None:
        now = datetime.datetime(2026, 12, 28, 15, 0, 0, tzinfo=datetime.UTC)
        past = (now - datetime.timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
        future = (now + datetime.timedelta(hours=4)).isoformat().replace("+00:00", "Z")
        snap = usage.UsageSnapshot(
            account=self.primary.email,
            plan="PRO",
            fetched_at=(now - datetime.timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            windows=(
                usage.UsageWindow(id="session", kind="session", label="Current usage", used_percent=100.0, resets_at=past),
                usage.UsageWindow(id="weekly", kind="weekly", label="Weekly limit", used_percent=42.0, resets_at=future),
            ),
            account_id=self.primary.id,
        )
        usage._write_cache(snap, acct=self.primary)
        s_pct, w_pct = pool.snapshot_usage_pcts(self.primary, now=now.timestamp())
        self.assertEqual(s_pct, 0.0)
        self.assertEqual(w_pct, 42.0)
        with mock.patch.object(pool.chrome, "verification_active", return_value=False):
            healths = pool.inspect_pool(now=now.timestamp())
        by_id = {h.ctx.id: h for h in healths}
        self.assertTrue(by_id["primary"].eligible)
        self.assertEqual(by_id["primary"].session_pct, 0.0)

    def test_needs_smart_launch_conditions(self) -> None:
        now = datetime.datetime(2026, 12, 28, 15, 0, 0, tzinfo=datetime.UTC)
        fetched_iso = (now - datetime.timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
        past_iso = (now - datetime.timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
        future_iso = (now + datetime.timedelta(hours=2)).isoformat().replace("+00:00", "Z")

        # 1. No cache -> launch
        self.assertTrue(usage._needs_smart_launch(None, ctx=self.primary, now=now.timestamp()))

        # 2. Used window past resets_at -> launch
        expired = usage.UsageSnapshot(
            account=self.primary.email, plan="PRO", fetched_at=fetched_iso,
            windows=(usage.UsageWindow(id="session", kind="session", label="Current", used_percent=100.0, resets_at=past_iso),),
            account_id=self.primary.id,
        )
        self.assertTrue(usage._needs_smart_launch(expired, ctx=self.primary, now=now.timestamp()))

        # 3. Future window, not used since fetched_at -> do NOT launch
        fresh_unused = usage.UsageSnapshot(
            account=self.primary.email, plan="PRO", fetched_at=fetched_iso,
            windows=(usage.UsageWindow(id="session", kind="session", label="Current", used_percent=30.0, resets_at=future_iso),),
            account_id=self.primary.id,
        )
        pool.touch_account_used(self.primary.id, now=(now - datetime.timedelta(minutes=20)).timestamp())
        self.assertFalse(usage._needs_smart_launch(fresh_unused, ctx=self.primary, now=now.timestamp()))

        # 4. Future window, account used AFTER fetched_at -> launch
        pool.touch_account_used(self.primary.id, now=(now - datetime.timedelta(minutes=2)).timestamp())
        self.assertTrue(usage._needs_smart_launch(fresh_unused, ctx=self.primary, now=now.timestamp()))

    def test_window_corner_primary_bottom_left_secondary_bottom_right(self) -> None:
        from agy_gemini.browser import cdp, launcher
        from agy_gemini.core import winplat

        wa = (0, 0, 1920, 1040)
        self.assertEqual(winplat.bottom_left_window_position(800, 600, area=wa), (0, 440))
        self.assertEqual(winplat.bottom_right_window_position(800, 600, area=wa), (1120, 440))
        self.assertEqual(launcher._window_corner(self.primary), "bottom_left")
        self.assertEqual(launcher._window_corner(self.work), "bottom_right")

        sess = object.__new__(cdp.CDPSession)
        sent: list[tuple[str, dict]] = []
        sess.send = lambda method, params=None, **_kw: sent.append((method, params or {}))
        sess._move_to_bottom_left_if_top_left(
            7, {"left": 0, "top": 440, "width": 800, "height": 600, "windowState": "normal"}, wa, corner="bottom_right",
        )
        self.assertEqual(sent, [("Browser.setWindowBounds", {"windowId": 7, "bounds": {"left": 1120, "top": 440}})])

    def test_stale_quota_lock_does_not_mark_unsupported_model_and_clears_on_selection(self) -> None:
        from agy_gemini.browser import account_cache

        config.ACCOUNT_CACHE.write_text(
            json.dumps({
                self.primary.email: {
                    "task_mode": True,
                    "modes_catalog": [
                        {"id": "neon", "label": "Pro", "locked": True, "quota_message": "Limit resets 28 Dec, 7:38 pm"},
                        {"id": "carbon", "label": "Carbon", "locked": True, "has_lock": True},
                    ],
                    "task_modes_catalog": [
                        {"id": "neon", "label": "Pro", "locked": True, "quota_message": "Limit resets 28 Dec, 7:38 pm"},
                        {"id": "carbon", "label": "Carbon", "locked": True, "has_lock": True},
                    ],
                },
            }),
            encoding="utf-8",
        )
        self._write_usage(self.primary, 0, 10)
        self._write_usage(self.work, 50, 20)

        with mock.patch.object(pool.chrome, "verification_active", return_value=False):
            neon_healths = {h.ctx.id: h for h in pool.inspect_pool(mode="task", model="neon")}
            carbon_healths = {h.ctx.id: h for h in pool.inspect_pool(mode="task", model="carbon")}

        # Temporary quota lock in accounts.json must NOT permanently mark primary unsupported_model
        self.assertTrue(neon_healths["primary"].eligible)
        self.assertEqual(neon_healths["primary"].skip_reason, "")
        # Genuine plan lock (has_lock=True) MUST still mark primary unsupported_model
        self.assertFalse(carbon_healths["primary"].eligible)
        self.assertEqual(carbon_healths["primary"].skip_reason, "unsupported_model")

        # clear_mode_quota_limited clears both catalogs without touching plan-locked carbon
        account_cache.clear_mode_quota_limited(self.primary.email, "neon")
        info = json.loads(config.ACCOUNT_CACHE.read_text(encoding="utf-8"))[self.primary.email]
        for key in ("modes_catalog", "task_modes_catalog"):
            by_id = {m["id"]: m for m in info[key]}
            self.assertFalse(by_id["neon"].get("locked"))
            self.assertNotIn("quota_message", by_id["neon"])
            self.assertTrue(by_id["carbon"].get("locked"))
            self.assertTrue(by_id["carbon"].get("has_lock"))

        # mark_mode_quota_limited updates both catalogs consistently
        account_cache.mark_mode_quota_limited(self.primary.email, "neon", "Limit resets 29 Dec, 9:00 pm")
        info2 = json.loads(config.ACCOUNT_CACHE.read_text(encoding="utf-8"))[self.primary.email]
        for key in ("modes_catalog", "task_modes_catalog"):
            by_id = {m["id"]: m for m in info2[key]}
            self.assertTrue(by_id["neon"].get("locked"))
            self.assertEqual(by_id["neon"].get("quota_message"), "Limit resets 29 Dec, 9:00 pm")

    def test_cancel_targets_active_account_before_chat_persisted(self) -> None:
        sess = runner.Session(id="s-active-acct", cwd=str(self.root))
        sess._active_account_id = "work"
        acct = runner._session_acct(sess)
        self.assertIsNotNone(acct)
        assert acct is not None
        self.assertEqual(acct.id, "work")

        # Clearing _active_account_id falls back to None (no bound account yet)
        sess._active_account_id = ""
        self.assertIsNone(runner._session_acct(sess))

    def test_prune_idle_browser_and_auto_drain_are_per_account_scoped(self) -> None:
        from agy_gemini.runtime import chats

        # work has an active run marker, primary does not -> primary CAN be pruned, work CANNOT
        with (
            mock.patch.object(runner.activity, "active_run_accounts", return_value={"run-1": "work"}),
            mock.patch.object(runner.config, "active_tab_targets", return_value=[]),
            mock.patch.object(runner.chrome, "prune_idle_tabs") as m_prune_tabs,
            mock.patch.object(runner.pool, "reap_idle_browsers"),
            mock.patch.object(usage, "refresh_usage_if_stale"),
        ):
            self.assertFalse(runner.prune_idle_browser(self.work))
            m_prune_tabs.assert_not_called()
            self.assertTrue(runner.prune_idle_browser(self.primary))
            m_prune_tabs.assert_called_once_with(acct=self.primary)

        # can_auto_drain also respects active_run_accounts for the target account
        with (
            mock.patch.object(runner.activity, "active_run_accounts", return_value={"run-1": "work"}),
            mock.patch.object(chats.config, "active_tab_targets", return_value=set()),
            mock.patch.object(chats.chrome, "cdp_up", return_value=True),
            mock.patch.object(chats.chrome, "verification_active", return_value=False),
        ):
            self.assertFalse(chats.can_auto_drain(acct=self.work))

    def test_success_clears_cooldown_and_active_tab_targets_ignores_tmp(self) -> None:
        pool.mark_account_cooldown("primary", reason="usage_limit", seconds=120)
        self.assertIsNotNone(pool.get_account_cooldown("primary"))

        # Successful turn on primary clears its cooldown
        accounts.update_account("extra", enabled=False)
        sess = runner.Session(id="s-clear-cd", cwd=str(self.root), account="primary")
        sink = _CaptureSink()

        async def fake_ok(session, argv, start, text, window, sink_arg, **kw):
            await sink_arg.answer("done", None)
            return "end_turn", 0, [], "done"

        with (
            mock.patch.object(runner, "_run", side_effect=fake_ok),
            mock.patch.object(runner, "_post_turn_housekeeping", new=mock.AsyncMock()),
            mock.patch.object(config, "auto_compact_enabled", return_value=False),
        ):
            status = asyncio.run(runner.run_turn(sess, "hello", sink, persistent_chat=False))
        self.assertEqual(status, "end_turn")
        self.assertIsNone(pool.get_account_cooldown("primary"))

        # active_tab_targets ignores dotfiles and .tmp files without unlinking them
        tdir = config.ACTIVE_TABS_DIR
        tdir.mkdir(parents=True, exist_ok=True)
        tmp_file = tdir / "active.tmp"
        dot_file = tdir / ".hidden"
        tmp_file.write_text("{", encoding="utf-8")
        dot_file.write_text("{", encoding="utf-8")
        targets = config.active_tab_targets()
        self.assertEqual(targets, set())
        self.assertTrue(tmp_file.exists())
        self.assertTrue(dot_file.exists())

    def test_resolve_quota_reset_at_multi_account_and_pinned(self) -> None:
        from agy_gemini.runtime.acp import sink as acp_sink

        now = datetime.datetime(2026, 12, 28, 12, 0, 0, tzinfo=datetime.UTC)
        # Pinned to work: calls fetch_usage(acct="work") rather than pool earliest
        fake_snap = usage.UsageSnapshot(
            account=self.work.email,
            account_id=self.work.id,
            plan="PRO",
            fetched_at=now.isoformat().replace("+00:00", "Z"),
            windows=(
                usage.UsageWindow(
                    id="session",
                    kind="session",
                    label="Current usage",
                    used_percent=100.0,
                    resets_at="2026-12-28T15:00:00Z",
                ),
            ),
        )
        with (
            mock.patch.object(usage, "fetch_usage", return_value=fake_snap) as m_fetch,
            mock.patch.object(pool, "earliest_pool_reset_iso", return_value="2026-12-28T13:00:00Z"),
        ):
            got = acp_sink._resolve_quota_reset_at("usage limit", now=now, acct="work")
        self.assertEqual(got, "2026-12-28T15:00:00Z")
        m_fetch.assert_called_once()
        self.assertEqual(m_fetch.call_args.kwargs.get("acct"), "work")

        # Unpinned multi-account: picks earliest between pool reset and refreshed usage
        with (
            mock.patch.object(usage, "fetch_all_usage", return_value=[]),
            mock.patch.object(pool, "earliest_pool_reset_iso", return_value="2026-12-28T13:00:00Z"),
        ):
            got_multi = acp_sink._resolve_quota_reset_at("usage limit", now=now, acct=None)
        self.assertEqual(got_multi, "2026-12-28T13:00:00Z")


if __name__ == "__main__":
    unittest.main()
