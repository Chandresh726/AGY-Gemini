"""Filesystem paths, server.env settings, and host <-> sandbox virtual path mapping."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from agy_gemini.core import io as _io
from agy_gemini.core.winplat import split_args

APP_NAME = "AGY-Gemini"
STATE_FOLDER = ".agy-gemini"
SANDBOX_PATH = "/workspace"
DEFAULT_PORT = 8791
DEFAULT_CDP_PORT = 9333
DEFAULT_CONNECTOR = "AGY-Gemini"

MEDIA_EXTS: tuple[str, ...] = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg",
    ".mp3", ".wav", ".ogg", ".m4a", ".flac", ".aac",
    ".mp4", ".webm", ".mov", ".mkv",
)
EXT_FOR_MIME: dict[str, str] = {
    "image/png": ".png", "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/gif": ".gif",
    "image/webp": ".webp", "image/bmp": ".bmp", "image/svg+xml": ".svg",
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/mpeg": ".mp3", "audio/mp3": ".mp3",
    "audio/ogg": ".ogg", "audio/mp4": ".m4a", "audio/flac": ".flac", "audio/aac": ".aac",
    "video/mp4": ".mp4", "video/webm": ".webm", "video/quicktime": ".mov",
}


def default_home() -> Path:
    raw = (os.environ.get("AGY_GEMINI_HOME") or "").strip()
    if raw:
        return Path(raw).expanduser()
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / APP_NAME


HOME = default_home()
CONFIG = Path(os.environ.get("AGY_GEMINI_CONFIG") or (HOME / "config.env")).expanduser()
SERVER_ENV = Path(os.environ.get("AGY_GEMINI_SERVER_ENV") or (HOME / "server.env")).expanduser()
ACCOUNTS_REGISTRY = Path(os.environ.get("AGY_GEMINI_ACCOUNTS_REGISTRY") or (HOME / "accounts.json")).expanduser()


def _initial_setting(name: str, default: str = "") -> str:
    raw = os.environ.get(name)
    if raw is None:
        raw = _io.read_env_file(CONFIG).get(name)
    return (raw if raw is not None else default).strip()


def _path_from_env(name: str, default: Path) -> Path:
    raw = _initial_setting(name)
    return Path(raw).expanduser() if raw else default


CACHE_DIR = _path_from_env("AGY_GEMINI_CACHE", HOME / "cache")
STATE_DIR = _path_from_env("AGY_GEMINI_STATE", HOME / "state")
LOGS_DIR = HOME / "logs"
TMP_DIR = HOME / "tmp"
SESS_DIR = CACHE_DIR / "sessions"
ACTIVE_DIR = CACHE_DIR / "active"
ACTIVE_TABS_DIR = CACHE_DIR / "active-tabs"
CANCEL_DIR = CACHE_DIR / "cancelled"
CLI_LAST_DIR = CACHE_DIR / "cli-last"
AGENT_LOG = CACHE_DIR / "agent.log"
ACCOUNT_CACHE = CACHE_DIR / "accounts.json"
USAGE_CACHE = CACHE_DIR / "usage.json"
BROWSER_LOG = CACHE_DIR / "browser.log"
BROWSER_PID = CACHE_DIR / "browser.pid"
WARM_TAB_FILE = CACHE_DIR / "warm-tab.json"
SESSION_TABS_FILE = CACHE_DIR / "session-tabs.json"
DELETE_QUEUE_FILE = CACHE_DIR / "delete-queue.json"
DELETE_FAILED_FILE = CACHE_DIR / "delete-failed.json"
BROWSER_PROFILE = _path_from_env("AGY_GEMINI_BROWSER_PROFILE", HOME / "browser-profile")
SERVER_LOG = LOGS_DIR / "server.log"
SERVER_PID = LOGS_DIR / "server.pid"
HOUSEKEEPING_LOG = LOGS_DIR / "housekeeping.log"

TIMEOUT = _initial_setting("AGY_GEMINI_TIMEOUT", "3600") or "3600"
WINDOW = _initial_setting("AGY_GEMINI_WINDOW", "0") or "0"
BRIDGE_CMD = split_args(_initial_setting("AGY_GEMINI_BRIDGE", "")) or [sys.executable, "-m", "agy_gemini.runtime.bridge"]


# ---------------------------------------------------------------- server.env & path mapping
def default_workspace() -> str:
    return str(HOME / "workspace")


def _parse_extra_roots(raw: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    seen: set[str] = {SANDBOX_PATH}
    for entry in re.split(r"[;\n]", raw or ""):
        item = entry.strip().strip('"')
        if not item:
            continue
        if "=" in item and item.startswith("/"):
            prefix, host_raw = item.split("=", 1)
            prefix = "/" + prefix.strip().strip("/")
        else:
            host_raw = item
            base = Path(os.path.expanduser(host_raw.strip().strip('"'))).name or "extra"
            prefix = "/" + re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-")
        host = os.path.realpath(os.path.expanduser(host_raw.strip().strip('"')))
        if prefix and prefix != "/" and prefix not in seen:
            seen.add(prefix)
            out.append((prefix, host))
    return out


def server_settings(env: dict[str, str] | None = None) -> dict:
    """Server settings from server.env (or an explicit mapping), with defaults filled in."""
    raw = dict(_io.read_env_file(SERVER_ENV) if env is None else env)
    try:
        port = int(str(raw.get("PORT") or DEFAULT_PORT).strip())
    except ValueError:
        port = DEFAULT_PORT
    public_url = (raw.get("PUBLIC_URL") or f"http://127.0.0.1:{port}").rstrip("/")
    access = (raw.get("ACCESS") or "sandbox").strip().lower()
    workspace = raw.get("WORKSPACE") or default_workspace()
    extra_roots = _parse_extra_roots(str(raw.get("SANDBOX_EXTRA_ROOTS", "") or ""))
    client_profile = (raw.get("CLIENT_PROFILE") or raw.get("AGY_GEMINI_CLIENT_PROFILE") or "").strip().lower()
    if client_profile == "t3":
        cand = Path.home() / ".t3" / "worktrees"
        if cand.is_dir() and not any(p == "/t3-worktrees" for p, _ in extra_roots):
            extra_roots.append(("/t3-worktrees", os.path.realpath(str(cand))))
    extra_rx = [
        os.path.realpath(os.path.expanduser(p.strip().strip('"')))
        for p in re.split(r"[;\n]", str(raw.get("SANDBOX_EXTRA_RX", "") or "").strip())
        if p.strip()
    ]
    return {
        "PORT": port,
        "PUBLIC_URL": public_url,
        "ACCESS": "full" if access == "full" else "sandbox",
        "WORKSPACE": os.path.realpath(os.path.expanduser(workspace)),
        "SANDBOX_EXTRA_ROOTS": extra_roots,
        "CLIENT_PROFILE": client_profile,
        "SANDBOX_EXTRA_RX": extra_rx,
        "ALLOW_NETWORK": "1" if str(raw.get("ALLOW_NETWORK", "1")).strip() == "1" else "0",
        "STATE_DIR": str(Path(raw.get("STATE_DIR") or STATE_DIR).expanduser()),
        "env": raw,
    }


def _norm(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def sandbox_root() -> str | None:
    roots = sandbox_roots()
    return roots[0][1] if roots else None


def sandbox_roots() -> list[tuple[str, str]]:
    settings = server_settings()
    if settings["ACCESS"] == "full":
        return []
    primary = os.path.realpath(settings["WORKSPACE"])
    roots = [(SANDBOX_PATH, primary)]
    seen = {_norm(primary)}
    for prefix, host_dir in settings.get("SANDBOX_EXTRA_ROOTS") or []:
        if host_dir and os.path.isdir(host_dir):
            real_dir = os.path.realpath(host_dir)
            if _norm(real_dir) not in seen:
                seen.add(_norm(real_dir))
                roots.append((prefix, real_dir))
    return roots


def activity_path() -> Path:
    raw = _initial_setting("AGY_GEMINI_ACTIVITY")
    if raw:
        return Path(raw).expanduser()
    state = (_io.read_env_file(SERVER_ENV).get("STATE_DIR") or "").strip()
    return (Path(state).expanduser() if state else STATE_DIR) / "activity.jsonl"


def activity_ts_dir() -> Path:
    return activity_path().parent / "activity-ts"


_VALID_ACTIVITY_SID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")


def activity_ts_path(sid: str, activity_file: Path | None = None) -> Path | None:
    cleaned = (sid or "").strip()
    if not cleaned or ".." in cleaned or not _VALID_ACTIVITY_SID_RE.fullmatch(cleaned):
        return None
    base = activity_file.parent / "activity-ts" if activity_file is not None else activity_ts_dir()
    return base / f"{cleaned}.ts"


def to_model_path(host: str) -> str | None:
    roots = sandbox_roots()
    if not roots:
        return host
    real = os.path.realpath(host)
    h = _norm(real)
    for prefix, root in sorted(roots, key=lambda pair: len(pair[1]), reverse=True):
        r = _norm(root)
        if h == r:
            return prefix
        if h.startswith(r.rstrip("\\/") + os.sep):
            rel = real[len(root.rstrip("\\/")) + 1:]
            return prefix + "/" + rel.replace("\\", "/")
    return None


def to_host_path(path: str) -> str:
    roots = sandbox_roots()
    if not roots:
        return path
    text = path.replace("\\", "/")
    for prefix, root in roots:
        if text == prefix or text.startswith(prefix + "/"):
            rel = text[len(prefix):].strip("/")
            return os.path.join(root, *rel.split("/")) if rel else root
    if not os.path.isabs(path) and not text.startswith("/"):
        return os.path.join(roots[0][1], path)
    return path


def is_under(path: Path | str, root: Path | str) -> bool:
    p = os.path.normcase(os.path.abspath(str(path)))
    r = os.path.normcase(os.path.abspath(str(root)))
    return p == r or p.startswith(r if r.endswith(os.sep) else r + os.sep)
