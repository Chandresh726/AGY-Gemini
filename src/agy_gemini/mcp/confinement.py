"""Workspace path confinement, sandbox roots, and cached skill-root resolution."""

from __future__ import annotations

import functools
import os
import re
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any

from agy_gemini.core import config, winplat
from agy_gemini.mcp import client_proxy
from agy_gemini.runtime import skills

_SKILL_ROOTS_TTL_S = 8.0
_SKILL_ROOTS_MAX_ENTRIES = 64
_SKILL_ROOTS_CACHE: dict[tuple[str, str, str, str], tuple[float, tuple[tuple[str, str], ...]]] = {}
_SKILL_ROOTS_CACHE_LOCK = threading.Lock()


def _srv():
    return sys.modules.get("agy_gemini.mcp.server")


def _cfg(name: str, default: Any = None) -> Any:
    srv = _srv()
    return getattr(srv, name, default) if srv is not None else default


def _U(p: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.realpath(str(p)))


def _under(path: str, roots: list[str]) -> bool:
    return any(config.is_under(path, r) for r in roots)


def _split_paths(raw: str) -> list[str]:
    return [x.strip().strip('"') for x in re.split(r"[;\n]", raw or "") if x.strip()]


def build_protection_lists(
    *,
    here: Path,
    state_dir: Path,
    full: bool,
    client_profile: str,
) -> tuple[list[str], list[str], list[str], set[str]]:
    """Compute (HIDDEN, UNHIDE, READONLY, WRITABLE) path lists without disk writes."""
    self_edit_env = config.setting("AGY_GEMINI_ALLOW_SELF_EDIT").strip()
    allow_self_edit = (self_edit_env == "1") or (full and self_edit_env != "0")

    hidden = [
        *([] if allow_self_edit else [str(here)]),
        str(config.HOME),
        str(config.CONFIG),
        str(config.SERVER_ENV),
        str(config.CACHE_DIR),
        str(config.STATE_DIR),
        str(state_dir),
        str(config.LOGS_DIR),
        str(config.TMP_DIR),
        str(config.BROWSER_PROFILE),
        *(os.path.expanduser(p) for p in _split_paths(config.setting("AGY_GEMINI_HIDDEN"))),
    ]
    unhide = [
        _U(config.HOME / "skills"),
        *(_U(os.path.expanduser(p)) for p in _split_paths(config.setting("AGY_GEMINI_ALLOW"))),
    ]
    readonly = [
        _U(p)
        for p in (
            Path.home() / ".gitconfig",
            Path.home() / ".ssh",
            Path.home() / "Documents" / "PowerShell",
            Path.home() / "Documents" / "WindowsPowerShell",
        )
    ]
    if client_profile == "t3":
        t3_root = Path.home() / ".t3"
        hidden.append(str(t3_root))
        unhide.append(_U(t3_root / "worktrees"))
        if full:
            t3_att = _U(t3_root / "userdata" / "attachments")
            unhide.append(t3_att)
            readonly.append(t3_att)

    hidden = sorted({_U(p) for p in hidden})
    unhide = sorted(set(unhide))
    readonly += [_U(os.path.expanduser(p)) for p in _split_paths(config.setting("AGY_GEMINI_READONLY"))]
    writable = {_U(os.path.expanduser(p)) for p in _split_paths(config.setting("AGY_GEMINI_WRITABLE"))}
    readonly = [p for p in dict.fromkeys(readonly) if p not in writable and (not _under(p, hidden) or _under(p, unhide))]
    return hidden, unhide, readonly, writable


@functools.lru_cache(maxsize=4)
def _sandbox_roots_cached(full: bool, root: str, extra_roots: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    if full:
        return ()
    sandbox_path = _cfg("SANDBOX_PATH", config.SANDBOX_PATH)
    roots, seen = [(sandbox_path, root)], {_U(root)}
    for prefix, host_dir in extra_roots:
        if host_dir and os.path.isdir(host_dir) and _U(host_dir) not in seen:
            seen.add(_U(host_dir))
            roots.append((prefix, host_dir))
    return tuple(roots)


def clear_skill_roots_cache() -> None:
    with _SKILL_ROOTS_CACHE_LOCK:
        _SKILL_ROOTS_CACHE.clear()


def _sandbox_roots() -> tuple[tuple[str, str], ...]:
    return _sandbox_roots_cached(
        bool(_cfg("FULL", False)),
        str(_cfg("ROOT", "")),
        tuple(_cfg("EXTRA_ROOTS", ())),
    )


def _is_hidden(full: str) -> bool:
    p = _U(full)
    hidden = _cfg("HIDDEN", [])
    unhide = _cfg("UNHIDE", [])
    return _under(p, hidden) and not (unhide and _under(p, unhide))


def _matching_root(full: str) -> tuple[str, str] | None:
    for prefix, root in sorted(_sandbox_roots(), key=lambda pair: len(pair[1]), reverse=True):
        if config.is_under(full, root):
            return prefix, root
    return None


def _session_default_cwd() -> str | None:
    from agy_gemini.mcp import activity

    sid = activity._current_turn_sid.get()
    if not sid:
        return None
    try:
        br = client_proxy.resolve_bridge("", sid=sid)
    except Exception:
        return None
    cand = str((br or {}).get("cwd") or "").strip()
    return cand if cand and os.path.isabs(cand) and os.path.isdir(cand) else None


def _get_session_default_cwd() -> str | None:
    fn = _cfg("_session_default_cwd", _session_default_cwd)
    return fn()


def _translate_sandbox_cwd(cwd: str | None) -> str:
    raw = (cwd or "").strip()
    if not raw:
        return _get_session_default_cwd() or str(_cfg("ROOT", ""))
    norm = raw.replace("\\", "/")
    for prefix, root in _sandbox_roots():
        if norm == prefix or norm.startswith(prefix + "/"):
            rel = norm[len(prefix):].lstrip("/")
            return os.path.realpath(os.path.join(root, *rel.split("/"))) if rel else root
    return raw


def _sandbox_skill_roots(cwd: str | None = None) -> tuple[tuple[str, str], ...]:
    if _cfg("FULL", False):
        return ()
    eff_cwd = _translate_sandbox_cwd(cwd)
    root_key = str(_cfg("ROOT", ""))
    cache_key = (eff_cwd, root_key, config.setting("AGY_GEMINI_SKILLS_DIRS"), str(config.HOME))
    now = time.monotonic()
    with _SKILL_ROOTS_CACHE_LOCK:
        cached = _SKILL_ROOTS_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) < _SKILL_ROOTS_TTL_S:
            return cached[1]
    discovered = tuple((skills.sandbox_virtual_root(sk), str(sk.root_dir)) for sk in skills.discover_skills(eff_cwd))
    with _SKILL_ROOTS_CACHE_LOCK:
        if len(_SKILL_ROOTS_CACHE) >= _SKILL_ROOTS_MAX_ENTRIES:
            for k in [k for k, (ts, _) in _SKILL_ROOTS_CACHE.items() if (now - ts) >= _SKILL_ROOTS_TTL_S]:
                _SKILL_ROOTS_CACHE.pop(k, None)
            while len(_SKILL_ROOTS_CACHE) >= _SKILL_ROOTS_MAX_ENTRIES:
                _SKILL_ROOTS_CACHE.pop(next(iter(_SKILL_ROOTS_CACHE)))
        _SKILL_ROOTS_CACHE[cache_key] = (now, discovered)
    return discovered


def _matching_skill_root(full: str, cwd: str | None = None) -> tuple[str, str] | None:
    for prefix, root in sorted(_sandbox_skill_roots(cwd), key=lambda pair: len(pair[1]), reverse=True):
        if config.is_under(full, root):
            return prefix, root
    return None


def check(full: str, path: str, write: bool = False, cwd: str | None = None) -> str:
    if _cfg("FULL", False):
        if _is_hidden(full):
            raise ValueError(f"'{path}' is protected and not accessible")
        if write and _under(full, _cfg("READONLY", [])):
            raise ValueError(f"'{path}' is protected and read-only")
    elif _matching_root(full) is None:
        if _matching_skill_root(full, cwd=cwd) is not None:
            if write:
                raise ValueError(f"'{path}' is protected and read-only")
        else:
            raise ValueError(f"'{path}' is outside the workspace")
    return full


def allowed(full: str, write: bool = False, cwd: str | None = None) -> bool:
    try:
        check(full, full, write, cwd=cwd)
        return True
    except ValueError:
        return False


def _map_virtual_prefix_full(raw: str) -> str:
    norm = raw.replace("\\", "/")
    settings = _cfg("_SETTINGS", {}) or {}
    sandbox_path = _cfg("SANDBOX_PATH", config.SANDBOX_PATH)
    for prefix, host_root in (*settings.get("SANDBOX_EXTRA_ROOTS", ()), (sandbox_path, settings.get("WORKSPACE", ""))):
        if host_root and (norm == prefix or norm.startswith(prefix + "/")) and not os.path.exists(raw):
            rel = norm[len(prefix):].lstrip("/")
            return os.path.join(host_root, *rel.split("/")) if rel else host_root
    return raw


def _resolve_joined(path: str, write: bool = False, cwd: str | None = None) -> tuple[str, str, bool]:
    resolve_fn = _cfg("resolve", resolve)
    if _cfg("FULL", False):
        home = str(_cfg("HOME", str(Path.home())))
        p = _map_virtual_prefix_full(os.path.expanduser((path or ".").strip()))
        is_abs = os.path.isabs(p) or bool(re.match(r"^[A-Za-z]:", p))
        if not is_abs:
            eff_cwd = cwd or _get_session_default_cwd()
            base = resolve_fn(eff_cwd, write=False) if eff_cwd else home
        else:
            base = home
        return os.path.join(base, p), base, False
    p = (path or ".").strip().replace("\\", "/")
    base, matched, matched_skill = str(_cfg("ROOT", "")), False, False
    for prefix, root in _sandbox_roots():
        if p == prefix or p.startswith(prefix + "/"):
            p, base, matched = p[len(prefix):].lstrip("/") or ".", root, True
            break
    if not matched and (p == skills.SKILLS_VIRTUAL_PREFIX or p.startswith(skills.SKILLS_VIRTUAL_PREFIX + "/")):
        for prefix, root in sorted(_sandbox_skill_roots(cwd), key=lambda pair: len(pair[0]), reverse=True):
            if p == prefix or p.startswith(prefix + "/"):
                p, base, matched, matched_skill = p[len(prefix):].lstrip("/") or ".", root, True, True
                break
        if not matched:
            raise ValueError(f"Unknown skill path '{path}'")
    if matched_skill and write:
        raise ValueError(f"'{path}' is protected and read-only")
    if not matched and (os.path.isabs(p) or re.match(r"^[A-Za-z]:", p)):
        raise ValueError(f"Absolute paths must be under {', '.join(pfx for pfx, _ in _sandbox_roots())}")
    if not matched and cwd:
        base = resolve_fn(cwd, write=False)
    return os.path.join(base, p), base, matched_skill


def resolve(path: str, write: bool = False, cwd: str | None = None) -> str:
    joined, base, matched_skill = _resolve_joined(path, write=write, cwd=cwd)
    full = os.path.realpath(joined)
    if matched_skill and not config.is_under(full, base):
        raise ValueError(f"'{path}' escapes its skill directory")
    return check(full, path, write, cwd=cwd)


def resolve_delete_target(path: str, cwd: str | None = None) -> tuple[str, str, str]:
    """Resolve a regular-file deletion target, rejecting symlinks/junctions before unlink."""
    joined, _, _ = _resolve_joined(path, write=True, cwd=cwd)
    stripped = joined.rstrip("/\\")
    leaf = os.path.basename(stripped)
    if not leaf or leaf in (".", ".."):
        raise ValueError(f"{path!r} is not a regular file")
    parent_real = os.path.realpath(os.path.dirname(stripped) or ".")
    check(parent_real, path, write=True, cwd=cwd)
    unresolved = os.path.join(parent_real, leaf)
    if config.is_junction_or_symlink(unresolved):
        raise ValueError(f"refusing to delete symlink/junction: {shown(unresolved, cwd=cwd)}")
    resolve_fn = _cfg("resolve", resolve)
    full = resolve_fn(path, write=True, cwd=cwd)
    if config.is_junction_or_symlink(full):
        raise ValueError(f"refusing to delete symlink/junction: {shown(full, cwd=cwd)}")
    if not os.path.exists(full):
        raise FileNotFoundError(f"No such file: {shown(full, cwd=cwd)}")
    if not os.path.isfile(full):
        raise ValueError(f"{shown(full, cwd=cwd)} is not a regular file")
    return full, unresolved, parent_real


def open_checked(full: str, flags: int, *, write: bool = False, cwd: str | None = None) -> int:
    fd = os.open(full, flags | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0), 0o666)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{shown(full, cwd=cwd)} is not a regular file")
        if (real := winplat.final_path_by_handle(fd)):
            check(real, shown(full, cwd=cwd), write=write, cwd=cwd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def shown(full: str, cwd: str | None = None) -> str:
    if _cfg("FULL", False):
        return str(full)
    match = _matching_root(full) or _matching_skill_root(full, cwd=cwd)
    if match is None:
        return str(_cfg("SANDBOX_PATH", config.SANDBOX_PATH))
    rel = os.path.relpath(full, match[1])
    return match[0] if rel == "." else f"{match[0]}/{rel.replace(os.sep, '/')}"
