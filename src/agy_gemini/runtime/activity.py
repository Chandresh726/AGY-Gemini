"""Activity JSONL tailer, session attribution, and live context-pressure streaming."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from agy_gemini.core import config, winplat
from agy_gemini.runtime.session import Session, Sink, normalize_plan_entries

if TYPE_CHECKING:
    from agy_gemini.runtime import compaction

ABS_PATH = re.compile(r"(?<![\w.~-])(/[\w.@+-]+(?:/[\w.@+-]+)*)")
INBOX_TOOLS = ("submit_answer", "report_progress")
LIVE_USAGE_MIN_INTERVAL_S = 1.5
under = config.is_under


def activity_offset() -> int:
    try:
        return config.activity_path().stat().st_size
    except OSError:
        return 0


def evidence_paths(rec: dict) -> list[str]:
    a = rec.get("args") or {}
    raw = [v for k in ("path", "cwd", "project") if isinstance(v := a.get(k), str) and v]
    if isinstance(a.get("paths"), list):
        raw += [p for p in a["paths"] if isinstance(p, str) and p]
    if isinstance(a.get("edits"), list):
        raw += [e["path"] for e in a["edits"] if isinstance(e, dict) and isinstance(e.get("path"), str) and e["path"]]
    if isinstance(a.get("command"), str):
        raw += ABS_PATH.findall(a["command"])
    out: list[str] = []
    for item in raw:
        try:
            out.append(os.path.normpath(config.to_host_path(item)))
        except (OSError, ValueError):
            continue
    return out


def write_active_run_marker(marker: Path, cwd: str, account_id: str = "") -> None:
    """Write an active-run marker recording cwd (line 1) and optional account_id (line 2)."""
    aid = str(account_id or "").strip().lower()
    body = f"{cwd}\n{aid}\n" if aid else cwd
    config.write_private(marker, body, fsync=False)


def _scan_active_markers() -> dict[str, tuple[str, str]]:
    runs: dict[str, tuple[str, str]] = {}
    try:
        entries = list(config.ACTIVE_DIR.glob("*"))
    except OSError:
        return runs
    for f in entries:
        # Ignore in-flight atomic temp files created by io.write_private().
        if f.name.startswith(".") or f.name.endswith(".tmp"):
            continue
        try:
            pid = int(f.name.split("-", 1)[0])
        except ValueError:
            continue
        try:
            if not winplat.pid_alive(pid):
                raise ProcessLookupError(pid)
            lines = f.read_text(encoding="utf-8").splitlines()
            cwd = os.path.normpath(lines[0].strip()) if lines and lines[0].strip() else ""
            acct = lines[1].strip().lower() if len(lines) >= 2 and lines[1].strip() else ""
            runs[f.name] = (cwd, acct)
        except ProcessLookupError:
            with contextlib.suppress(OSError):
                f.unlink(missing_ok=True)
        except OSError:
            # Skip transient Windows sharing/permission errors without deleting a live marker.
            continue
    return runs


def active_runs() -> dict[str, str]:
    return {k: cwd for k, (cwd, _acct) in _scan_active_markers().items()}


def active_run_accounts() -> dict[str, str]:
    """Return ``{run_key: account_id}`` for all live active runs (empty string if unassigned)."""
    return {k: acct for k, (_cwd, acct) in _scan_active_markers().items()}


def belongs_to(
    rec: dict,
    me: str,
    my_cwd: str,
    runs: dict[str, str] | None = None,
    *,
    sid: str = "",
    active_runs_fn: Callable[[], dict[str, str]] | None = None,
) -> bool:
    if (rec_sid := str(rec.get("sid") or "").strip()):
        my_sid = (sid or "").strip() or (me.split("-", 1)[1] if "-" in me else "")
        return bool(my_sid) and rec_sid == my_sid
    runs = dict(runs) if runs is not None else (active_runs_fn or active_runs)()
    runs.setdefault(me, os.path.normpath(my_cwd))
    best_len, best_keys = -1, set()
    for path in evidence_paths(rec):
        for key, cwd in runs.items():
            if under(path, cwd):
                if len(cwd) > best_len:
                    best_len, best_keys = len(cwd), {key}
                elif len(cwd) == best_len:
                    best_keys.add(key)
    return (len(best_keys) == 1 and me in best_keys) if best_keys else (len(runs) == 1)


def is_plumbing(rec: dict) -> bool:
    return rec.get("tool") in INBOX_TOOLS


def build_live_pressure(live_usage: dict[str, int], stats: dict[str, int]) -> compaction.ContextPressure:
    """Compute an ephemeral in-flight ContextPressure snapshot without mutating session state."""
    from agy_gemini.runtime import compaction

    turn_tc = max(0, int(stats.get("tool_calls", 0) or 0))
    turn_chars = max(0, int(stats.get("tool_chars", 0) or 0))
    delta_tokens = compaction.estimate_turn_tokens(
        prompt_chars=live_usage["prompt_chars"],
        answer_chars=0,
        tool_calls=turn_tc,
        tool_chars=turn_chars,
        elapsed_s=0.0,
        attachments=live_usage["attachments"],
    )
    return compaction.ContextPressure(
        est_tokens=live_usage["base_tokens"] + delta_tokens,
        max_tokens=config.compact_max_tokens(),
        tool_calls=live_usage["base_tool_calls"] + turn_tc,
        max_tool_calls=config.compact_max_tool_calls(),
        dom_chars=live_usage["base_dom_chars"],
        max_dom_chars=config.compact_max_dom_chars(),
        turns=live_usage["turns"],
        soft_ratio=config.compact_soft_ratio(),
    )


async def tail_activity(
    session: Session,
    start: int,
    stop: asyncio.Event,
    sink: Sink,
    *,
    stats: dict[str, int] | None = None,
    live_usage: dict[str, int] | None = None,
    live_usage_interval: float = LIVE_USAGE_MIN_INTERVAL_S,
    active_runs_fn: Callable[[], dict[str, str]] | None = None,
) -> None:
    runs_getter = active_runs_fn or active_runs
    pos, shown, me, cwd, log_path = start, set(), session.run_key, session.cwd, config.activity_path()
    cached_runs: dict[str, str] | None = None
    cached_runs_ts = 0.0
    last_live_usage_ts = 0.0
    usage_dirty = False

    def _get_runs() -> dict[str, str]:
        nonlocal cached_runs, cached_runs_ts
        now = time.monotonic()
        if cached_runs is None or now - cached_runs_ts >= 1.0:
            cached_runs = runs_getter()
            cached_runs_ts = now
        return cached_runs

    if live_usage is not None and stats is not None:
        await sink.usage_update(build_live_pressure(live_usage, stats))
        last_live_usage_ts = time.monotonic()

    while True:
        try:
            size = log_path.stat().st_size if log_path.exists() else 0
            if size < pos:
                pos = 0
            if size > pos:
                with open(log_path, "rb") as f:
                    f.seek(pos)
                    chunk = f.read()
                cut = chunk.rfind(b"\n") + 1
                pos += cut
                for line in chunk[:cut].splitlines():
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    phase, rid = rec.get("phase"), rec.get("id")
                    if phase == "start":
                        if rec.get("tool") == "report_progress":
                            batch_runs = _get_runs()
                            args = rec.get("args") or {}
                            proj_arg = str(args.get("project") or "").strip()
                            has_sid = bool(str(rec.get("sid") or "").strip())
                            if (
                                belongs_to(rec, me, cwd, runs=batch_runs, sid=session.id)
                                or (not has_sid and proj_arg in ("", ".") and len(batch_runs) <= 1)
                            ):
                                if (msg := str(args.get("message") or "").strip()):
                                    await sink.update(msg)
                            continue
                        if is_plumbing(rec):
                            continue
                        batch_runs = _get_runs()
                        if belongs_to(rec, me, cwd, runs=batch_runs, sid=session.id):
                            if rec.get("tool") == "update_plan":
                                entries = normalize_plan_entries((rec.get("args") or {}).get("entries"))
                                if entries:
                                    session.plan = entries
                            shown.add(rid)
                            if stats is not None:
                                stats["tool_calls"] = stats.get("tool_calls", 0) + 1
                                raw_ac = rec.get("args_chars")
                                ac = (
                                    int(raw_ac)
                                    if isinstance(raw_ac, int) and not isinstance(raw_ac, bool) and raw_ac >= 0
                                    else len(json.dumps(rec.get("args") or {}, ensure_ascii=False))
                                )
                                stats["tool_chars"] = stats.get("tool_chars", 0) + ac
                                usage_dirty = True
                            await sink.tool_start(rec)
                    elif phase == "progress" and rid in shown:
                        await sink.tool_progress(rec)
                    elif phase == "end" and rid in shown:
                        if stats is not None:
                            raw_rc = rec.get("result_chars")
                            rc = (
                                int(raw_rc)
                                if isinstance(raw_rc, int) and not isinstance(raw_rc, bool) and raw_rc >= 0
                                else len(str(rec.get("preview") or ""))
                            )
                            stats["tool_chars"] = stats.get("tool_chars", 0) + rc
                            usage_dirty = True
                        await sink.tool_end(rec)
        except (FileNotFoundError, OSError):
            pass
        if stop.is_set():
            return
        if (
            usage_dirty
            and live_usage is not None
            and stats is not None
            and (time.monotonic() - last_live_usage_ts) >= max(0.0, live_usage_interval)
        ):
            await sink.usage_update(build_live_pressure(live_usage, stats))
            last_live_usage_ts = time.monotonic()
            usage_dirty = False
        try:
            await asyncio.wait_for(stop.wait(), 0.15)
        except TimeoutError:
            pass
