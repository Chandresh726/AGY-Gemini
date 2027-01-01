"""Turn runner shared by the ACP agent and the terminal CLI."""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
import threading
import time
from pathlib import Path

from agy_gemini.browser import chrome, usage
from agy_gemini.core import accounts, config, winplat
from agy_gemini.runtime import activity, chats, compaction, pool, skills
from agy_gemini.runtime.activity import (  # noqa: F401
    ABS_PATH,
    INBOX_TOOLS,
    LIVE_USAGE_MIN_INTERVAL_S,
    active_runs,
    evidence_paths,
    is_plumbing,
    under,
)
from agy_gemini.runtime.activity import activity_offset as _activity_offset
from agy_gemini.runtime.session import (  # noqa: F401
    _COMPACT_CMD_PREFIX_RE,
    _DELEGATE_CALLBACK_RE,
    _NEW_CMD_PREFIX_RE,
    CHAT_BUSY_EXIT,
    COMPACTED_RECENT_KEEP,
    EXIT_HINTS,
    GOOGLE_VERIFICATION_EXIT,
    GOOGLE_VERIFICATION_HINT,
    HISTORY_KEEP,
    MAX_PINNED_QIDS,
    MAX_SAVED_QIDS,
    SAVED,
    USAGE_LIMIT_EXIT,
    Session,
    Sink,
    _slice_after_qid,
    active_qids,
    compaction_path,
    extract_compact_command,
    extract_new_chat_command,
    history_note,
    is_delegate_callback,
    load_session,
    normalize_plan_entries,
    read_compaction_summary,
    record_pinned_qid,
    reset_session_context,
    save_session,
    strip_progress,
    uncompacted_qids,
    valid_sid,
)
from agy_gemini.runtime.session import record_turn_qid as _record_turn_qid

META_PREFIX = "[agyg-meta] "
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _spawn_bg(coro) -> None:
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


def belongs_to(
    rec: dict,
    me: str,
    my_cwd: str,
    runs: dict[str, str] | None = None,
    *,
    sid: str = "",
) -> bool:
    return activity.belongs_to(rec, me, my_cwd, runs=runs, sid=sid, active_runs_fn=active_runs)


async def tail_activity(
    session: Session,
    start: int,
    stop: asyncio.Event,
    sink: Sink,
    *,
    stats: dict[str, int] | None = None,
    live_usage: dict[str, int] | None = None,
    live_usage_interval: float = LIVE_USAGE_MIN_INTERVAL_S,
) -> None:
    await activity.tail_activity(
        session,
        start,
        stop,
        sink,
        stats=stats,
        live_usage=live_usage,
        live_usage_interval=live_usage_interval,
        active_runs_fn=active_runs,
    )


def _session_acct(session: Session, account_id: str | None = None) -> accounts.AccountContext | None:
    aid = str(account_id or getattr(session, "_active_account_id", "") or session.chat_account_id or "").strip()
    return accounts.find_account(aid) if aid else None


def close_tab(
    session: Session,
    *,
    target_id: str | None = None,
    chat_url: str | None = None,
    cancelled: bool | None = None,
    close_target_only: bool = False,
    acct: accounts.AccountContext | None = None,
) -> None:
    acct_ctx = acct if acct is not None else _session_acct(session)
    tid = config.active_tab_for_run(session.run_key or "") if target_id is None else target_id
    url = session.chat if chat_url is None else chat_url
    is_cancelled = session.cancelled if cancelled is None else cancelled
    try:
        if is_cancelled and not session._stop_sent:
            session._stop_sent = True
            stopped = (
                chrome.stop_chat_tabs(url, target_id=tid, acct=acct_ctx)
                if acct_ctx is not None
                else chrome.stop_chat_tabs(url, target_id=tid)
            )
            if stopped:
                config.debug(f"clicked Stop on {stopped} tab(s) for {session.id}")
        if close_target_only:
            if tid and (chrome.close_cdp_target(tid, acct=acct_ctx) if acct_ctx is not None else chrome.close_cdp_target(tid)):
                config.debug(f"closed cancelled tab target {tid} for {session.id}")
        elif (count := (chrome.close_chat_tabs(url, acct=acct_ctx) if acct_ctx is not None else chrome.close_chat_tabs(url))):
            config.debug(f"closed {count} tab(s) for {url}")
        elif is_cancelled and tid and (chrome.close_cdp_target(tid, acct=acct_ctx) if acct_ctx is not None else chrome.close_cdp_target(tid)):
            config.debug(f"closed cancelled tab target {tid} for {session.id}")
    except (OSError, ValueError) as e:
        config.debug(f"close tab via CDP: {e}")
    try:
        if acct_ctx is not None:
            chrome.release_warm_tab(owner=session.run_key or "", acct=acct_ctx)
        else:
            chrome.release_warm_tab(owner=session.run_key or "")
    except Exception as e:
        config.debug(f"release warm tab: {e}")


def prune_idle_browser(acct: accounts.AccountContext | str | None = None) -> bool:
    if isinstance(acct, str) and acct:
        acct_ctx = accounts.find_account(acct)
        if acct_ctx is None:
            return False
    elif isinstance(acct, accounts.AccountContext):
        acct_ctx = acct
    else:
        acct_ctx = None
    tabs_lock = acct_ctx.lock_path("browser-tabs.lock") if acct_ctx is not None else (config.CACHE_DIR / "browser-tabs.lock")
    probe_lock = acct_ctx.lock_path("browser-probe.lock") if acct_ctx is not None else (config.CACHE_DIR / "browser-probe.lock")
    verify_flag = (acct_ctx.cache_dir / "verify-visible.flag") if acct_ctx is not None else (config.CACHE_DIR / "verify-visible.flag")
    if acct_ctx is not None:
        acct_ctx.cache_dir.mkdir(parents=True, exist_ok=True)
    try:
        with config.file_lock(tabs_lock):
            if acct_ctx is not None:
                if config.active_tab_targets(account_id=acct_ctx.id):
                    return False
                if any(aid == acct_ctx.id for aid in activity.active_run_accounts().values()):
                    return False
                if not accounts.is_multi_account() and active_runs():
                    return False
            elif active_runs():
                return False
            with config.file_lock(probe_lock, blocking=False):
                try:
                    from agy_gemini.browser import usage

                    if acct_ctx is not None:
                        usage.refresh_usage_if_stale(acct=acct_ctx)
                    else:
                        usage.refresh_usage_if_stale()
                except Exception as e:
                    config.debug(f"pre-prune usage refresh skipped: {e}")
                if acct_ctx is not None:
                    chrome.prune_idle_tabs(acct=acct_ctx)
                else:
                    chrome.prune_idle_tabs()
                if verify_flag.exists() and config.headless_browser_enabled():
                    is_headless = chrome.running_headless(acct=acct_ctx) if acct_ctx is not None else chrome.running_headless()
                    if is_headless is False:
                        cooldown = config.verify_visible_cooldown_seconds()
                        try:
                            flag_ts = float(verify_flag.read_text(encoding="utf-8").strip())
                        except (OSError, ValueError):
                            flag_ts = 0.0
                        if cooldown > 0 and flag_ts > 0 and (time.time() - flag_ts) < cooldown:
                            return True
                        if acct_ctx is not None:
                            chrome.stop_browser(acct=acct_ctx)
                        else:
                            chrome.stop_browser()
                    elif is_headless is None:
                        if acct_ctx is not None:
                            chrome.clear_stale_pid(acct=acct_ctx)
                        else:
                            chrome.clear_stale_pid()
                    verify_flag.unlink(missing_ok=True)
            if accounts.is_multi_account():
                pool.reap_idle_browsers()
            return True
    except (OSError, TimeoutError):
        return False


def cancel(session: Session) -> None:
    session.cancelled = True
    if session.id:
        config.mark_session_cancelled(session.id)
    if session.proc and session.proc.returncode is None:
        tid = config.active_tab_for_run(session.run_key or "")
        chat_url = session.chat
        acct_ctx = _session_acct(session)
        if (tid or chat_url) and not session._stop_sent:
            session._stop_sent = True
            abort = threading.Event()
            session._stop_abort = abort
            stop_kwargs: dict[str, object] = {"chat_url": chat_url, "target_id": tid, "abort": abort}
            if acct_ctx is not None:
                stop_kwargs["acct"] = acct_ctx
            t = threading.Thread(
                target=chrome.stop_chat_tabs,
                kwargs=stop_kwargs,
                daemon=True,
            )
            session._stop_thread = t
            t.start()
        try:
            winplat.kill_tree(session.proc.pid)
        except OSError:
            pass


def _archive_chat(session: Session, url: str | None) -> None:
    if url and chrome.conversation_id(url) and url not in session.prior_chats:
        session.prior_chats = (session.prior_chats + [url])[-10:]
    if url and config.auto_delete_chats_enabled():
        try:
            if session.chat_account_id:
                chats.enqueue_chat(
                    url,
                    account=session.chat_account or session.account or "",
                    account_id=session.chat_account_id,
                    reason="rollover",
                )
            else:
                chats.enqueue_chat(url, account=session.chat_account or session.account or "", reason="rollover")
        except OSError:
            pass


def _rollover_chat(session: Session, url: str | None, *, started: bool | None = None) -> None:
    """Archive the current Gemini chat and reset chat-specific fields before starting a fresh thread."""
    if url:
        _archive_chat(session, url)
    session.chat = session.chat_account = None
    session.chat_account_id = ""
    session.chat_mode, session.chat_turns = "", 0
    session.chat_est_tokens = 0
    session.chat_tool_calls = 0
    session.chat_dom_chars = 0
    session.last_turn_cancelled = False
    if started is not None:
        session.started = started
    session.save()


def _build_bridge_argv(
    session: Session,
    window: str,
    timeout: str,
    *,
    persistent_chat: bool,
    resume: str | None,
    mode_override: str | None = None,
    model_override: str | None = None,
    skip_model: bool = False,
    account_id: str = "",
    account_email: str = "",
) -> list[str]:
    mode = "task" if (mode_override or session.mode) == "task" else "chat"
    model = model_override or session.model
    argv = [*config.BRIDGE_CMD, "-C", session.cwd]
    if not skip_model and model:
        argv.extend(["--model", model])
    argv.extend(["--mode", mode])
    if session.id:
        argv.extend(["--session-id", session.id])
    if persistent_chat:
        argv.append("--persistent-chat")
    if mode == "task":
        argv.append("--task")
    elif not skip_model and not model_override and session.thought_level and config.model_supports_thought_level(mode, model, account_email or session.account):
        argv.extend(["--thought-level", session.thought_level])
    argv.extend(["--window", window, "--timeout", timeout])
    if account_id:
        argv.extend(["--account-id", account_id])
    if resume:
        argv.extend(["--resume-chat", resume, "--account", session.chat_account])
        if session.last_turn_cancelled:
            argv.append("--stop-if-busy")
    elif account_email:
        argv.extend(["--account", account_email])
    elif not account_id and session.account:
        argv.extend(["--account", session.account])
    if not resume and (not session.started or window == "0" or (not session.chat and bool(session.compacted_at))):
        argv.append("--new")
    return argv


async def compact_session(
    session: Session,
    sink: Sink,
    *,
    reason: str,
    focus: str = "",
    allow_in_place: bool = True,
    allow_fallback: bool = True,
    force: bool = False,
    pre_pressure: compaction.ContextPressure | None = None,
    window: str = "0",
    timeout: str | None = None,
    defer_housekeeping: bool = False,
    skip_local_health: bool = False,
) -> tuple[str, str]:
    """Run Tier 1 (in-place) and/or Tier 2 (auto-chat transcript) compaction."""
    return await compaction.run_compaction(
        session,
        sink,
        reason=reason,
        focus=focus,
        allow_in_place=allow_in_place,
        allow_fallback=allow_fallback,
        force=force,
        pre_pressure=pre_pressure,
        window=window,
        timeout=timeout,
        defer_housekeeping=defer_housekeeping,
        skip_local_health=skip_local_health,
    )


async def _post_turn_housekeeping(
    session: Session,
    *,
    cancelled: bool,
    account: str | None,
    account_id: str = "",
) -> None:
    try:
        acct_ctx = _session_acct(session, account_id)
        idle = await asyncio.to_thread(prune_idle_browser, acct_ctx) if acct_ctx is not None else await asyncio.to_thread(prune_idle_browser)
        if idle and not cancelled and config.warm_tab_enabled():
            if acct_ctx is not None:
                await asyncio.to_thread(chrome.prewarm_tab, account=account, acct=acct_ctx)
            else:
                await asyncio.to_thread(chrome.prewarm_tab, account=account)
        if idle:
            await asyncio.to_thread(chats.prune_empty_sessions)
        if config.auto_delete_chats_enabled():
            await asyncio.to_thread(chats.enqueue_stale_sessions)
            if idle and chats.pending_count() > 0:
                can_drain = (
                    await asyncio.to_thread(chats.can_auto_drain, acct=acct_ctx)
                    if acct_ctx is not None
                    else await asyncio.to_thread(chats.can_auto_drain)
                )
                if can_drain:
                    await asyncio.to_thread(chats.spawn_drain_background)
    except Exception as exc:
        config.debug(f"post-turn housekeeping: {exc}")


_BRIDGE_LOG_PREFIX_RE = re.compile(r"^\[agy-gemini \d{2}:\d{2}:\d{2}\]\s*")


def _parse_reset_until(err_tail: list[str], *, now: float | None = None) -> float | None:
    """Extract a future reset epoch timestamp from bridge stderr lines, if present."""
    ref_ts = time.time() if now is None else float(now)
    ref_dt = datetime.datetime.fromtimestamp(ref_ts, tz=datetime.UTC).astimezone()
    for raw_line in reversed(err_tail):
        # Strip the `[agy-gemini HH:MM:SS] ` log prefix so parse_reset_time() never mistakes it for a reset clock.
        body = _BRIDGE_LOG_PREFIX_RE.sub("", raw_line, count=1).strip()
        if not body:
            continue
        low = body.lower()
        if not (low.startswith("error:") or "reset" in low):
            continue
        msg = body.removeprefix("error:").strip() if low.startswith("error:") else body
        if "reset" not in msg.lower():
            continue
        iso = usage.parse_reset_time(msg, now=ref_dt)
        if not iso:
            continue
        try:
            dt = datetime.datetime.fromisoformat(iso[:-1] + "+00:00" if iso.endswith(("Z", "z")) else iso)
        except ValueError:
            continue
        if dt.tzinfo is None:
            continue
        target = dt.timestamp()
        if target > ref_ts:
            # Clamp to [60s, 7d] to guard against clock/parse anomalies.
            return max(ref_ts + 60.0, min(target, ref_ts + 7 * 86400.0))
    return None


def _effective_slot_limit(account_id: str = "") -> int:
    aid = str(account_id or "").strip().lower()
    if aid:
        acct = accounts.find_account(aid)
        if acct is not None:
            return acct.effective_max_concurrent()
    return config.max_concurrent_turns()


async def _acquire_concurrency_slot(
    session: Session,
    marker: Path,
    sink: Sink,
    *,
    account_id: str = "",
) -> bool:
    aid = str(account_id or "").strip().lower()
    limit = _effective_slot_limit(aid)
    notified = False

    def _try_acquire() -> tuple[bool, int]:
        with config.file_lock(config.CACHE_DIR / "browser-tabs.lock"):
            if limit <= 0:
                activity.write_active_run_marker(marker, session.cwd, aid)
                return True, 0
            if aid:
                run_accts = activity.active_run_accounts()
                count = sum(1 for k, v in run_accts.items() if k != session.run_key and v == aid)
            else:
                others = {k: v for k, v in active_runs().items() if k != session.run_key}
                count = len(others)
            if count < limit:
                activity.write_active_run_marker(marker, session.cwd, aid)
                return True, count
            return False, count

    while True:
        if session.cancelled:
            return False
        acquired, active_count = await asyncio.to_thread(_try_acquire)
        if acquired:
            return True
        if not notified:
            scope = f" on '{aid}'" if aid else ""
            await sink.progress(f"[agy-gemini] waiting for a free slot{scope} ({active_count}/{limit} active turns)...")
            notified = True
        await asyncio.sleep(1.0)


async def _acquire_pool_slot(
    session: Session,
    marker: Path,
    sink: Sink,
    *,
    mode: str,
    model: str,
    exclude_ids: set[str] | None = None,
    explicit_account: str = "",
) -> tuple[bool, accounts.AccountContext | None]:
    """Atomically select an eligible pool account with a free per-account concurrency slot.

    Returns ``(False, None)`` if cancelled while waiting, ``(True, ctx)`` when a slot
    was acquired on ``ctx``, or ``(True, None)`` if no candidate account exists at all.
    """
    default_limit = config.max_concurrent_turns()
    notified = False

    def _try_acquire() -> tuple[str, accounts.AccountContext | None, int]:
        with config.file_lock(config.CACHE_DIR / "browser-tabs.lock"):
            run_accts = activity.active_run_accounts()
            active_counts: dict[str, int] = {}
            for rk, acct in run_accts.items():
                if rk == session.run_key:
                    continue
                key = str(acct or "").strip().lower()
                if not key:
                    continue
                active_counts[key] = active_counts.get(key, 0) + 1
            chosen = pool.select_account(
                mode=mode,
                model=model,
                exclude_ids=exclude_ids,
                explicit_account=explicit_account,
                use_account_limits=True,
                active_counts=active_counts,
                exclude_run_key=session.run_key or "",
            )
            if chosen is not None:
                activity.write_active_run_marker(marker, session.cwd, chosen.id)
                return "acquired", chosen, 0
            if not pool.has_candidate(
                mode=mode,
                model=model,
                exclude_ids=exclude_ids,
                explicit_account=explicit_account,
            ):
                return "none", None, 0
            return "busy", None, sum(active_counts.values())

    while True:
        if session.cancelled:
            return False, None
        state, chosen, total_active = await asyncio.to_thread(_try_acquire)
        if state == "acquired":
            return True, chosen
        if state == "none":
            return True, None
        if not notified:
            await sink.progress(
                f"[agy-gemini] waiting for a free account slot ({total_active} active turns, default max {default_limit}/account)..."
            )
            notified = True
        await asyncio.sleep(1.0)


def _resolve_resumed_account_id(session: Session, *, multi: bool) -> tuple[str, str]:
    """Return ``(account_id, account_email)`` for a resumed persistent chat."""
    aid = str(session.chat_account_id or "").strip().lower()
    email = str(session.chat_account or "").strip()
    if multi and not aid and email:
        matched = accounts.find_account(email)
        if matched is not None:
            aid = matched.id
            email = matched.email or email
    if multi and not aid:
        default_ctx = accounts.resolve_account(None)
        aid = default_ctx.id
        email = email or default_ctx.email
    elif multi and aid and not email:
        matched = accounts.find_account(aid)
        if matched is not None:
            email = matched.email
    return aid, email


async def run_turn(
    session: Session, text: str, sink: Sink, *,
    persistent_chat: bool = False, defer_housekeeping: bool = False, skip_local_health: bool = False,
) -> str:
    window = "0" if persistent_chat else (str(session.window) if session.window is not None else config.WINDOW)
    timeout = str(session.timeout) if session.timeout is not None else config.TIMEOUT
    forced_compact, compact_focus = extract_compact_command(text)
    forced_new, text = (False, text) if forced_compact else extract_new_chat_command(text)
    if forced_new:
        _archive_chat(session, session.chat)
        reset_session_context(session, persist=True)
        await sink.usage_update(compaction.compute_pressure(session))
        await sink.progress("[agy-gemini] starting a fresh Gemini thread (/new)")
    resume = session.chat if persistent_chat and session.started and session.chat_account else None
    mode_mismatch = bool(persistent_chat and resume and session.chat_mode and session.chat_mode != session.mode)

    session.run_key = f"{os.getpid()}-{session.id}"
    session.cancelled = False
    session._stop_sent = False
    session._stop_thread = None
    if session._stop_abort is not None:
        session._stop_abort.set()
        session._stop_abort = None
    if session.id:
        config.clear_session_cancelled(session.id)
    marker = config.ACTIVE_DIR / session.run_key

    multi = accounts.is_multi_account()
    explicit_acct = str(session.account or "").strip()
    selected_acct_id = ""
    selected_acct_email = ""
    proactive_rollover_reason = ""

    queue_t0 = time.monotonic()
    if not multi:
        if not await _acquire_concurrency_slot(session, marker, sink):
            return "cancelled"
    elif resume and not mode_mismatch:
        resumed_id, resumed_email = _resolve_resumed_account_id(session, multi=True)
        if forced_compact:
            if not await _acquire_concurrency_slot(session, marker, sink, account_id=resumed_id):
                return "cancelled"
            selected_acct_id, selected_acct_email = resumed_id, resumed_email
        else:
            # Proactively check whether the resumed account is disabled or unhealthy while another eligible account exists.
            if not explicit_acct and resumed_id:
                health_list = await asyncio.to_thread(pool.inspect_pool, mode=session.mode, model=session.model)
                by_id = {h.ctx.id: h for h in health_list}
                cur_h = by_id.get(resumed_id)
                has_other_healthy = any(h.eligible and h.ctx.id != resumed_id for h in health_list)
                if (cur_h is None or not cur_h.eligible) and has_other_healthy:
                    proactive_rollover_reason = cur_h.skip_reason if cur_h is not None else "disabled"
            if proactive_rollover_reason:
                ok, chosen = await _acquire_pool_slot(
                    session, marker, sink,
                    mode=session.mode, model=session.model,
                    exclude_ids={resumed_id},
                )
                if not ok:
                    return "cancelled"
                if chosen is not None and chosen.id != resumed_id:
                    selected_acct_id, selected_acct_email = chosen.id, chosen.email
                else:
                    if not await _acquire_concurrency_slot(session, marker, sink, account_id=resumed_id):
                        return "cancelled"
                    selected_acct_id, selected_acct_email = resumed_id, resumed_email
                    proactive_rollover_reason = ""
            else:
                if not await _acquire_concurrency_slot(session, marker, sink, account_id=resumed_id):
                    return "cancelled"
                selected_acct_id, selected_acct_email = resumed_id, resumed_email
                if selected_acct_id:
                    pool.touch_account_used(selected_acct_id)
    else:
        ok, chosen = await _acquire_pool_slot(
            session, marker, sink,
            mode=session.mode, model=session.model, explicit_account=explicit_acct,
        )
        if not ok:
            return "cancelled"
        if chosen is not None:
            selected_acct_id, selected_acct_email = chosen.id, chosen.email
        else:
            if not await _acquire_concurrency_slot(session, marker, sink):
                return "cancelled"
    queue_wait_s = time.monotonic() - queue_t0

    async def _compact(
        reason: str,
        *,
        focus: str = "",
        allow_in_place: bool = True,
        force: bool = False,
        pre_pressure: compaction.ContextPressure | None = None,
    ) -> tuple[str, str]:
        return await compact_session(
            session, sink, reason=reason, focus=focus,
            allow_in_place=allow_in_place, allow_fallback=True, force=force,
            pre_pressure=pre_pressure,
            window=window, timeout=timeout, defer_housekeeping=defer_housekeeping,
            skip_local_health=skip_local_health,
        )

    last_acct_id = selected_acct_id
    last_acct_email = selected_acct_email
    try:
        if proactive_rollover_reason and resume and selected_acct_id:
            old_id = session.chat_account_id or session.chat_account or "previous account"
            pre_pressure = compaction.compute_pressure(session)
            _rollover_chat(session, resume)
            await sink.usage_update(compaction.compute_pressure(session))
            await sink.progress(
                f"[agy-gemini] account '{old_id}' unavailable ({proactive_rollover_reason}); "
                f"rolling over to '{selected_acct_id}'"
            )
            if config.auto_compact_enabled():
                outcome, _ = await _compact("account_failover", allow_in_place=False, pre_pressure=pre_pressure)
                if outcome == "cancelled":
                    return "cancelled"
            resume = None

        if forced_compact:
            if not session.chat and not active_qids(session) and not read_compaction_summary(session) and not session.plan:
                await sink.answer("Nothing to compact yet — this session has no conversation history.", None)
                return "end_turn"
            if not sink.supports_compaction_updates():
                await sink.progress("[agy-gemini] compacting thread context (/compact)...")
            outcome, summary = await _compact("manual", focus=compact_focus, force=True)
            if outcome == "cancelled":
                return "cancelled"
            if outcome == "compacted":
                _rollover_chat(session, session.chat, started=True)
                await sink.usage_update(compaction.compute_pressure(session))
                if sink.supports_compaction_updates():
                    await sink.answer("Context compacted. Your next turn will start in a fresh Gemini thread with this checkpoint.", None)
                else:
                    await sink.answer(
                        f"**Context compacted.** Your next turn will start in a fresh Gemini thread with this checkpoint.\n\n{summary}",
                        None,
                    )
                return "end_turn"
            await sink.answer("Could not compact context right now — keeping your current Gemini thread intact.", None)
            return "end_turn"
        if mode_mismatch:
            old_mode = session.chat_mode
            if config.auto_compact_enabled():
                if not sink.supports_compaction_updates():
                    await sink.progress(f"[agy-gemini] switching Gemini mode ({old_mode} -> {session.mode}); compacting context before rolling over...")
                outcome, _ = await _compact("mode_switch")
                if outcome == "cancelled":
                    return "cancelled"
            else:
                await sink.progress(f"[agy-gemini] switching Gemini mode ({old_mode} -> {session.mode}); rolling over to a fresh thread")
            _rollover_chat(session, resume)
            await sink.usage_update(compaction.compute_pressure(session))
            resume = None
        elif persistent_chat and resume:
            should_trigger, trigger_reason, pressure = compaction.should_auto_compact(
                session, incoming_text=text, is_delegate_fn=is_delegate_callback,
            )
            can_compact = config.auto_compact_enabled() and session.compact_failures < compaction.MAX_CONSECUTIVE_FAILURES
            if should_trigger and can_compact:
                if not sink.supports_compaction_updates():
                    await sink.progress(
                        f"[agy-gemini] context pressure at {pressure.percent}% ({trigger_reason}); "
                        "compacting context before rolling over..."
                    )
                outcome, _ = await _compact(trigger_reason)
                if outcome == "cancelled":
                    return "cancelled"
                if outcome == "compacted" or trigger_reason.startswith("hard_"):
                    _rollover_chat(session, resume)
                    await sink.usage_update(compaction.compute_pressure(session))
                    resume = None
                    if multi and not explicit_acct:
                        ok, chosen = await _acquire_pool_slot(
                            session, marker, sink,
                            mode=session.mode, model=session.model,
                        )
                        if not ok:
                            return "cancelled"
                        if chosen is not None:
                            selected_acct_id, selected_acct_email = chosen.id, chosen.email
            elif should_trigger and trigger_reason.startswith("hard_"):
                config.debug(
                    f"rollover sid={session.id} reason={trigger_reason} {compaction.format_pressure_log(pressure)}"
                )
                await sink.progress(
                    f"[agy-gemini] rolling over to a fresh Gemini thread ({trigger_reason}, pressure {pressure.percent}%)"
                )
                _rollover_chat(session, resume)
                await sink.usage_update(compaction.compute_pressure(session))
                resume = None
                if multi and not explicit_acct:
                    ok, chosen = await _acquire_pool_slot(
                        session, marker, sink,
                        mode=session.mode, model=session.model,
                    )
                    if not ok:
                        return "cancelled"
                    if chosen is not None:
                        selected_acct_id, selected_acct_email = chosen.id, chosen.email
        elif persistent_chat and session.started and not resume and not forced_new:
            outcome, _ = await _compact("missing_chat_fallback", allow_in_place=False)
            if outcome == "cancelled":
                return "cancelled"

        if session.cancelled:
            return "cancelled"

        tried_accounts: set[str] = set()
        max_attempts = (len(accounts.enabled_accounts()) + 2) if multi else 2
        resume_retried = False
        no_tools_retried = False
        status = "end_turn"
        code = 0
        err_tail: list[str] = []
        answer = ""
        last_deferred = False

        for _attempt in range(max_attempts):
            if selected_acct_id:
                last_acct_id = selected_acct_id
                last_acct_email = selected_acct_email
            can_failover = bool(multi and selected_acct_id and not explicit_acct)
            can_resume_retry = bool(persistent_chat and resume and not resume_retried)
            can_no_tools_retry = bool(persistent_chat and not resume and not no_tools_retried)
            argv = _build_bridge_argv(
                session, window, timeout, persistent_chat=persistent_chat, resume=resume,
                account_id=selected_acct_id, account_email=selected_acct_email,
            )
            start = _activity_offset()
            defer_fail = bool(can_resume_retry or can_failover or can_no_tools_retry)
            last_deferred = defer_fail
            status, code, err_tail, answer = await _run(
                session, argv, start, text, window, sink, persistent_chat=persistent_chat, resume=resume,
                skip_history=forced_new, defer_failure=defer_fail,
                defer_housekeeping=defer_housekeeping, skip_local_health=skip_local_health,
                account_id=selected_acct_id, queue_wait_s=queue_wait_s if _attempt == 0 else 0.0,
            )
            if status == "cancelled" or code == 0:
                if code == 0 and selected_acct_id:
                    pool.clear_account_cooldown(selected_acct_id)
                break
            if code in (USAGE_LIMIT_EXIT, GOOGLE_VERIFICATION_EXIT) and can_failover:
                fail_reason = "usage_limit" if code == USAGE_LIMIT_EXIT else "verification"
                reset_until = _parse_reset_until(err_tail) if code == USAGE_LIMIT_EXIT else None
                pool.mark_account_cooldown(
                    selected_acct_id,
                    reason=fail_reason,
                    until=reset_until,
                    model=session.model if code == USAGE_LIMIT_EXIT else "",
                )
                tried_accounts.add(selected_acct_id)
                ok, fallback = await _acquire_pool_slot(
                    session, marker, sink,
                    mode=session.mode, model=session.model, exclude_ids=tried_accounts,
                )
                if not ok:
                    return "cancelled"
                if fallback is not None:
                    if persistent_chat and resume:
                        pre_pressure = compaction.compute_pressure(session)
                        _rollover_chat(session, resume)
                        await sink.usage_update(compaction.compute_pressure(session))
                        resume = None
                        if config.auto_compact_enabled():
                            outcome, _ = await _compact(
                                "account_failover", allow_in_place=False, pre_pressure=pre_pressure,
                            )
                            if outcome == "cancelled":
                                return "cancelled"
                    reason_lbl = "usage limit" if code == USAGE_LIMIT_EXIT else "Google verification"
                    await sink.progress(
                        f"[agy-gemini] account '{selected_acct_id}' hit {reason_lbl}; failing over to '{fallback.id}'"
                    )
                    selected_acct_id = fallback.id
                    selected_acct_email = fallback.email
                    continue
                break
            if code in (1, 3) and can_resume_retry:
                resume_retried = True
                pre_pressure = compaction.compute_pressure(session)
                _rollover_chat(session, resume)
                await sink.usage_update(compaction.compute_pressure(session))
                await sink.progress("[agy-gemini] saved Gemini chat could not be resumed; rolling over to a fresh thread")
                outcome, _ = await _compact("resume_failed", allow_in_place=False, pre_pressure=pre_pressure)
                if outcome == "cancelled":
                    return "cancelled"
                resume = None
                if multi:
                    ok, chosen = await _acquire_pool_slot(
                        session, marker, sink,
                        mode=session.mode, model=session.model,
                        exclude_ids=tried_accounts, explicit_account=explicit_acct,
                    )
                    if not ok:
                        return "cancelled"
                    if chosen is None:
                        break
                    selected_acct_id, selected_acct_email = chosen.id, chosen.email
                continue
            if code == 3 and can_no_tools_retry:
                no_tools_retried = True
                if session.chat:
                    _rollover_chat(session, session.chat)
                await sink.progress("[agy-gemini] Gemini started without AGY-Gemini tools attached; retrying in a fresh chat")
                continue
            break

        if status != "cancelled" and code != 0 and last_deferred:
            await sink.failed(code, EXIT_HINTS.get(code, "error"), err_tail, answer)
        return status
    finally:
        marker.unlink(missing_ok=True)
        config.unregister_active_tab(session.run_key)
        if window == "0" or session.cancelled:
            hk_acct_id = session.chat_account_id or last_acct_id
            hk_account = session.chat_account or (last_acct_email if hk_acct_id else session.account)
            coro = _post_turn_housekeeping(
                session,
                cancelled=session.cancelled,
                account=hk_account,
                account_id=hk_acct_id,
            )
            _spawn_bg(coro) if defer_housekeeping else await coro


def _external_mcp_server_names(session: Session) -> list[str]:
    """Return sorted external (deferred) MCP server names attached to ``session``."""
    servers = session.mcp_servers or []
    if not servers:
        return []
    from agy_gemini.mcp import client_proxy

    raw_direct = config.effective_setting("PROXY_DIRECT_SERVERS", "auto")[0]
    mode, direct_names = client_proxy.parse_direct_servers(raw_direct)
    if mode == "all":
        return []
    ck = str(session.client_kind or "").strip()
    client_kinds = {ck} if ck else set()
    seen: set[str] = set()
    names: list[str] = []
    for entry in servers:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        low = name.lower()
        if low in seen:
            continue
        if client_proxy.is_direct_server(name, mode=mode, direct_names=direct_names, client_kinds=client_kinds):
            continue
        seen.add(low)
        names.append(name)
    return sorted(names, key=str.lower)


def _parse_meta_line(line: str) -> dict | None:
    """Parse a structured ``[agyg-meta] {...}`` JSON line emitted by bridge.py."""
    if not line.startswith(META_PREFIX):
        return None
    try:
        parsed = json.loads(line[len(META_PREFIX):])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


async def _run(session: Session, argv: list[str], start: int, text: str, window: str, sink: Sink, *,
               persistent_chat: bool, resume: str | None, skip_history: bool = False,
               defer_failure: bool = False, defer_housekeeping: bool = False, skip_local_health: bool = False,
               internal: bool = False, account_id: str = "", queue_wait_s: float = 0.0) -> tuple[str, int, list[str], str]:
    if session.cancelled:
        return "cancelled", 0, [], ""
    t0 = time.monotonic()
    flags = (winplat.CREATE_NO_WINDOW | winplat.CREATE_NEW_PROCESS_GROUP) if winplat.IS_WINDOWS else 0
    child_env = {**config.child_env(), "AGY_GEMINI_RUN_KEY": session.run_key,
                 **({"AGY_GEMINI_SESSION_ID": session.id} if session.id else {}),
                 **({"AGY_GEMINI_SKIP_LOCAL_HEALTH": "1"} if skip_local_health else {}),
                 **({"AGY_GEMINI_INTERNAL_COMPACT": "1"} if internal else {})}
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        limit=1024 * 1024, cwd=session.cwd, env=child_env, creationflags=flags)
    if session._stop_abort is not None:
        session._stop_abort.set()
        session._stop_abort = None
    session.proc, session._stop_sent, session._stop_thread = proc, False, None
    session._active_account_id = str(account_id or session.chat_account_id or "").strip().lower()
    stop = asyncio.Event()
    turn_stats: dict[str, int] = {"tool_calls": 0, "tool_chars": 0}
    saved_chat = session.chat
    prior_cid = chrome.conversation_id(saved_chat or "")
    session.chat = None if (window == "0" or internal) else session.chat
    extracted_client_inst = ""
    if not internal:
        extracted_client_inst, _ = compaction.split_client_instructions(text)
        if extracted_client_inst:
            session.client_instructions = extracted_client_inst[:65536]
    need_lead = session.started and not resume and not skip_history and (window == "0" or (not saved_chat and bool(session.compacted_at)))
    lead = "" if internal else (history_note(session) if need_lead else "")
    if not internal and not resume:
        preamble: list[str] = []
        if session.system_prompt.strip():
            preamble.append(f"[System Instructions]\n{session.system_prompt.strip()}")
        if not extracted_client_inst and session.client_instructions.strip():
            preamble.append(f"[Client Instructions]\n{session.client_instructions.strip()}")
        if (ext_servers := _external_mcp_server_names(session)):
            preamble.append(
                "[Attached External MCP Servers]\n"
                f"Available via mcp_search / mcp_call: {', '.join(ext_servers)}"
            )
        is_sandbox = config.server_settings().get("ACCESS") != "full"
        if (skills_block := skills.format_catalog_section(skills.discover_skills(session.cwd), sandbox=is_sandbox)):
            preamble.append(skills_block)
        if preamble:
            pre_block = "\n\n".join(preamble) + "\n\n"
            lead = f"{pre_block}{lead}" if lead else f"{pre_block}{compaction.USER_PROMPT_MARKER}\n"
    attachments = 0 if internal else len(re.findall(r'\[Attached (?:image|audio|media|file) "', text))
    live_usage_ctx: dict[str, int] | None = None
    if not internal:
        base_tokens = (
            max(0, int(session.chat_est_tokens or 0))
            if resume
            else compaction.baseline_tokens(session.chat_mode or session.mode)
        )
        live_usage_ctx = {
            "base_tokens": base_tokens,
            "base_tool_calls": max(0, int(session.chat_tool_calls or 0)) if resume else 0,
            "base_dom_chars": max(0, int(session.chat_dom_chars or 0)) if resume else 0,
            "turns": (max(0, int(session.chat_turns or 0)) + 1) if resume else 1,
            "prompt_chars": len(lead) + len(text),
            "attachments": attachments,
        }
    tailer = asyncio.create_task(
        tail_activity(
            session,
            start,
            stop,
            sink,
            stats=None if internal else turn_stats,
            live_usage=live_usage_ctx,
        )
    )
    assert proc.stdin is not None
    proc.stdin.write((lead + text).encode("utf-8"))
    await proc.stdin.drain()
    proc.stdin.close()

    err_tail: list[str] = []
    run_qids: list[str] = []
    verified_account: str | None = None
    verified_account_id: str = ""
    run_dom_chars = 0

    async def pump_err() -> None:
        nonlocal verified_account, verified_account_id, run_dom_chars
        assert proc.stderr is not None
        while True:
            try:
                raw = await proc.stderr.readline()
            except (ValueError, OSError):
                break
            if not raw:
                break
            if not (line := raw.decode("utf-8", errors="replace").rstrip()):
                continue
            if line.startswith(META_PREFIX):
                if (meta := _parse_meta_line(line)) is not None:
                    acct = str(meta.get("account") or "").strip()
                    if acct and re.fullmatch(r"[^\s@]+@[^\s@]+", acct):
                        verified_account = acct
                    aid_val = str(meta.get("account_id") or "").strip().lower()
                    if aid_val:
                        verified_account_id = aid_val
                    chat_url = str(meta.get("chat") or "").strip()
                    if chat_url and chrome.conversation_id(chat_url):
                        session.chat = chat_url
                    raw_dom = meta.get("dom_chars")
                    if isinstance(raw_dom, int) and not isinstance(raw_dom, bool) and raw_dom > 0:
                        run_dom_chars = max(run_dom_chars, raw_dom)
                    qid_val = str(meta.get("qid") or "").strip()
                    if qid_val and re.fullmatch(r"q\d+", qid_val) and qid_val not in run_qids:
                        run_qids.append(qid_val)
                continue
            if (am := re.fullmatch(r"\[agy-gemini [^\]]+\] chat account: ([^\s@]+@[^\s@]+)", line)):
                verified_account = am.group(1)
                continue
            if (dm := re.search(r"\] q\d+: dom_chars=(\d+)\s*$", line)):
                run_dom_chars = max(run_dom_chars, int(dm.group(1)))
                continue
            err_tail.append(_EMAIL_RE.sub("<redacted-email>", line))
            del err_tail[:-15]
            if (m := re.search(r"chat: (\S+)|open session \((\S+)\)", line)) and chrome.conversation_id(url := (m.group(1) or m.group(2))):
                session.chat = url
            if (q := re.search(r"\] (?:(q\d+): |resuming Gemini conversation for (q\d+)\b)", line)):
                if (qid_hit := q.group(1) or q.group(2)) and qid_hit not in run_qids:
                    run_qids.append(qid_hit)
            await sink.progress(line)

    err_task = asyncio.create_task(pump_err())
    assert proc.stdout is not None
    try:
        answer = (await proc.stdout.read()).decode("utf-8", errors="replace")
    except (ValueError, OSError):
        answer = ""
    await err_task
    code = await proc.wait()
    stop.set()
    await tailer
    session.proc = None
    session._active_account_id = ""
    elapsed_s = time.monotonic() - t0
    err_summary = (err_tail[-1][:180] if err_tail else "")
    config.debug(
        f"turn sid={session.id} qid={','.join(run_qids) or '-'} code={code} "
        f"cancelled={session.cancelled} internal={internal} elapsed={elapsed_s:.1f}s"
        + (f" queue={queue_wait_s:.1f}s" if queue_wait_s >= 1.0 else "")
        + (f" err={err_summary}" if code != 0 and err_summary else "")
    )

    run_acct_id = verified_account_id or account_id or session.chat_account_id
    run_acct_ctx = _session_acct(session, run_acct_id)

    active_tid = config.active_tab_for_run(session.run_key or "")
    if session.cancelled:
        stop_t, session._stop_thread = session._stop_thread, None
        stop_abort, session._stop_abort = session._stop_abort, None
        if stop_t is not None:
            await asyncio.to_thread(stop_t.join, 10.0)
            if stop_t.is_alive() and stop_abort is not None:
                stop_abort.set()
        elif not session._stop_sent and (active_tid or session.chat or resume):
            session._stop_sent = True
            if run_acct_ctx is not None:
                await asyncio.to_thread(
                    chrome.stop_chat_tabs, chat_url=session.chat or resume, target_id=active_tid, acct=run_acct_ctx
                )
            else:
                await asyncio.to_thread(chrome.stop_chat_tabs, chat_url=session.chat or resume, target_id=active_tid)

    effective_chat = session.chat or resume
    effective_cid = chrome.conversation_id(effective_chat or "")
    effective_account = verified_account or session.chat_account or session.account
    preserve_cancelled_chat = bool(
        not internal and persistent_chat and session.cancelled and effective_cid and effective_account
    )

    keep_tab = (
        not internal
        and persistent_chat
        and config.keep_session_tab_enabled()
        and bool(effective_cid)
        and ((code == 0 and not session.cancelled) or preserve_cancelled_chat or code == CHAT_BUSY_EXIT)
    )
    need_close = (window == "0" or session.cancelled or internal) and not keep_tab
    new_cid = chrome.conversation_id(session.chat or "")
    leaked_chat = (
        session.chat
        if (not resume and new_cid and new_cid != prior_cid and not preserve_cancelled_chat)
        else None
    )

    def _record_usage(*, include_elapsed: bool = True) -> None:
        turn_tokens = compaction.estimate_turn_tokens(
            prompt_chars=len(lead) + len(text),
            answer_chars=len(answer),
            tool_calls=turn_stats["tool_calls"],
            tool_chars=turn_stats["tool_chars"],
            elapsed_s=elapsed_s if include_elapsed else 0.0,
            attachments=attachments,
        )
        session.chat_est_tokens += turn_tokens
        session.chat_tool_calls += turn_stats["tool_calls"]
        if run_dom_chars > 0:
            session.chat_dom_chars = max(session.chat_dom_chars, run_dom_chars)

    if internal:
        if leaked_chat and config.auto_delete_chats_enabled():
            try:
                if run_acct_id:
                    chats.enqueue_chat(
                        leaked_chat,
                        account=verified_account or session.chat_account or session.account or "",
                        account_id=run_acct_id,
                        reason="compaction",
                    )
                else:
                    chats.enqueue_chat(
                        leaked_chat,
                        account=verified_account or session.chat_account or session.account or "",
                        reason="compaction",
                    )
            except OSError:
                pass
        if resume and not session.chat:
            session.chat = resume
        if need_close:
            if not session.chat and (tid := config.active_tab_for_run(session.run_key or "")):
                if run_acct_ctx is not None:
                    await asyncio.to_thread(chrome.close_cdp_target, tid, acct=run_acct_ctx)
                else:
                    await asyncio.to_thread(chrome.close_cdp_target, tid)
            if run_acct_ctx is not None:
                await asyncio.to_thread(close_tab, session, acct=run_acct_ctx)
            else:
                await asyncio.to_thread(close_tab, session)
        session.chat = saved_chat
        if resume and saved_chat == resume and (text or answer):
            _record_usage(include_elapsed=False)
            session.save()
        return ("cancelled" if session.cancelled else "end_turn"), code, err_tail, answer

    if leaked_chat and (session.cancelled or code != 0) and config.auto_delete_chats_enabled():
        try:
            if run_acct_id:
                chats.enqueue_chat(
                    leaked_chat,
                    account=verified_account or session.chat_account or session.account or "",
                    account_id=run_acct_id,
                    reason="cancelled" if session.cancelled else "failed",
                )
            else:
                chats.enqueue_chat(
                    leaked_chat,
                    account=verified_account or session.chat_account or session.account or "",
                    reason="cancelled" if session.cancelled else "failed",
                )
        except OSError:
            pass
    if resume:
        session.chat = resume
    elif preserve_cancelled_chat:
        session.chat = effective_chat
    elif session.cancelled or code != 0:
        session.chat = None

    async def _close_if_needed() -> None:
        if need_close:
            close_kw: dict[str, object] = {
                "target_id": active_tid,
                "chat_url": session.chat,
                "cancelled": session.cancelled,
                "close_target_only": preserve_cancelled_chat,
            }
            if run_acct_ctx is not None:
                close_kw["acct"] = run_acct_ctx
            coro = asyncio.to_thread(close_tab, session, **close_kw)
            if defer_housekeeping and not session.cancelled:
                _spawn_bg(coro)
            else:
                await coro

    if session.cancelled:
        retained_work = bool((resume or preserve_cancelled_chat) and (turn_stats["tool_calls"] > 0 or run_qids or answer))
        if preserve_cancelled_chat:
            session.started = True
            session.last_turn_cancelled = True
            if not resume:
                session.chat_turns = max(session.chat_turns, 1)
                session.chat_mode = session.mode
                session.chat_account = effective_account
                if run_acct_id:
                    session.chat_account_id = run_acct_id
                session.chat_est_tokens = max(
                    session.chat_est_tokens,
                    compaction.baseline_tokens(session.chat_mode or session.mode),
                )
            elif retained_work:
                session.chat_turns += 1
            if keep_tab and active_tid and effective_chat:
                if run_acct_ctx is not None:
                    await asyncio.to_thread(chrome.record_session_tab, effective_chat, active_tid, acct=run_acct_ctx)
                else:
                    await asyncio.to_thread(chrome.record_session_tab, effective_chat, active_tid)
        elif resume:
            session.last_turn_cancelled = True
        if retained_work:
            _record_usage()
        if preserve_cancelled_chat or retained_work:
            session.last_turn_ts = time.time()
        if session.started and run_qids:
            _record_turn_qid(session, run_qids, text)
        if preserve_cancelled_chat or retained_work or (session.started and run_qids) or resume:
            session.save()
        if retained_work:
            await sink.usage_update(compaction.compute_pressure(session))
        await _close_if_needed()
        if not need_close and session.run_key:
            if run_acct_ctx is not None:
                await asyncio.to_thread(chrome.release_warm_tab, owner=session.run_key, discard=False, acct=run_acct_ctx)
            else:
                await asyncio.to_thread(chrome.release_warm_tab, owner=session.run_key, discard=False)
        return "cancelled", code, err_tail, answer
    if code == 0:
        if run_acct_id:
            pool.clear_account_cooldown(run_acct_id)
        session.started = True
        session.last_turn_cancelled = False
        session.chat_turns = (session.chat_turns + 1) if resume else 1
        if persistent_chat and not resume:
            session.chat_mode = session.mode
            if verified_account and chrome.conversation_id(session.chat or ""):
                session.chat_account = verified_account
            if run_acct_id and chrome.conversation_id(session.chat or ""):
                session.chat_account_id = run_acct_id
        elif persistent_chat and resume:
            if not session.chat_mode:
                session.chat_mode = session.mode
            if run_acct_id and not session.chat_account_id:
                session.chat_account_id = run_acct_id
        if not resume:
            session.chat_est_tokens = compaction.baseline_tokens(session.chat_mode or session.mode)
            session.chat_tool_calls = 0
            session.chat_dom_chars = 0
        _record_usage()
        session.last_turn_ts = time.time()
        _record_turn_qid(session, run_qids, text)
        session.save()
        await sink.answer(answer, session.chat)
        await sink.usage_update(compaction.compute_pressure(session))
    else:
        cleared_cancel = session.last_turn_cancelled and code != CHAT_BUSY_EXIT
        if cleared_cancel:
            session.last_turn_cancelled = False
        retained_work = bool(
            resume
            and (not defer_failure or code not in (1, 3))
            and (turn_stats["tool_calls"] > 0 or run_qids or answer)
        )
        if retained_work:
            _record_usage()
        if not defer_failure:
            if session.started and run_qids:
                _record_turn_qid(session, run_qids, text)
            if cleared_cancel or retained_work or (session.started and run_qids):
                session.save()
            await sink.failed(code, EXIT_HINTS.get(code, "error"), err_tail, answer)
            if retained_work:
                await sink.usage_update(compaction.compute_pressure(session))
        elif cleared_cancel or retained_work:
            session.save()
            if retained_work:
                await sink.usage_update(compaction.compute_pressure(session))
    await _close_if_needed()
    return "end_turn", code, err_tail, answer
