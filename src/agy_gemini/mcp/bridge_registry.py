"""Thread-safe, file-locked ACP client bridge registry and lookup."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

from agy_gemini.core import config, winplat

BRIDGES_FILE = config.STATE_DIR / "client-bridges.json"
BRIDGES_LOCK = config.STATE_DIR / "client-bridges.lock"
_configured_bridges_file = BRIDGES_FILE
_configured_bridges_lock = BRIDGES_LOCK

_BRIDGES_CACHE: tuple[str, int, int, float, dict[str, dict[str, Any]]] | None = None
_BRIDGES_CACHE_GEN = 0
_BRIDGES_CACHE_LOCK = threading.Lock()
_BRIDGES_PID_TTL_S = 2.0


def configure_paths(state_dir: Path) -> None:
    """Point bridge registry files at ``state_dir`` without import-time monkey-patching."""
    global BRIDGES_FILE, BRIDGES_LOCK, _configured_bridges_file, _configured_bridges_lock
    global _BRIDGES_CACHE, _BRIDGES_CACHE_GEN
    new_file = state_dir / "client-bridges.json"
    new_lock = state_dir / "client-bridges.lock"
    BRIDGES_FILE = new_file
    BRIDGES_LOCK = new_lock
    _configured_bridges_file = new_file
    _configured_bridges_lock = new_lock
    cp = sys.modules.get("agy_gemini.mcp.client_proxy")
    if cp is not None:
        cp.BRIDGES_FILE = new_file
        cp.BRIDGES_LOCK = new_lock
    with _BRIDGES_CACHE_LOCK:
        _BRIDGES_CACHE = None
        _BRIDGES_CACHE_GEN += 1


def _bridges_file() -> Path:
    if BRIDGES_FILE != _configured_bridges_file:
        return BRIDGES_FILE
    cp = sys.modules.get("agy_gemini.mcp.client_proxy")
    if cp is not None:
        cp_val = getattr(cp, "BRIDGES_FILE", None)
        if cp_val is not None and cp_val != _configured_bridges_file:
            return cp_val
    return BRIDGES_FILE


def _bridges_lock() -> Path:
    if BRIDGES_LOCK != _configured_bridges_lock:
        return BRIDGES_LOCK
    cp = sys.modules.get("agy_gemini.mcp.client_proxy")
    if cp is not None:
        cp_val = getattr(cp, "BRIDGES_LOCK", None)
        if cp_val is not None and cp_val != _configured_bridges_lock:
            return cp_val
    return BRIDGES_LOCK


def _read_raw_bridges() -> dict[str, dict[str, Any]]:
    data = config.read_json(_bridges_file(), {})
    return data if isinstance(data, dict) else {}


def _prune_dead(data: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        sid: e
        for sid, e in data.items()
        if isinstance(e, dict) and (int(e.get("pid") or 0) <= 0 or winplat.pid_alive(int(e["pid"])))
    }


def register_bridge(
    sid: str,
    *,
    cwd: str,
    client_kind: str = "generic",
    client_capabilities: dict[str, Any] | None = None,
    mcp_servers: list[dict[str, Any]] | None = None,
    rpc_url: str = "",
    rpc_token: str = "",
) -> None:
    global _BRIDGES_CACHE, _BRIDGES_CACHE_GEN
    if not sid:
        return
    with config.file_lock(_bridges_lock()):
        data = _prune_dead(_read_raw_bridges())
        data[sid] = {
            "sid": sid,
            "pid": os.getpid(),
            "cwd": os.path.normpath(cwd or os.getcwd()),
            "client_kind": client_kind or "generic",
            "client_capabilities": dict(client_capabilities or {}),
            "mcp_servers": list(mcp_servers or []),
            "rpc_url": rpc_url or "",
            "rpc_token": rpc_token or "",
            "updated": time.time(),
        }
        config.write_private(_bridges_file(), json.dumps(data), fsync=False)
        with _BRIDGES_CACHE_LOCK:
            _BRIDGES_CACHE = None
            _BRIDGES_CACHE_GEN += 1


def unregister_bridge(sid: str) -> None:
    global _BRIDGES_CACHE, _BRIDGES_CACHE_GEN
    if not sid:
        return
    try:
        marker = config.activity_ts_path(sid)
        if marker is not None:
            marker.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        with config.file_lock(_bridges_lock()):
            data = _prune_dead(_read_raw_bridges())
            if sid in data:
                data.pop(sid, None)
                config.write_private(_bridges_file(), json.dumps(data), fsync=False)
                with _BRIDGES_CACHE_LOCK:
                    _BRIDGES_CACHE = None
                    _BRIDGES_CACHE_GEN += 1
    except OSError:
        pass


def active_bridges() -> dict[str, dict[str, Any]]:
    global _BRIDGES_CACHE, _BRIDGES_CACHE_GEN
    with _BRIDGES_CACHE_LOCK:
        gen = _BRIDGES_CACHE_GEN
    bfile = _bridges_file()
    try:
        st = bfile.stat()
    except OSError:
        with _BRIDGES_CACHE_LOCK:
            _BRIDGES_CACHE = None
            _BRIDGES_CACHE_GEN += 1
        return {}
    now, key_path = time.monotonic(), str(bfile)
    with _BRIDGES_CACHE_LOCK:
        cached = _BRIDGES_CACHE
    if (
        cached
        and cached[0] == key_path
        and cached[1] == st.st_mtime_ns
        and cached[2] == st.st_size
        and (now - cached[3]) < _BRIDGES_PID_TTL_S
    ):
        return dict(cached[4])
    alive = _prune_dead(_read_raw_bridges())
    with _BRIDGES_CACHE_LOCK:
        if _BRIDGES_CACHE_GEN == gen:
            _BRIDGES_CACHE = (key_path, st.st_mtime_ns, st.st_size, now, alive)
    return dict(alive)


def _disambiguate_by_active_turn(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    live_sids = config.active_session_ids()
    if not live_sids:
        return None
    running = [e for e in entries if str(e.get("sid") or "").strip() in live_sids]
    return running[0] if len(running) == 1 else None


def resolve_bridge(project_or_cwd: str = "", *, sid: str = "", allow_ambiguous: bool = True) -> dict[str, Any] | None:
    cp = sys.modules.get("agy_gemini.mcp.client_proxy")
    fn = getattr(cp, "active_bridges", active_bridges) if cp is not None else active_bridges
    bridges = fn()
    if not bridges:
        return None
    if (clean_sid := (sid or "").strip()):
        return bridges.get(clean_sid)
    target = os.path.normpath(project_or_cwd) if project_or_cwd else ""
    if target:
        best: list[dict[str, Any]] = []
        best_len = -1
        for entry in bridges.values():
            bcwd = os.path.normpath(str(entry.get("cwd") or ""))
            if bcwd and (config.is_under(target, bcwd) or config.is_under(bcwd, target)):
                if len(bcwd) > best_len:
                    best, best_len = [entry], len(bcwd)
                elif len(bcwd) == best_len:
                    best.append(entry)
        if len(best) == 1:
            return best[0]
        if len(best) > 1:
            if (unique := _disambiguate_by_active_turn(best)) is not None:
                return unique
            return max(best, key=lambda e: float(e.get("updated") or 0)) if allow_ambiguous else None
    if len(bridges) == 1:
        return next(iter(bridges.values()))
    if (unique := _disambiguate_by_active_turn(list(bridges.values()))) is not None:
        return unique
    if not target and allow_ambiguous:
        return max(bridges.values(), key=lambda e: float(e.get("updated") or 0))
    return None
