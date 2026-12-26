"""Inter-process file locking and ephemeral runtime marker files (active runs, tabs, cancel fences)."""

from __future__ import annotations

import contextlib
import os
import re
import time
from pathlib import Path

from agy_gemini.core.winplat import pid_alive


def _safe_marker_name(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "").strip()).strip("._-")[:120]


def _cfg():
    from agy_gemini.core import config

    return config


@contextlib.contextmanager
def file_lock(path: Path | str, *, blocking: bool = True, timeout: float = 30):
    """Exclusive inter-process lock on a lock file."""
    p = Path(path)
    _cfg().private_dir(p.parent)
    fd = os.open(
        p,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0),
        0o600,
    )
    f = os.fdopen(fd, "r+b", buffering=0)
    try:
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + timeout
            while True:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if not blocking:
                        raise BlockingIOError(f"lock is already held: {p}") from None
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"timed out waiting for lock {p}") from None
                    time.sleep(0.03)
            if os.fstat(f.fileno()).st_size == 0:
                f.seek(0)
                f.write(b"\0")
                f.flush()
            try:
                yield
            finally:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:  # pragma: no cover
            import fcntl

            fcntl.flock(f.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            try:
                yield
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    finally:
        f.close()


def active_session_ids() -> set[str]:
    """Return session IDs currently executing a live turn."""
    active: set[str] = set()
    try:
        entries = list(_cfg().ACTIVE_DIR.glob("*"))
    except OSError:
        return active
    for f in entries:
        parts = f.name.split("-", 1)
        try:
            if pid_alive(int(parts[0])) and len(parts) == 2 and parts[1]:
                active.add(parts[1])
        except (ValueError, OSError):
            continue
    return active


def register_active_tab(run_key: str, target_id: str) -> None:
    """Record the CDP target_id currently owned by an active run."""
    key, tid = _safe_marker_name(run_key), (target_id or "").strip()
    if not key or not tid:
        return
    try:
        cfg = _cfg()
        cfg.write_private(cfg.ACTIVE_TABS_DIR / key, f"{os.getpid()}:{tid}\n", fsync=False)
    except OSError:
        pass


def unregister_active_tab(run_key: str) -> None:
    key = _safe_marker_name(run_key)
    if not key:
        return
    try:
        (_cfg().ACTIVE_TABS_DIR / key).unlink(missing_ok=True)
    except OSError:
        pass


def active_tab_for_run(run_key: str) -> str:
    key = _safe_marker_name(run_key)
    if not key:
        return ""
    try:
        raw = (_cfg().ACTIVE_TABS_DIR / key).read_text(encoding="utf-8").strip()
        return raw.split(":", 1)[1].strip() if ":" in raw else raw
    except OSError:
        return ""


def active_tab_targets(*, exclude_run_key: str = "") -> set[str]:
    """Return CDP target IDs currently owned by live runs (auto-prunes dead PIDs)."""
    exclude = _safe_marker_name(exclude_run_key)
    targets: set[str] = set()
    try:
        entries = list(_cfg().ACTIVE_TABS_DIR.glob("*"))
    except OSError:
        return targets
    for f in entries:
        if exclude and f.name == exclude:
            continue
        try:
            raw = f.read_text(encoding="utf-8").strip()
            pid_s, tid = raw.split(":", 1) if ":" in raw else (f.name.split("-", 1)[0], raw)
            if not pid_alive(int(pid_s)):
                f.unlink(missing_ok=True)
                continue
            if (tid := tid.strip()):
                targets.add(tid)
        except (ValueError, OSError):
            f.unlink(missing_ok=True)
    return targets


def cancel_marker_path(sid: str) -> Path | None:
    safe = _safe_marker_name(sid)
    return (_cfg().CANCEL_DIR / f"{safe}.cancel") if safe else None


def mark_session_cancelled(sid: str) -> None:
    """Fence a cancelled session ID so zombie Gemini turns cannot run further tools."""
    marker = cancel_marker_path(sid)
    if marker is None:
        return
    try:
        _cfg().write_private(marker, f"{time.time():.3f}\n", fsync=False)
    except OSError:
        pass


def clear_session_cancelled(sid: str) -> None:
    marker = cancel_marker_path(sid)
    if marker is None:
        return
    try:
        marker.unlink(missing_ok=True)
    except OSError:
        pass


def is_session_cancelled(sid: str, *, ttl_s: float = 1800.0) -> bool:
    """Return True if ``sid`` has an active (non-expired) cancellation fence."""
    marker = cancel_marker_path(sid)
    if marker is None or not marker.exists():
        return False
    try:
        ts = float(marker.read_text(encoding="utf-8").strip() or "0")
        if ts > 0 and time.time() - ts > ttl_s:
            marker.unlink(missing_ok=True)
            return False
        return True
    except (OSError, ValueError):
        return False
