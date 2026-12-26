"""Tests for context compaction (Tier 1 in-place, Tier 2 auto-chat fallback, Tier 3 fail-open)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
from agy_gemini.core import config
from agy_gemini.runtime import compaction, runner


class RecordingSink(runner.Sink):
    def __init__(self) -> None:
        self.progress_lines: list[str] = []
        self.answers: list[tuple[str, str | None]] = []
        self.failures: list[tuple[int, str, list[str], str]] = []

    async def progress(self, line: str) -> None:
        self.progress_lines.append(line)

    async def answer(self, text: str, chat: str | None) -> None:
        self.answers.append((text, chat))

    async def failed(self, code: int, hint: str, stderr_tail: list[str], partial: str) -> None:
        self.failures.append((code, hint, stderr_tail, partial))


class TestCompaction(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agyg-comp-"))
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.activity = self.tmp / "activity.jsonl"
        self.activity.write_text("", encoding="utf-8")
        self._patches = [
            mock.patch.object(config, "SESS_DIR", self.tmp / "sessions"),
            mock.patch.object(config, "ACTIVE_DIR", self.tmp / "active"),
            mock.patch.object(config, "CACHE_DIR", self.tmp / "cache"),
            mock.patch("agy_gemini.browser.chrome.prewarm_tab", return_value=False),
            mock.patch.object(runner, "prune_idle_browser", return_value=False),
            mock.patch.object(runner, "close_tab"),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)
        (self.tmp / "sessions").mkdir(parents=True, exist_ok=True)
        (self.tmp / "active").mkdir(parents=True, exist_ok=True)
        (self.tmp / "cache").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_turn(self, qid: str, q: str, a: str | None) -> None:
        d = self.ws / config.STATE_FOLDER
        (d / "questions").mkdir(parents=True, exist_ok=True)
        (d / "answers").mkdir(parents=True, exist_ok=True)
        (d / "questions" / f"{qid}.md").write_text(q, encoding="utf-8")
        if a is not None:
            (d / "answers" / f"{qid}.md").write_text(a, encoding="utf-8")

    def test_extract_summary_strips_analysis_and_handles_fallback(self) -> None:
        raw = (
            "<analysis>Checked turns 1..20 chronologically.</analysis>\n"
            "<summary>\n## Primary Request, User Goals & Stopping Criteria\nComplete all 3 phases.\n</summary>"
        )
        summary = compaction.extract_summary(raw)
        self.assertNotIn("Checked turns", summary)
        self.assertIn("Complete all 3 phases.", summary)

        # Plain-text fallback requires a known schema heading; refusals/errors are rejected.
        self.assertIn("Finished Phase 1 and Phase 2", compaction.extract_summary("## Completed Work, Files & Repo State\nFinished Phase 1 and Phase 2."))
        self.assertIn("Fixed KeyError in parser", compaction.extract_summary("## Errors, Fixes & Rejected Approaches\nFixed KeyError in parser."))
        self.assertEqual(compaction.extract_summary("I am sorry, I cannot complete this request right now."), "")
        self.assertEqual(compaction.extract_summary("too short"), "")
        self.assertEqual(compaction.extract_summary("<analysis>only analysis</analysis>"), "")

        # Rendered Gemini DOM innerText strips <analysis>/<summary> tags and `## ` prefixes.
        rendered_dom = (
            "Chronological scratchpad before summary.\n\n"
            "Primary Request, User Goals & Stopping Criteria\n"
            "Ship v1.1.16 with compaction and MCP rollover fixes.\n\n"
            "Completed Work, Files & Repo State\n"
            "Updated compaction.py and bridge.py on main.\n\n"
            "Immediate Next Action\n"
            "Run full test suite and publish release."
        )
        dom_summary = compaction.extract_summary(rendered_dom)
        self.assertNotIn("Chronological scratchpad", dom_summary)
        self.assertIn("## Primary Request, User Goals & Stopping Criteria", dom_summary)
        self.assertIn("Ship v1.1.16 with compaction and MCP rollover fixes.", dom_summary)
        self.assertIn("## Immediate Next Action", dom_summary)

        # Single bare heading or heading-only skeleton without body text is rejected.
        self.assertEqual(compaction.extract_summary("Immediate Next Action\nWaiting for confirmation."), "")
        self.assertEqual(
            compaction.extract_summary("Primary Request, User Goals & Stopping Criteria\nImmediate Next Action"),
            "",
        )
        # Heading-only Markdown `## ` line with zero body text is also rejected.
        self.assertEqual(compaction.extract_summary("## Primary Request, User Goals & Stopping Criteria"), "")
        # Duplicate heading with `&` vs `and` does not count as 2 distinct headings.
        self.assertEqual(
            compaction.extract_summary(
                "Active Plan & Remaining Work\nStep 1 is pending.\n\nActive Plan and Remaining Work\nStep 2 is pending."
            ),
            "",
        )
        # Bare rendered summary containing a quoted `## Errors` line later keeps earlier sections intact.
        dom_with_quoted_md = (
            "Scratchpad line.\n\n"
            "Primary Request, User Goals & Stopping Criteria\n"
            "Preserve all earlier rendered DOM sections.\n\n"
            "Completed Work, Files & Repo State\n"
            "Quoted diff line:\n## Errors\nFixed extraction precedence."
        )
        dom_quoted_out = compaction.extract_summary(dom_with_quoted_md)
        self.assertNotIn("Scratchpad line.", dom_quoted_out)
        self.assertIn("## Primary Request, User Goals & Stopping Criteria", dom_quoted_out)
        self.assertIn("Preserve all earlier rendered DOM sections.", dom_quoted_out)
        self.assertIn("## Completed Work, Files & Repo State", dom_quoted_out)

        # Untagged analysis preamble before a Markdown `## ` heading is stripped, and bold/### variants normalize.
        md_with_preamble = "Chronological check.\n\n## Completed Work, Files & Repo State\nFinished Phase 1 and Phase 2."
        md_out = compaction.extract_summary(md_with_preamble)
        self.assertNotIn("Chronological check.", md_out)
        self.assertTrue(md_out.startswith("## Completed Work, Files & Repo State"))

        bold_and_h3 = (
            "**Primary Request, User Goals & Stopping Criteria**\n"
            "Ship the patch release cleanly.\n\n"
            "### Immediate Next Action\n"
            "Tag v1.1.16 and restart the server."
        )
        bold_out = compaction.extract_summary(bold_and_h3)
        self.assertIn("## Primary Request, User Goals & Stopping Criteria", bold_out)
        self.assertIn("## Immediate Next Action", bold_out)

    def test_build_transcript_prompt_includes_prior_plan_and_interrupted_turns(self) -> None:
        self._write_turn("q1", "Complete all 3 phases", "Starting phase 1")
        self._write_turn("q2", "Run phase 2 tests", None)
        s = runner.Session(id="comp-tx-1", cwd=str(self.ws), qids=["q1", "q2"])
        prompt = compaction.build_transcript_prompt(
            s,
            prior_summary="## Objective\nPrior summary content.",
            plan_block="[Active Plan]\n- [in_progress] Phase 2",
            qids=["q1", "q2"],
        )
        self.assertIn("Prior summary content.", prompt)
        self.assertIn("[Active Plan]", prompt)
        self.assertIn("Complete all 3 phases", prompt)
        self.assertIn("(interrupted before answer)", prompt)

        # When older turns are omitted on first compaction, pinned q1 is preserved and budget breaks cleanly.
        self._write_turn("q3", "Large recent turn " * 120, "Large reply " * 120)
        s_pin = runner.Session(id="comp-tx-pin", cwd=str(self.ws), qids=["q1", "q2", "q3"], pinned_qids=["q1"])
        prompt_pin = compaction.build_transcript_prompt(
            s_pin, prior_summary="", plan_block="", qids=["q1", "q2", "q3"], budget=2200,
        )
        self.assertIn("[Pinned User Goals (from omitted earlier turns)]", prompt_pin)
        self.assertIn("Complete all 3 phases", prompt_pin)
        self.assertIn("2 older turn(s) omitted for length", prompt_pin)

    def test_tier1_in_place_compaction_on_max_turns_and_mode_switch(self) -> None:
        self._write_turn("q1", "Complete all 3 phases autonomously", "Done phase 1")
        s = runner.Session(
            id="comp-tier1-1",
            cwd=str(self.ws),
            mode="chat",
            model="auto",
            started=True,
            chat="https://gemini.google.com/app/1111222233334444",
            chat_account="owner@example.com",
            chat_mode="task",
            chat_turns=10,
            qids=["q1"],
        )
        s.save()
        calls: list[dict] = []

        async def fake_run(session, argv, start, text, window, sink, **kwargs):
            calls.append({"argv": list(argv), "text": text, "internal": kwargs.get("internal", False), "resume": kwargs.get("resume")})
            if kwargs.get("internal"):
                return "end_turn", 0, [], "<analysis>thinking</analysis><summary>## Primary Request\nFinish all 3 phases.</summary>"
            # Simulate normal user turn receiving compacted history_note
            lead = runner.history_note(session)
            calls[-1]["lead"] = lead
            session.chat = "https://gemini.google.com/app/5555666677778888"
            session.chat_mode = session.mode
            session.chat_turns = 1
            session.save()
            await sink.answer("Continuing Phase 2", session.chat)
            return "end_turn", 0, [], "Continuing Phase 2"

        sink = RecordingSink()
        with mock.patch.object(runner, "_run", side_effect=fake_run), \
             mock.patch.object(runner, "_archive_chat") as m_archive, \
             mock.patch.object(config, "auto_compact_enabled", return_value=True):
            reason = asyncio.run(runner.run_turn(s, "Proceed to next step", sink, persistent_chat=True))

        self.assertEqual(reason, "end_turn")
        self.assertEqual(len(calls), 2)
        # Call 1: Tier 1 in-place compaction resumed the old chat in its original mode ("task") without touching --model.
        self.assertTrue(calls[0]["internal"])
        self.assertEqual(calls[0]["resume"], "https://gemini.google.com/app/1111222233334444")
        self.assertEqual(calls[0]["argv"][calls[0]["argv"].index("--mode") + 1], "task")
        self.assertIn("--task", calls[0]["argv"])
        self.assertNotIn("--model", calls[0]["argv"])
        # Call 2: Fresh chat in new mode ("chat") seeded with compacted summary (analysis stripped).
        self.assertFalse(calls[1]["internal"])
        self.assertIsNone(calls[1]["resume"])
        self.assertIn("[Compacted Session Context]", calls[1]["lead"])
        self.assertIn("Finish all 3 phases.", calls[1]["lead"])
        self.assertNotIn("thinking", calls[1]["lead"])
        m_archive.assert_called_once_with(s, "https://gemini.google.com/app/1111222233334444")
        self.assertEqual(s.compacted_through_qid, "q1")
        self.assertTrue(runner.compaction_path(s).is_file())

    def test_tier2_auto_chat_fallback_on_dead_chat_resume_failure(self) -> None:
        qids = [f"q{i}" for i in range(1, 7)]
        for qid in qids:
            self._write_turn(qid, f"User turn {qid}", f"Assistant reply {qid}")
        s = runner.Session(
            id="comp-tier2-1",
            cwd=str(self.ws),
            mode="task",
            model="neon",
            started=True,
            chat="https://gemini.google.com/app/dead000011112222",
            chat_account="owner@example.com",
            chat_mode="task",
            chat_turns=6,
            qids=qids,
        )
        s.save()
        calls: list[dict] = []

        async def fake_run(session, argv, start, text, window, sink, **kwargs):
            calls.append({"argv": list(argv), "text": text, "internal": kwargs.get("internal", False), "resume": kwargs.get("resume")})
            if kwargs.get("resume") == "https://gemini.google.com/app/dead000011112222":
                return "end_turn", 1, ["resume failed"], ""
            if kwargs.get("internal"):
                return "end_turn", 0, [], "<summary>## Completed Work\nRecovered turns q1..q6 cleanly.</summary>"
            lead = runner.history_note(session)
            calls[-1]["lead"] = lead
            await sink.answer("Resumed cleanly", "https://gemini.google.com/app/9999888877776666")
            return "end_turn", 0, [], "Resumed cleanly"

        sink = RecordingSink()
        with mock.patch.object(runner, "_run", side_effect=fake_run), \
             mock.patch.object(runner, "_archive_chat") as m_archive, \
             mock.patch.object(config, "auto_compact_enabled", return_value=True), \
             mock.patch.object(config, "compact_min_uncompacted_turns", return_value=4), \
             mock.patch.dict(os.environ, {}, clear=False):
            reason = asyncio.run(runner.run_turn(s, "Continue work", sink, persistent_chat=True))

        self.assertEqual(reason, "end_turn")
        self.assertEqual(len(calls), 3)
        # Call 2: Tier 2 compactor defaulted to chat/auto without --task!
        tier2_argv = calls[1]["argv"]
        self.assertTrue(calls[1]["internal"])
        self.assertEqual(tier2_argv[tier2_argv.index("--mode") + 1], "chat")
        self.assertEqual(tier2_argv[tier2_argv.index("--model") + 1], "auto")
        self.assertNotIn("--task", tier2_argv)
        self.assertIn("User turn q1", calls[1]["text"])
        # Call 3: Fresh user turn got the Tier 2 compacted summary!
        self.assertIn("Recovered turns q1..q6 cleanly.", calls[2]["lead"])
        m_archive.assert_called_once()

    def test_circuit_breaker_and_usage_limit_bypass(self) -> None:
        s = runner.Session(
            id="comp-cb-1",
            cwd=str(self.ws),
            mode="task",
            model="neon",
            started=True,
            chat="https://gemini.google.com/app/aaaabbbbccccdddd",
            chat_account="owner@example.com",
            chat_mode="task",
            chat_turns=30,
            qids=["q1"],
            compact_failures=compaction.MAX_CONSECUTIVE_FAILURES,
        )
        sink = RecordingSink()
        with mock.patch.object(runner, "_run") as m_run, \
             mock.patch.object(config, "auto_compact_enabled", return_value=True):
            outcome, summary = asyncio.run(runner.compact_session(s, sink, reason="max_turns"))
        self.assertEqual((outcome, summary), ("skipped", ""))
        m_run.assert_not_called()

        # Usage limit (code 7) during Tier 1 must NOT fall through to Tier 2.
        s.compact_failures = 0
        s.qids = [f"q{i}" for i in range(1, 8)]
        call_count = 0

        async def fake_limit_run(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return "end_turn", runner.USAGE_LIMIT_EXIT, ["limit"], ""

        with mock.patch.object(runner, "_run", side_effect=fake_limit_run), \
             mock.patch.object(config, "auto_compact_enabled", return_value=True):
            outcome, summary = asyncio.run(runner.compact_session(s, sink, reason="max_turns"))
        self.assertEqual((outcome, summary), ("failed", ""))
        self.assertEqual(call_count, 1)

    def test_manual_compact_command_with_focus_empty_and_failure(self) -> None:
        self.assertEqual(runner.extract_compact_command("/compact"), (True, ""))
        self.assertEqual(runner.extract_compact_command("  /compact focus on API diff  "), (True, "focus on API diff"))
        self.assertEqual(runner.extract_compact_command("regular prompt"), (False, "regular prompt"))

        # 1. Empty session returns clean notice without invoking bridge.
        empty_s = runner.Session(id="comp-man-empty", cwd=str(self.ws))
        sink_empty = RecordingSink()
        with mock.patch.object(runner, "_run") as m_run:
            reason = asyncio.run(runner.run_turn(empty_s, "/compact", sink_empty, persistent_chat=True))
        self.assertEqual(reason, "end_turn")
        m_run.assert_not_called()
        self.assertIn("Nothing to compact", sink_empty.answers[0][0])

        # 2. Manual /compact [focus] compacts in-place, archives old chat, and prints summary.
        self._write_turn("q1", "Build compaction", "Phase 1 done")
        s = runner.Session(
            id="comp-man-ok",
            cwd=str(self.ws),
            mode="task",
            model="neon",
            started=True,
            chat="https://gemini.google.com/app/1234123412341234",
            chat_account="owner@example.com",
            chat_mode="task",
            chat_turns=8,
            qids=["q1"],
        )
        s.save()
        seen_prompts: list[str] = []

        async def fake_run(session, argv, start, text, window, sink, **kwargs):
            seen_prompts.append(text)
            return "end_turn", 0, [], "<summary>## Primary Request\nPreserve DB schema decisions.</summary>"

        sink_ok = RecordingSink()
        with mock.patch.object(runner, "_run", side_effect=fake_run), \
             mock.patch.object(runner, "_archive_chat") as m_archive:
            reason = asyncio.run(runner.run_turn(s, "/compact Preserve DB schema decisions", sink_ok, persistent_chat=True))
        self.assertEqual(reason, "end_turn")
        self.assertIn("Preserve DB schema decisions", seen_prompts[0])
        self.assertIn("Context compacted.", sink_ok.answers[0][0])
        self.assertIn("Preserve DB schema decisions.", sink_ok.answers[0][0])
        self.assertIsNone(s.chat)
        self.assertEqual(s.chat_turns, 0)
        m_archive.assert_called_once_with(s, "https://gemini.google.com/app/1234123412341234")

        # 3. Failed manual /compact keeps the live Gemini chat intact.
        s_fail = runner.Session(
            id="comp-man-fail",
            cwd=str(self.ws),
            mode="task",
            model="neon",
            started=True,
            chat="https://gemini.google.com/app/9876987698769876",
            chat_account="owner@example.com",
            chat_mode="task",
            chat_turns=8,
            qids=["q1"],
        )
        s_fail.save()
        sink_fail = RecordingSink()

        async def fake_fail(*args, **kwargs):
            return "end_turn", 1, ["boom"], ""

        with mock.patch.object(runner, "_run", side_effect=fake_fail):
            reason = asyncio.run(runner.run_turn(s_fail, "/compact", sink_fail, persistent_chat=True))
        self.assertEqual(reason, "end_turn")
        self.assertEqual(s_fail.chat, "https://gemini.google.com/app/9876987698769876")
        self.assertIn("keeping your current Gemini thread intact", sink_fail.answers[0][0])

    def test_build_transcript_preserves_new_pinned_goals_after_prior_summary(self) -> None:
        state_dir = self.ws / config.STATE_FOLDER
        (state_dir / "questions").mkdir(parents=True, exist_ok=True)
        (state_dir / "answers").mkdir(parents=True, exist_ok=True)
        (state_dir / "questions" / "q1.md").write_text("Old already-compacted pinned goal", encoding="utf-8")
        (state_dir / "questions" / "q5.md").write_text("NEW post-checkpoint requirement: keep OAuth backward compatible", encoding="utf-8")
        (state_dir / "answers" / "q5.md").write_text("Noted.", encoding="utf-8")
        (state_dir / "questions" / "q6.md").write_text("Big delegate reply follow-up", encoding="utf-8")
        (state_dir / "answers" / "q6.md").write_text("Y" * 2400, encoding="utf-8")
        s = runner.Session(
            id="comp-pin-post-summary",
            cwd=str(self.ws),
            qids=["q1", "q5", "q6"],
            pinned_qids=["q1", "q5"],
            compacted_through_qid="q1",
        )
        prompt = compaction.build_transcript_prompt(
            s,
            prior_summary="## Primary Request, User Goals & Stopping Criteria\nOld summary",
            plan_block="",
            qids=["q5", "q6"],
            budget=2000,
        )
        self.assertIn("[Pinned User Goals (from omitted earlier turns)]", prompt)
        self.assertIn("NEW post-checkpoint requirement: keep OAuth backward compatible", prompt)
        self.assertNotIn("Old already-compacted pinned goal", prompt)

    def test_strip_injected_history_preserves_actual_user_prompt(self) -> None:
        state_dir = self.ws / config.STATE_FOLDER
        (state_dir / "questions").mkdir(parents=True, exist_ok=True)
        (state_dir / "answers").mkdir(parents=True, exist_ok=True)
        s = runner.Session(
            id="comp-strip-lead",
            cwd=str(self.ws),
            qids=["q1"],
            pinned_qids=["q1"],
        )
        compaction.write_summary(s, "## Completed Work, Files & Repo State\n" + ("context " * 400), through_qid="q1")
        lead = runner.history_note(s)
        self.assertGreater(len(lead), 2000)
        self.assertTrue(lead.endswith(f"\n\n{compaction.USER_PROMPT_MARKER}\n"))

        actual_prompt = "Fix the race condition in session rollover."
        (state_dir / "questions" / "q2.md").write_text(lead + actual_prompt, encoding="utf-8")
        (state_dir / "answers" / "q2.md").write_text("Done.", encoding="utf-8")
        s.qids.append("q2")

        transcript = compaction.build_transcript_prompt(
            s,
            prior_summary=runner.read_compaction_summary(s),
            plan_block="",
            qids=["q2"],
        )
        self.assertIn(f"User: {actual_prompt}", transcript)
        self.assertEqual(compaction.strip_injected_history(lead + actual_prompt), actual_prompt)

    def test_write_summary_oserror_fails_open_without_blocking_turn(self) -> None:
        s = runner.Session(
            id="comp-write-oserr",
            cwd=str(self.ws),
            mode="task",
            model="neon",
            started=True,
            chat="https://gemini.google.com/app/5555666677778888",
            chat_account="owner@example.com",
            chat_mode="task",
            chat_turns=30,
            qids=["q1", "q2", "q3", "q4", "q5"],
        )
        s.save()
        sink = RecordingSink()
        calls: list[dict] = []

        async def fake_run(session, argv, offset, text, window, sink_arg, **kwargs):
            calls.append({"internal": kwargs.get("internal", False), "resume": kwargs.get("resume")})
            if kwargs.get("internal"):
                return (
                    "end_turn",
                    0,
                    [],
                    "<summary>## Primary Request, User Goals & Stopping Criteria\nKeep going cleanly.</summary>",
                )
            await sink_arg.answer("Turn completed despite unwritable compaction dir.", "https://gemini.google.com/app/newchat")
            return "end_turn", 0, [], "Turn completed despite unwritable compaction dir."

        with mock.patch.object(runner, "_run", side_effect=fake_run), \
             mock.patch.object(compaction, "write_summary", side_effect=OSError("Permission denied")):
            reason = asyncio.run(runner.run_turn(s, "Continue working", sink, persistent_chat=True))

        self.assertEqual(reason, "end_turn")
        # Tier 1 hit OSError on disk write, failed open immediately (no wasted Tier 2), and user turn still ran.
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0]["internal"])
        self.assertFalse(calls[1]["internal"])
        self.assertEqual(s.compact_failures, 1)
        self.assertEqual(len(sink.answers), 1)
        self.assertIn("Turn completed despite unwritable compaction dir.", sink.answers[0][0])

    def test_history_note_zero_budget_single_marker_and_documented_keys(self) -> None:
        s = runner.Session(id="comp-zero-budget", cwd=str(self.ws), qids=["q1", "q2"])
        compaction.write_summary(s, "## Primary Request, User Goals & Stopping Criteria\nKeep shipping.", through_qid="q1")
        with mock.patch.object(config, "history_chars", return_value=0):
            note = runner.history_note(s)
        self.assertEqual(note.count(compaction.USER_PROMPT_MARKER), 1)
        self.assertEqual(compaction.strip_injected_history(note + "Actual question"), "Actual question")

        doc_keys = {k for k, _ in config.documented_keys()}
        for expected in (
            "AGY_GEMINI_AUTO_COMPACT",
            "AGY_GEMINI_COMPACT_MODE",
            "AGY_GEMINI_COMPACT_MODEL",
            "AGY_GEMINI_COMPACT_MIN_TURNS",
            "AGY_GEMINI_COMPACT_MAX_TOKENS",
            "AGY_GEMINI_COMPACT_MAX_TOOL_CALLS",
            "AGY_GEMINI_COMPACT_MAX_DOM_CHARS",
            "AGY_GEMINI_COMPACT_SOFT_RATIO",
            "AGY_GEMINI_COMPACT_IDLE_MINUTES",
        ):
            self.assertIn(expected, doc_keys)

    def test_git_exclude_compactions_cancel_without_proc_and_long_pinned_prompt(self) -> None:
        from agy_gemini.runtime import bridge

        # 1. _ensure_git_exclude adds compactions/ to both fresh and legacy exclude files.
        excl = self.tmp / "exclude"
        excl.write_text(f"\n# agy-gemini bridge\n/{config.STATE_FOLDER}/questions/\n", encoding="utf-8")
        with mock.patch.object(bridge, "_git_exclude_path", return_value=excl):
            bridge._ensure_git_exclude(self.ws)
        self.assertIn(f"/{config.STATE_FOLDER}/compactions/", excl.read_text(encoding="utf-8"))

        # 2. cancel() marks session.cancelled even when no subprocess is currently attached.
        s = runner.Session(id="comp-cancel-gap", cwd=str(self.ws))
        runner.cancel(s)
        self.assertTrue(s.cancelled)

        # 3. Long pinned prompt (>2000 chars) is preserved up to 6000 chars in transcript prompt.
        state_dir = self.ws / config.STATE_FOLDER
        (state_dir / "questions").mkdir(parents=True, exist_ok=True)
        (state_dir / "answers").mkdir(parents=True, exist_ok=True)
        long_req = ("A" * 2500) + " FINAL_REQUIREMENT_MARKER"
        (state_dir / "questions" / "q1.md").write_text(long_req, encoding="utf-8")
        (state_dir / "answers" / "q1.md").write_text("Understood.", encoding="utf-8")
        s_pin = runner.Session(id="comp-long-pin", cwd=str(self.ws), qids=["q1"], pinned_qids=["q1"])
        transcript = compaction.build_transcript_prompt(s_pin, prior_summary="", plan_block="", qids=["q1"])
        self.assertIn("FINAL_REQUIREMENT_MARKER", transcript)

    def test_hybrid_pressure_estimation_soft_hard_watermarks_and_rollover(self) -> None:
        # 1. Default thresholds match 600k tokens, 200 tools, 180k DOM, 30 turns, 80% soft, 15m idle.
        self.assertEqual(config.compact_max_tokens(), 600_000)
        self.assertEqual(config.compact_max_tool_calls(), 200)
        self.assertEqual(config.compact_max_dom_chars(), 180_000)
        self.assertAlmostEqual(config.compact_soft_ratio(), 0.80)
        self.assertAlmostEqual(config.compact_idle_minutes(), 15.0)

        # 2. estimate_turn_tokens accounts for text, MCP payloads, tool overhead, attachments, and non-MCP time.
        heavy = compaction.estimate_turn_tokens(
            prompt_chars=4_000, answer_chars=4_000, tool_calls=10, tool_chars=35_000, elapsed_s=180.0, attachments=2,
        )
        # 2000 text + 10000 tool payload + 12000 tool overhead + 3000 attachments (no non-MCP bonus since tool_calls > 2)
        self.assertEqual(heavy, 27_000)
        non_mcp = compaction.estimate_turn_tokens(
            prompt_chars=400, answer_chars=400, tool_calls=0, tool_chars=0, elapsed_s=105.0,
        )
        # 200 text + (105 - 45) * 150 = 9200
        self.assertEqual(non_mcp, 9_200)

        # 3. Soft zone (80%..99%): respects min turns, active plan, delegate callbacks, and idle gap.
        now = 1_700_000_000.0
        s = runner.Session(
            id="comp-hybrid", cwd=str(self.ws), mode="task", started=True,
            chat="https://gemini.google.com/app/aaaa1111bbbb2222", chat_account="u@example.com",
            chat_mode="task", chat_turns=1, chat_est_tokens=504_000, last_turn_ts=now - 60.0,
        )
        # Turn 1 in yellow zone (84%) does not soft-compact.
        trig, reason, p = compaction.should_auto_compact(s, now=now, is_delegate_fn=runner.is_delegate_callback)
        self.assertFalse(trig)
        self.assertEqual(p.zone, "yellow")
        self.assertEqual(p.dominant, "tokens")

        # Turn 3 in yellow zone with in_progress plan and recent turn -> waits.
        s.chat_turns = 3
        s.plan = [{"content": "Debug parser", "status": "in_progress", "priority": "high"}]
        trig, _, _ = compaction.should_auto_compact(s, now=now, is_delegate_fn=runner.is_delegate_callback)
        self.assertFalse(trig)

        # Same state but 20-minute idle gap -> triggers soft_tokens.
        s.last_turn_ts = now - 20 * 60.0
        trig, reason, _ = compaction.should_auto_compact(s, now=now, is_delegate_fn=runner.is_delegate_callback)
        self.assertTrue(trig)
        self.assertEqual(reason, "soft_tokens")

        # Delegate callback suppresses soft compaction even when idle.
        trig, _, _ = compaction.should_auto_compact(
            s, incoming_text='Delegated task "review" finished.', now=now, is_delegate_fn=runner.is_delegate_callback,
        )
        self.assertFalse(trig)

        # Plan completed -> triggers soft_tokens even with recent turn.
        s.last_turn_ts = now - 30.0
        s.plan = [{"content": "Debug parser", "status": "completed", "priority": "high"}]
        trig, reason, _ = compaction.should_auto_compact(s, now=now, is_delegate_fn=runner.is_delegate_callback)
        self.assertTrue(trig)
        self.assertEqual(reason, "soft_tokens")

        # 4. Hard cap (>=100%) triggers unconditionally even with active plan and delegate callback.
        s.plan = [{"content": "Debug parser", "status": "in_progress", "priority": "high"}]
        s.chat_tool_calls = 208  # 104% > 84% tokens
        trig, reason, p = compaction.should_auto_compact(
            s, incoming_text='Delegated task "review" finished.', now=now, is_delegate_fn=runner.is_delegate_callback,
        )
        self.assertTrue(trig)
        self.assertEqual(reason, "hard_tool_calls")
        self.assertEqual(p.zone, "red")
        self.assertIn("104%", compaction.format_pressure_line(p))
        self.assertIn("208/200", compaction.format_pressure_line(p))
        self.assertIn("tools=208/200", compaction.format_pressure_log(p))

        # 5. End-to-end run_turn triggers compaction on hard_tokens, resets counters, and emits usage_update.
        self._write_turn("q1", "Build hybrid compaction", "Implemented phase 1")
        s_run = runner.Session(
            id="comp-hybrid-run", cwd=str(self.ws), mode="task", started=True,
            chat="https://gemini.google.com/app/cccc3333dddd4444", chat_account="u@example.com",
            chat_mode="task", chat_turns=4, chat_est_tokens=610_000, chat_tool_calls=95,
            chat_dom_chars=180_000, qids=["q1"],
        )
        usage_events: list[compaction.ContextPressure] = []

        class UsageSink(RecordingSink):
            async def usage_update(self, pressure: compaction.ContextPressure) -> None:
                usage_events.append(pressure)

        calls: list[dict] = []

        async def fake_run(session, argv, start, text, window, sink_arg, **kwargs):
            calls.append({"internal": kwargs.get("internal"), "resume": kwargs.get("resume")})
            if kwargs.get("internal"):
                return "end_turn", 0, [], "<summary>\n## Completed Work, Files & Repo State\nPhase 1 done.\n</summary>"
            session.chat = "https://gemini.google.com/app/eeee5555ffff6666"
            session.chat_turns = 1
            session.chat_est_tokens = 35_000
            await sink_arg.answer("Resumed cleanly.", session.chat)
            return "end_turn", 0, [], "Resumed cleanly."

        sink = UsageSink()
        with mock.patch.object(runner, "_run", side_effect=fake_run), \
             mock.patch.object(config, "auto_compact_enabled", return_value=True):
            stop_reason = asyncio.run(runner.run_turn(s_run, "Next step", sink, persistent_chat=True))
        self.assertEqual(stop_reason, "end_turn")
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0]["internal"])
        self.assertIsNone(calls[1]["resume"])
        self.assertTrue(any(u.est_tokens == 0 and u.tool_calls == 0 for u in usage_events))

    def test_terminal_sink_usage_update_and_soft_trigger_failure_preserves_chat(self) -> None:
        from agy_gemini.cli.main import TerminalSink

        # 1. TerminalSink handles usage_update during runner.run_turn without AttributeError.
        s_cli = runner.Session(
            id="comp-cli-sink", cwd=str(self.ws), mode="task", started=True,
            chat="https://gemini.google.com/app/1111aaaa2222bbbb", chat_account="u@example.com",
            chat_mode="task", chat_turns=4, chat_est_tokens=610_000, qids=["q1"],
        )
        self._write_turn("q1", "Initial CLI prompt", "Initial CLI answer")
        cli_sink = TerminalSink(quiet=True)

        async def fake_cli_run(session, argv, start, text, window, sink_arg, **kwargs):
            if kwargs.get("internal"):
                return "end_turn", 0, [], "<summary>\n## Completed Work\nDone.\n</summary>"
            await sink_arg.usage_update(compaction.compute_pressure(session))
            return "end_turn", 0, [], "CLI OK"

        with mock.patch.object(runner, "_run", side_effect=fake_cli_run), \
             mock.patch.object(config, "auto_compact_enabled", return_value=True):
            res = asyncio.run(runner.run_turn(s_cli, "Follow up", cli_sink, persistent_chat=True))
        self.assertEqual(res, "end_turn")

        # 2. Soft trigger whose compaction is skipped/failed preserves session.chat and does NOT roll over.
        orig_chat = "https://gemini.google.com/app/3333cccc4444dddd"
        s_soft = runner.Session(
            id="comp-soft-skip", cwd=str(self.ws), mode="task", started=True,
            chat=orig_chat, chat_account="u@example.com", chat_mode="task",
            chat_turns=4, chat_est_tokens=510_000, compact_failures=compaction.MAX_CONSECUTIVE_FAILURES,
            last_turn_ts=time.time() - 3600.0, qids=["q1"],
        )
        seen_resumes: list[str | None] = []

        async def fake_soft_run(session, argv, start, text, window, sink_arg, **kwargs):
            seen_resumes.append(kwargs.get("resume"))
            return "end_turn", 0, [], "Kept chat"

        with mock.patch.object(runner, "_run", side_effect=fake_soft_run), \
             mock.patch.object(config, "auto_compact_enabled", return_value=True):
            res = asyncio.run(runner.run_turn(s_soft, "Continue", RecordingSink(), persistent_chat=True))
        self.assertEqual(res, "end_turn")
        self.assertEqual(seen_resumes, [orig_chat])
        self.assertEqual(s_soft.chat, orig_chat)

        # 3. auto_compact_enabled=False: soft_* does NOT roll over, hard_* rolls over without compacting.
        s_off_soft = runner.Session(
            id="comp-off-soft", cwd=str(self.ws), mode="task", started=True,
            chat=orig_chat, chat_account="u@example.com", chat_mode="task",
            chat_turns=4, chat_est_tokens=510_000, last_turn_ts=time.time() - 3600.0, qids=["q1"],
        )
        seen_off_soft: list[str | None] = []

        async def fake_off_soft(session, argv, start, text, window, sink_arg, **kwargs):
            seen_off_soft.append(kwargs.get("resume"))
            return "end_turn", 0, [], "OK"

        with mock.patch.object(runner, "_run", side_effect=fake_off_soft), \
             mock.patch.object(config, "auto_compact_enabled", return_value=False):
            asyncio.run(runner.run_turn(s_off_soft, "Continue", RecordingSink(), persistent_chat=True))
        self.assertEqual(seen_off_soft, [orig_chat])

        s_off_hard = runner.Session(
            id="comp-off-hard", cwd=str(self.ws), mode="task", started=True,
            chat=orig_chat, chat_account="u@example.com", chat_mode="task",
            chat_turns=4, chat_est_tokens=620_000, qids=["q1"],
        )
        seen_off_hard: list[tuple[bool, str | None]] = []

        async def fake_off_hard(session, argv, start, text, window, sink_arg, **kwargs):
            seen_off_hard.append((bool(kwargs.get("internal")), kwargs.get("resume")))
            return "end_turn", 0, [], "OK"

        with mock.patch.object(runner, "_run", side_effect=fake_off_hard), \
             mock.patch.object(config, "auto_compact_enabled", return_value=False):
            asyncio.run(runner.run_turn(s_off_hard, "Continue", RecordingSink(), persistent_chat=True))
        self.assertEqual(seen_off_hard, [(False, None)])

    def test_telemetry_plumbing_config_edge_cases_and_stale_session_reset(self) -> None:
        from agy_gemini.runtime import chats

        # 1. _float_setting rejects nan/inf, clamps negative, and soft_ratio clamps >1.0.
        with mock.patch.object(config, "child_env", return_value={
            "AGY_GEMINI_COMPACT_SOFT_RATIO": "nan",
            "AGY_GEMINI_COMPACT_IDLE_MINUTES": "inf",
        }):
            self.assertAlmostEqual(config.compact_soft_ratio(), 0.80)
            self.assertAlmostEqual(config.compact_idle_minutes(), 15.0)
        with mock.patch.object(config, "child_env", return_value={
            "AGY_GEMINI_COMPACT_SOFT_RATIO": "1.5",
            "AGY_GEMINI_COMPACT_IDLE_MINUTES": "-5",
        }):
            self.assertAlmostEqual(config.compact_soft_ratio(), 1.0)
            self.assertAlmostEqual(config.compact_idle_minutes(), 0.0)

        # 2. Disabling all 4 signals yields ratio=0 and never triggers compaction.
        s_dis = runner.Session(
            id="comp-disabled", cwd=str(self.ws), chat="https://gemini.google.com/app/5555eeee6666ffff",
            chat_turns=99, chat_est_tokens=999_999, chat_tool_calls=999, chat_dom_chars=999_999,
        )
        with mock.patch.object(config, "compact_max_tokens", return_value=0), \
             mock.patch.object(config, "compact_max_tool_calls", return_value=0), \
             mock.patch.object(config, "compact_max_dom_chars", return_value=0), \
             mock.patch.object(config, "max_turns_per_chat", return_value=0):
            trig, reason, pressure = compaction.should_auto_compact(s_dis)
        self.assertFalse(trig)
        self.assertEqual(reason, "")
        self.assertEqual(pressure.percent, 0)
        self.assertEqual(pressure.ratios, {})

        # 3. Legacy session JSON without new pressure fields loads with zero defaults.
        config.SESS_DIR.mkdir(parents=True, exist_ok=True)
        legacy_id = "comp-legacy-json"
        legacy_path = config.SESS_DIR / f"{legacy_id}.json"
        legacy_path.write_text(json.dumps({
            "id": legacy_id, "cwd": str(self.ws), "mode": "task", "started": True,
            "chat": "https://gemini.google.com/app/7777aaaa8888bbbb", "chat_turns": 5,
        }), encoding="utf-8")
        loaded = runner.Session.load(legacy_id, str(self.ws))
        self.assertEqual(loaded.chat_est_tokens, 0)
        self.assertEqual(loaded.chat_tool_calls, 0)
        self.assertEqual(loaded.chat_dom_chars, 0)
        self.assertEqual(loaded.last_turn_ts, 0.0)

        # 4. enqueue_stale_sessions resets pressure counters when clearing an expired chat.
        stale_id = "comp-stale-reset"
        stale_path = config.SESS_DIR / f"{stale_id}.json"
        stale_path.write_text(json.dumps({
            "id": stale_id, "cwd": str(self.ws), "mode": "task", "chat_mode": "task",
            "chat": "https://gemini.google.com/app/9999cccc0000dddd",
            "chat_turns": 12, "chat_est_tokens": 320_000, "chat_tool_calls": 65, "chat_dom_chars": 140_000,
        }), encoding="utf-8")
        old_ts = time.time() - (40 * 86400)
        os.utime(stale_path, (old_ts, old_ts))
        chats.enqueue_stale_sessions(ttl_hours=24)
        updated = json.loads(stale_path.read_text(encoding="utf-8"))
        self.assertIsNone(updated["chat"])
        self.assertEqual(updated["chat_turns"], 0)
        self.assertEqual(updated["chat_est_tokens"], 0)
        self.assertEqual(updated["chat_tool_calls"], 0)
        self.assertEqual(updated["chat_dom_chars"], 0)
        self.assertEqual(updated["chat_mode"], "")

        # 5. tail_activity prefers args_chars/result_chars over truncated previews, falls back, and ignores bools.
        sid = "comp-tail-stats"
        records = [
            {"id": "c1", "tool": "read_file", "phase": "start", "args": {"session_id": sid, "path": "a.py"}, "args_chars": 5000},
            {"id": "c1", "tool": "read_file", "phase": "end", "ok": True, "preview": "short", "result_chars": 12000},
            {"id": "c2", "tool": "edit_file", "phase": "start", "args": {"session_id": sid, "x": "abc"}, "args_chars": True},
            {"id": "c2", "tool": "edit_file", "phase": "end", "ok": True, "preview": "1234567890", "result_chars": False},
        ]
        self.activity.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        s_tail = runner.Session(id=sid, cwd=str(self.ws))
        stats = {"tool_calls": 0, "tool_chars": 0}
        stop = asyncio.Event()
        stop.set()
        with mock.patch.object(config, "activity_path", return_value=self.activity):
            asyncio.run(runner.tail_activity(s_tail, 0, stop, RecordingSink(), stats=stats))
        self.assertEqual(stats["tool_calls"], 2)
        expected_c2_args = len(json.dumps({"session_id": sid, "x": "abc"}, ensure_ascii=False))
        self.assertEqual(stats["tool_chars"], 5000 + 12000 + expected_c2_args + 10)

        # 6. MCP server _tool_begin and safe() log full args_chars/result_chars beyond 4k/2k truncation.
        from agy_gemini.mcp import server as mcp_server

        logged: list[dict] = []

        @mcp_server.safe
        def _big_tool(payload: str = "") -> str:
            return "R" * 5000

        with mock.patch.object(mcp_server, "activity", side_effect=lambda **kw: logged.append(kw)):
            _big_tool(payload="A" * 6000)
        start_ev = next(e for e in logged if e.get("phase") == "start")
        end_ev = next(e for e in logged if e.get("phase") == "end")
        self.assertEqual(len(start_ev["args"]["payload"]), 4000)
        self.assertGreater(start_ev["args_chars"], 6000)
        self.assertEqual(len(end_ev["preview"]), 2000)
        self.assertEqual(end_ev["result_chars"], 5000)

    def test_tail_activity_emits_throttled_live_usage_without_mutating_session(self) -> None:
        sid = "comp-live-usage"
        s = runner.Session(
            id=sid, cwd=str(self.ws), mode="task",
            chat_turns=1, chat_est_tokens=50_000, chat_tool_calls=4, chat_dom_chars=12_000,
        )
        usage_events: list[compaction.ContextPressure] = []

        class LiveUsageSink(RecordingSink):
            async def usage_update(self, pressure: compaction.ContextPressure) -> None:
                usage_events.append(pressure)

        stats = {"tool_calls": 0, "tool_chars": 0}
        live_ctx = {
            "base_tokens": 50_000,
            "base_tool_calls": 4,
            "base_dom_chars": 12_000,
            "turns": 2,
            "prompt_chars": 4_000,
            "attachments": 0,
        }
        self.activity.write_text("", encoding="utf-8")

        async def scenario() -> None:
            stop = asyncio.Event()
            task = asyncio.create_task(
                runner.tail_activity(
                    s, 0, stop, LiveUsageSink(),
                    stats=stats, live_usage=live_ctx, live_usage_interval=0.05,
                )
            )
            await asyncio.sleep(0.03)
            # Initial turn-start emission: 50_000 + 4_000/4 = 51_000, tool_calls=4, turns=2.
            self.assertEqual(len(usage_events), 1)
            self.assertEqual(usage_events[0].est_tokens, 51_000)
            self.assertEqual(usage_events[0].tool_calls, 4)
            self.assertEqual(usage_events[0].turns, 2)

            # Write a burst of 2 tool calls; throttled flush emits updated total without mutating session.
            burst = [
                {"id": "t1", "tool": "read_file", "phase": "start", "args": {"session_id": sid}, "args_chars": 700},
                {"id": "t1", "tool": "read_file", "phase": "end", "ok": True, "result_chars": 6300},
                {"id": "t2", "tool": "edit_file", "phase": "start", "args": {"session_id": sid}, "args_chars": 1400},
                {"id": "t2", "tool": "edit_file", "phase": "end", "ok": True, "result_chars": 2100},
            ]
            with self.activity.open("a", encoding="utf-8") as f:
                for rec in burst:
                    f.write(json.dumps(rec) + "\n")
            await asyncio.sleep(0.25)
            stop.set()
            await task

        with mock.patch.object(config, "activity_path", return_value=self.activity):
            asyncio.run(scenario())

        # Expected: 50_000 base + 1_000 prompt + (10_500 / 3.5 = 3_000) + (2 * 1_200 = 2_400) = 56_400.
        self.assertGreaterEqual(len(usage_events), 2)
        self.assertEqual(usage_events[-1].est_tokens, 56_400)
        self.assertEqual(usage_events[-1].tool_calls, 6)
        self.assertEqual(usage_events[-1].dom_chars, 12_000)
        # Session persisted fields remain untouched mid-turn.
        self.assertEqual(s.chat_est_tokens, 50_000)
        self.assertEqual(s.chat_tool_calls, 4)
        self.assertEqual(s.chat_turns, 1)

    def test_resume_failed_logs_pre_rollover_pressure(self) -> None:
        for i in range(1, 6):
            self._write_turn(f"q{i}", f"User turn {i}", f"Assistant reply {i}")
        orig_chat = "https://gemini.google.com/app/dead1111beef2222"
        s = runner.Session(
            id="comp-resume-fail-log", cwd=str(self.ws), mode="task", started=True,
            chat=orig_chat, chat_account="u@example.com", chat_mode="task",
            chat_turns=5, chat_est_tokens=240_000, chat_tool_calls=64, chat_dom_chars=42_000,
            qids=[f"q{i}" for i in range(1, 6)],
        )
        debug_lines: list[str] = []
        calls: list[dict] = []

        async def fake_run(session, argv, start, text, window, sink_arg, **kwargs):
            calls.append({"internal": bool(kwargs.get("internal")), "resume": kwargs.get("resume"), "chat": session.chat})
            if len(calls) == 1:
                return "end_turn", 1, ["resume failed"], ""
            if kwargs.get("internal"):
                return "end_turn", 0, [], "<summary>\n## Completed Work, Files & Repo State\nCaptured pre-rollover state.\n</summary>"
            await sink_arg.answer("Recovered on fresh thread.", None)
            return "end_turn", 0, [], "Recovered on fresh thread."

        with mock.patch.object(runner, "_run", side_effect=fake_run), \
             mock.patch.object(config, "auto_compact_enabled", return_value=True), \
             mock.patch.object(config, "debug", side_effect=debug_lines.append):
            stop_reason = asyncio.run(runner.run_turn(s, "Next turn", RecordingSink(), persistent_chat=True))

        self.assertEqual(stop_reason, "end_turn")
        self.assertEqual(len(calls), 3)
        # Dead chat is cleared before compaction runs so cancellation cannot strand a broken resume URL.
        self.assertTrue(calls[1]["internal"])
        self.assertIsNone(calls[1]["chat"])
        compact_logs = [line for line in debug_lines if "compacted sid=comp-resume-fail-log" in line and "reason=resume_failed" in line]
        self.assertEqual(len(compact_logs), 1)
        self.assertIn("tok=240000/600000", compact_logs[0])
        self.assertIn("tools=64/200", compact_logs[0])
        self.assertIn("turns=5/30", compact_logs[0])


if __name__ == "__main__":
    unittest.main()
