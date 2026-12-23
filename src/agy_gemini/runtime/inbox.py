"""Per-project question/answer state under ``<project>/.agy-gemini``."""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from pathlib import Path

from agy_gemini.core import config

STATE_FOLDER = config.STATE_FOLDER
STARTUP_GRACE = 600
HEARTBEAT_STALE = 300
QID_RE = re.compile(r"q(\d+)")


def state_dir(project: Path | str) -> Path:
    return Path(project) / STATE_FOLDER


def _plain_dir(project: Path, parts: tuple[str, ...], create: bool) -> Path:
    cur = Path(project)
    for part in parts:
        cur = cur / part
        if config.is_junction_or_symlink(cur):
            raise RuntimeError(f"{cur} must be a plain folder, not a symlink; remove it and try again")
        if create:
            try:
                cur.mkdir()
            except FileExistsError:
                if not cur.is_dir():
                    raise RuntimeError(f"{cur} is not a folder") from None
        elif not cur.is_dir():
            raise FileNotFoundError(str(cur))
    return cur


def ensure_state(project: Path | str) -> None:
    p = Path(project)
    for parts in ((STATE_FOLDER,), (STATE_FOLDER, "questions"), (STATE_FOLDER, "answers")):
        _plain_dir(p, parts, create=True)


@contextlib.contextmanager
def lock(project: Path | str):
    _plain_dir(Path(project), (STATE_FOLDER,), create=True)
    with config.file_lock(state_dir(project) / ".lock"):
        yield


def _file(project: Path | str, *parts: str) -> Path:
    target = _plain_dir(Path(project), (STATE_FOLDER, *parts[:-1]), create=False) / parts[-1]
    if target.is_symlink():
        raise RuntimeError(f"{target} is a symlink; refusing to touch it")
    return target


def read_state(project: Path | str) -> dict:
    data = config.read_json(state_dir(project) / "bridge.json", {})
    return data if isinstance(data, dict) else {}


def write_state(project: Path | str, st: dict) -> None:
    config.write_private(state_dir(project) / "bridge.json", json.dumps(st, indent=1), fsync=False)


def _read_md(project: Path | str, folder: str, qid: str) -> str | None:
    try:
        return _file(project, folder, f"{qid}.md").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, PermissionError):
        return None


def _write_md(project: Path | str, folder: str, qid: str, text: str) -> None:
    _plain_dir(Path(project), (STATE_FOLDER, folder), create=True)
    config.write_private(state_dir(project) / folder / f"{qid}.md", text)


def read_question(project: Path | str, qid: str) -> str | None:
    return _read_md(project, "questions", qid)


def write_question(project: Path | str, qid: str, text: str) -> None:
    _write_md(project, "questions", qid, text)


def remove_question(project: Path | str, qid: str) -> None:
    try:
        _file(project, "questions", f"{qid}.md").unlink()
    except FileNotFoundError:
        pass


def answer_exists(project: Path | str, qid: str) -> bool:
    try:
        return _file(project, "answers", f"{qid}.md").is_file()
    except (FileNotFoundError, ValueError):
        return False


def read_answer(project: Path | str, qid: str) -> str | None:
    return _read_md(project, "answers", qid)


def write_answer(project: Path | str, qid: str, text: str) -> None:
    _write_md(project, "answers", qid, text)


def question_ids(project: Path | str) -> list[int]:
    try:
        folder = _plain_dir(Path(project), (STATE_FOLDER, "questions"), create=False)
    except FileNotFoundError:
        return []
    return [int(m.group(1)) for e in os.listdir(folder) if (m := re.fullmatch(r"q(\d+)\.md", e))]


def qnum(qid: str) -> int:
    m = QID_RE.fullmatch(qid or "")
    return int(m.group(1)) if m else 0


def alive(session: dict | None, now: float) -> bool:
    if not isinstance(session, dict) or not session:
        return False
    try:
        if now >= float(session.get("deadline") or 0) - 45:
            return False
        if session.get("heartbeat"):
            return now - float(session["heartbeat"]) < HEARTBEAT_STALE
        return now - float(session.get("started") or 0) < STARTUP_GRACE
    except (TypeError, ValueError):
        return False


def new_session(window_minutes: float) -> dict:
    now = time.time()
    return {"id": os.urandom(4).hex(), "started": now, "deadline": now + float(window_minutes) * 60, "heartbeat": 0}


def _heartbeat_targets(st: dict, *, session_id: str | None = None, qid: str | None = None) -> list[dict]:
    targets: list[dict] = []
    smap = st.get("sessions")
    if isinstance(smap, dict):
        if qid and isinstance(smap.get(qid), dict):
            targets.append(smap[qid])
        elif session_id:
            targets.extend(e for e in smap.values() if isinstance(e, dict) and e.get("id") == session_id)
    s = st.get("session")
    if isinstance(s, dict) and s.get("id") and (not session_id or s.get("id") == session_id):
        targets.append(s)
    return targets


def _bump_heartbeat(targets: list[dict], now: float, *, min_gap: float = 3.0,
                    only_if_alive: bool = True, session_id: str | None = None) -> bool:
    updated = False
    for entry in targets:
        if session_id and entry.get("id") != session_id:
            continue
        if only_if_alive and now >= float(entry.get("deadline") or 0):
            continue
        if min_gap and now - float(entry.get("heartbeat") or 0) < min_gap:
            continue
        entry["heartbeat"] = now
        updated = True
    return updated


def touch_heartbeat(project: Path | str, session_id: str | None = None, *, only_if_alive: bool = True, qid: str | None = None) -> bool:
    now = time.time()
    try:
        with lock(project):
            st = read_state(project)
            if _bump_heartbeat(_heartbeat_targets(st, session_id=session_id, qid=qid), now,
                               min_gap=3.0, only_if_alive=only_if_alive, session_id=session_id):
                write_state(project, st)
                return True
            return False
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def submit_answer(project: str | Path, question_id: str, answer: str) -> str:
    proj = Path(project).expanduser()
    if not proj.is_dir():
        raise ValueError(f"{proj} is not a folder")
    qid = (question_id or "").strip().lower()
    if not re.fullmatch(r"q\d+", qid):
        raise ValueError("question_id must look like q1, q2, ...")
    if not isinstance(answer, str) or not answer.strip():
        raise ValueError("answer must be non-empty text")
    if state_dir(proj).is_dir() and qnum(qid) not in question_ids(proj):
        raise ValueError(f"there is no question {qid} in {proj / STATE_FOLDER / 'questions'}")
    with lock(proj):
        st = read_state(proj)
        if not st:
            raise ValueError(f"no AGY-Gemini question session is open for {proj}")
        write_answer(proj, qid, answer if answer.endswith("\n") else answer + "\n")
        delivered = st.setdefault("delivered", [])
        if isinstance(delivered, list) and qid not in delivered:
            delivered.append(qid)
        _bump_heartbeat(_heartbeat_targets(st, qid=qid), time.time(), min_gap=0.0, only_if_alive=True)
        prune_state(st)
        write_state(proj, st)
    return f"Answer {qid} saved ({len(answer)} chars). It's delivered to the agent that asked."


def prune_state(st: dict, max_entries: int = 50) -> None:
    if max_entries <= 0:
        return
    if isinstance(delivered := st.get("delivered"), list) and len(delivered) > max_entries:
        st["delivered"] = sorted(set(delivered), key=qnum)[-max_entries:]
    if isinstance(sessions := st.get("sessions"), dict) and len(sessions) > max_entries:
        keep = set(sorted(sessions, key=qnum)[-max_entries:])
        st["sessions"] = {k: v for k, v in sessions.items() if k in keep}
