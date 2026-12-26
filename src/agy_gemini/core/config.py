"""Settings, state locations, model catalog, and private-file/HTTP helpers for AGY-Gemini."""

from __future__ import annotations

import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from agy_gemini.core.winplat import split_args

APP_NAME = "AGY-Gemini"
STATE_FOLDER = ".agy-gemini"
SANDBOX_PATH = "/workspace"
DEFAULT_PORT = 8791
DEFAULT_CDP_PORT = 9333
DEFAULT_CONNECTOR = "AGY-Gemini"


def default_home() -> Path:
    raw = (os.environ.get("AGY_GEMINI_HOME") or "").strip()
    if raw:
        return Path(raw).expanduser()
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / APP_NAME


HOME = default_home()
CONFIG = Path(os.environ.get("AGY_GEMINI_CONFIG") or (HOME / "config.env")).expanduser()
SERVER_ENV = Path(os.environ.get("AGY_GEMINI_SERVER_ENV") or (HOME / "server.env")).expanduser()

_ENV_FILE_CACHE: dict[str, tuple[int, int, dict[str, str]]] = {}


def read_env_file(path: Path | str) -> dict[str, str]:
    """Read KEY=VALUE lines ('#' comments, optional 'export ', optional quotes, ~ and $VARS)."""
    p = Path(path).expanduser()
    key_str = str(p)
    try:
        st = p.stat()
    except OSError:
        _ENV_FILE_CACHE.pop(key_str, None)
        return {}
    cached = _ENV_FILE_CACHE.get(key_str)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return dict(cached[2])
    out: dict[str, str] = {}
    try:
        text = p.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        _ENV_FILE_CACHE.pop(key_str, None)
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = (x.strip() for x in line.split("=", 1))
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
            out[k] = os.path.expandvars(os.path.expanduser(v))
    _ENV_FILE_CACHE[key_str] = (st.st_mtime_ns, st.st_size, out)
    return dict(out)


_FROM_FILE: dict[str, str] = {}
for _k, _v in read_env_file(CONFIG).items():
    if _k not in os.environ:
        os.environ[_k] = _v
        _FROM_FILE[_k] = _v
if os.environ.get("AGY_GEMINI_PATH"):
    os.environ["PATH"] = os.environ["AGY_GEMINI_PATH"] + os.pathsep + os.environ.get("PATH", "")


def _path_from_env(name: str, default: Path) -> Path:
    raw = (os.environ.get(name) or "").strip()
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

VALID_MODELS = ("auto", "helium", "neon", "carbon")
LEGACY_MODEL_ALIASES = {
    "fast": "helium",
    "deep": "neon",
    "code": "carbon",
}
MODEL_PICKER_LABELS = {
    "auto": "Auto",
    "helium": "Everyday help",
    "neon": "Deeper analysis",
    "carbon": "Code and complex work",
}
MODEL_DESCRIPTIONS = {
    "auto": "Auto",
    "helium": "Helium",
    "neon": "Neon",
    "carbon": "Carbon",
}
FALLBACK_MODEL = "auto"
VALID_MODES = ("chat", "task")
DEFAULT_MODE = "chat"
DEFAULT_THOUGHT_LEVEL = "medium"
DEFAULT_THINKING_LEVELS: tuple[dict[str, str], ...] = (
    {"value": "low", "name": "Low", "description": "Fast and efficient"},
    {"value": "medium", "name": "Medium", "description": "Balanced depth"},
    {"value": "high", "name": "High", "description": "Extra thorough"},
)
_MODE_QUOTA_STRONG = re.compile(
    r"\b(?:quota|limit) resets?\b|\breached\b.{0,50}\b(?:quota|limit)\b|"
    r"\b(?:quota|limit)\s+(?:reached|exceeded|exhausted)\b|"
    r"\b(?:try|available) again\s+(?:later|tomorrow|at\b|after\b|in\b)",
    re.I,
)
_MODE_QUOTA_SOFT = re.compile(r"\b(?:session|weekly|daily|monthly|usage)\s+(?:limit|quota)\b", re.I)
_MODE_PLAN_LOCK = re.compile(r"\bupgrade\b|\brequires? (?:an? |the )?(?:subscription|paid plan)\b", re.I)
TIMEOUT = (os.environ.get("AGY_GEMINI_TIMEOUT") or "3600").strip()
WINDOW = (os.environ.get("AGY_GEMINI_WINDOW") or "0").strip()
BRIDGE_CMD = split_args(os.environ.get("AGY_GEMINI_BRIDGE", "")) or [sys.executable, "-m", "agy_gemini.runtime.bridge"]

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

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_DEFAULT_OPENER = urllib.request.build_opener()


# ---------------------------------------------------------------- model catalog
def account_cache_data() -> dict:
    data = read_json(ACCOUNT_CACHE, {})
    return data if isinstance(data, dict) else {}


def _pick_account_entry(account: str | None = None) -> dict:
    data = account_cache_data()
    acct = (account if account is not None else (effective_setting("AGY_GEMINI_ACCOUNT", "")[0] or "")).strip().lower()
    if acct and isinstance(data.get(acct), dict):
        return data[acct]
    default_entry = data.get("default")
    if isinstance(default_entry, dict) and isinstance(default_entry.get("modes_catalog"), list) and default_entry["modes_catalog"]:
        return default_entry
    entries = [
        v for v in data.values()
        if isinstance(v, dict) and isinstance(v.get("modes_catalog"), list) and v["modes_catalog"]
    ]
    if len(entries) == 1:
        return entries[0]
    return default_entry if isinstance(default_entry, dict) else {}


def _slug_model_id(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text or "").strip().lower()).strip("-")[:32]


def _normalize_catalog_entry(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    raw_id = str(raw.get("id") or "").strip().lower()
    label = str(raw.get("label") or "").strip()
    model_name = str(raw.get("model_name") or "").strip()
    is_auto = raw_id == "auto" or _norm_mode_key(label) == "auto"
    if is_auto:
        mid = "auto"
        display_name = label or "Auto"
    else:
        if model_name:
            mid = _slug_model_id(model_name) or LEGACY_MODEL_ALIASES.get(raw_id, raw_id)
            display_name = model_name
        else:
            mid = LEGACY_MODEL_ALIASES.get(raw_id, raw_id)
            display_name = MODEL_DESCRIPTIONS.get(mid) or str(raw.get("display_name") or label or mid)
    if not mid or not display_name:
        return None
    entry = dict(raw)
    entry["id"] = mid
    entry["display_name"] = display_name
    if raw_id in LEGACY_MODEL_ALIASES and raw_id != mid:
        entry["legacy_id"] = raw_id
    return entry


def cached_modes_catalog(account: str | None = None) -> list[dict]:
    """Return cached live Gemini mode picker entries for ``account``."""
    raw = _pick_account_entry(account).get("modes_catalog")
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        norm = _normalize_catalog_entry(item)
        if norm and norm["id"] not in seen:
            seen.add(norm["id"])
            out.append(norm)
    return out


def _norm_mode_key(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").replace("&", " and ").strip()).lower()


def normalize_model_id(raw: str | None, account: str | None = None, *, mode: str | None = None) -> str:
    """Normalize a model identifier (including legacy fast/deep/code aliases) to its canonical ID."""
    key = (raw or "").strip().lower()
    if not key:
        return ""
    if (entry := cached_mode_entry(key, account, mode=mode)):
        return str(entry["id"])
    if key in LEGACY_MODEL_ALIASES:
        return LEGACY_MODEL_ALIASES[key]
    return key


def cached_mode_entry(model_id: str, account: str | None = None, *, mode: str | None = None) -> dict | None:
    """Look up a discovered mode entry by id, legacy alias, model_name, or label (case-insensitive)."""
    key = _norm_mode_key(model_id)
    if not key:
        return None
    norm_mode = str(mode or "").strip().lower()
    if norm_mode == "task":
        catalogs = [cached_task_modes_catalog(account), cached_modes_catalog(account)]
    else:
        catalogs = [cached_modes_catalog(account)]
    for catalog in catalogs:
        for entry in catalog:
            if key in (
                _norm_mode_key(entry.get("id") or ""),
                _norm_mode_key(entry.get("legacy_id") or ""),
                _norm_mode_key(entry.get("model_name") or ""),
                _norm_mode_key(entry.get("label") or ""),
            ):
                return entry
        canonical_key = LEGACY_MODEL_ALIASES.get(key, key)
        if canonical_key != key:
            for entry in catalog:
                if canonical_key == _norm_mode_key(entry.get("id") or ""):
                    return entry
    return None


def mode_is_plan_locked(entry: dict) -> bool:
    """Return True when a locked entry carries an explicit plan/subscription lock signal."""
    if not entry.get("locked"):
        return False
    sublabel = str(entry.get("sublabel") or "").strip()
    if _MODE_QUOTA_STRONG.search(sublabel):
        return False
    return bool(entry.get("has_lock")) or bool(_MODE_PLAN_LOCK.search(sublabel))


def mode_quota_message(entry: dict) -> str:
    """Read quota details, including from catalogs written before quota was tracked."""
    explicit = str(entry.get("quota_message") or "").strip()
    if entry.get("locked") and explicit:
        return explicit
    message = str(entry.get("sublabel") or "").strip()
    if _MODE_QUOTA_STRONG.search(message):
        return message
    if not entry.get("locked"):
        return ""
    return message if _MODE_QUOTA_SOFT.search(message) and not _MODE_PLAN_LOCK.search(message) else ""


def task_mode_enabled(account: str | None = None) -> bool:
    """Return True unless the cached account explicitly recorded ``task_mode: false``."""
    entry = _pick_account_entry(account)
    if isinstance(entry.get("task_mode"), bool):
        return entry["task_mode"]
    return True


def cached_task_modes_catalog(account: str | None = None) -> list[dict]:
    """Return cached live Gemini Task-mode picker entries for ``account``."""
    raw = _pick_account_entry(account).get("task_modes_catalog")
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        norm = _normalize_catalog_entry(item)
        if norm and norm["id"] != "auto" and norm["id"] not in seen:
            seen.add(norm["id"])
            out.append(norm)
    return out


def cached_task_mode_ids(account: str | None = None) -> list[str]:
    """Return canonical model IDs available in Task mode (if probed), else empty list."""
    raw = _pick_account_entry(account).get("task_mode_ids")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        mid = normalize_model_id(str(item or ""), account)
        if mid and mid != "auto" and mid not in seen:
            seen.add(mid)
            out.append(mid)
    return out


def cached_thinking_levels(account: str | None = None) -> list[dict[str, str]]:
    """Return cached Thinking level choices for Chat mode, falling back to defaults."""
    raw = _pick_account_entry(account).get("thinking_levels")
    if isinstance(raw, list):
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            val = re.sub(r"[^a-z0-9]+", "_", str(item.get("value") or "").strip().lower()).strip("_")
            name = str(item.get("name") or "").strip()
            if not val or not name or val in seen:
                continue
            seen.add(val)
            entry: dict[str, str] = {"value": val, "name": name}
            if (desc := str(item.get("description") or "").strip()):
                entry["description"] = desc
            out.append(entry)
        if out:
            return out
    return [dict(x) for x in DEFAULT_THINKING_LEVELS]


def available_modes_for_account(account: str | None = None) -> list[dict[str, str]]:
    """Return ACP mode choices (Chat, plus Task when supported by the account)."""
    modes = [{"value": "chat", "name": "Chat", "description": "Standard Gemini chat with optional thinking level"}]
    if task_mode_enabled(account):
        modes.append({"value": "task", "name": "Task", "description": "Gemini Task mode for multi-step work"})
    return modes


def valid_mode(raw: str | None, account: str | None = None) -> str:
    value = (raw or "").strip().lower()
    if value == "task" and task_mode_enabled(account):
        return "task"
    return "chat"


def available_models_for_mode(mode: str, account: str | None = None, *, include_quota: bool = True) -> list[dict[str, str]]:
    """Return unlocked model choices for ``mode`` ('chat' or 'task') in Gemini Web order."""
    norm_mode = "task" if str(mode or "").strip().lower() == "task" else "chat"
    if norm_mode == "task":
        task_catalog = cached_task_modes_catalog(account)
        if task_catalog:
            choices = [
                m for m in task_catalog
                if str(m["id"]) != "auto" and (not m.get("locked") or (include_quota and mode_quota_message(m)))
            ]
            if not choices:
                return [{"modelId": "helium", "name": MODEL_DESCRIPTIONS["helium"]}]
            return [{"modelId": str(m["id"]), "name": str(m["display_name"])} for m in choices]
    catalog = cached_modes_catalog(account)
    if not catalog:
        ids = ("helium", "neon", "carbon") if norm_mode == "task" else ("auto", "helium", "neon", "carbon")
        return [{"modelId": mid, "name": MODEL_DESCRIPTIONS[mid]} for mid in ids]
    choices = [m for m in catalog if not m.get("locked") or (include_quota and mode_quota_message(m))]
    if norm_mode == "task":
        task_ids = cached_task_mode_ids(account)
        if task_ids:
            by_id = {str(m["id"]): m for m in choices}
            ordered = [by_id[mid] for mid in task_ids if mid in by_id]
            choices = ordered or [m for m in choices if str(m["id"]) != "auto"]
        else:
            choices = [m for m in choices if str(m["id"]) != "auto"]
    if not choices:
        fallback = "helium" if norm_mode == "task" else "auto"
        return [{"modelId": fallback, "name": MODEL_DESCRIPTIONS[fallback]}]
    seen: set[str] = set()
    models: list[dict[str, str]] = []
    for m in choices:
        mid = str(m["id"])
        if mid not in seen:
            seen.add(mid)
            models.append({"modelId": mid, "name": str(m["display_name"])})
    return models


def split_mode_model_id(raw: str | None) -> tuple[str | None, str]:
    """Split a combined ``chat/<model>`` or ``task/<model>`` identifier into ``(mode, model_id)``."""
    text = str(raw or "").strip()
    if "/" in text:
        prefix, rest = text.split("/", 1)
        norm_prefix = prefix.strip().lower()
        if norm_prefix in VALID_MODES:
            return norm_prefix, rest.strip()
    return None, text


def format_mode_model_id(mode: str, model_id: str) -> str:
    """Format a mode and canonical model ID as ``chat/<model>`` or ``task/<model>``."""
    norm_mode = "task" if str(mode or "").strip().lower() == "task" else "chat"
    return f"{norm_mode}/{str(model_id or '').strip().lower()}"


def combined_models_for_account(account: str | None = None, *, include_quota: bool = True) -> list[dict[str, str]]:
    """Return distinct mode-qualified model choices (``chat/<id>`` and ``task/<id>``)."""
    out: list[dict[str, str]] = []
    for mode, label in (("chat", "Chat"), ("task", "Task")):
        if mode == "task" and not task_mode_enabled(account):
            continue
        for m in available_models_for_mode(mode, account, include_quota=include_quota):
            mid = str(m["modelId"])
            name = str(m["name"])
            out.append({
                "modelId": format_mode_model_id(mode, mid),
                "name": f"{name} ({label})",
            })
    return out


def available_models_for_account(account: str | None = None, *, include_quota: bool = True) -> list[dict[str, str]]:
    """Return available Chat-mode model choices, including plan-entitled models at their usage limit."""
    return available_models_for_mode("chat", account, include_quota=include_quota)


def model_supports_thought_level(mode: str, model_id: str, account: str | None = None) -> bool:
    """Gemini Web exposes Thinking level only in Chat mode for non-Auto models."""
    if str(mode or "").strip().lower() != "chat":
        return False
    return normalize_model_id(model_id, account) != "auto"


def valid_thought_level(raw: str | None, account: str | None = None) -> str:
    levels = cached_thinking_levels(account)
    allowed = {lvl["value"] for lvl in levels}
    value = re.sub(r"[^a-z0-9]+", "_", str(raw or "").strip().lower()).strip("_")
    if value in allowed:
        return value
    if DEFAULT_THOUGHT_LEVEL in allowed:
        return DEFAULT_THOUGHT_LEVEL
    return levels[0]["value"] if levels else DEFAULT_THOUGHT_LEVEL


def _valid_model(raw: str, *, mode: str = "chat", account: str | None = None) -> str:
    value = normalize_model_id(raw, account)
    mode_models = available_models_for_mode(mode, account, include_quota=True)
    mode_ids = {m["modelId"] for m in mode_models}
    if value:
        if value in mode_ids:
            return value
        if mode != "task" and (value in VALID_MODELS or cached_mode_entry(value, account)):
            return value
        if mode == "task" and value != "auto" and (value in VALID_MODELS or cached_mode_entry(value, account)):
            return value
    if mode != "task" and "auto" in mode_ids:
        return "auto"
    unlocked = available_models_for_mode(mode, account, include_quota=False)
    return unlocked[0]["modelId"] if unlocked else (mode_models[0]["modelId"] if mode_models else FALLBACK_MODEL)


# ---------------------------------------------------------------- typed settings
def _bool_setting(key: str, default: bool = True) -> bool:
    raw = (child_env().get(key) or ("1" if default else "0")).strip().lower()
    return raw not in ("0", "false", "no", "off")


def _int_setting(key: str, default: int, *, minimum: int = 0) -> int:
    try:
        return max(minimum, int((child_env().get(key) or str(default)).strip()))
    except ValueError:
        return default


def _float_setting(key: str, default: float, *, minimum: float = 0.0) -> float:
    try:
        val = float((child_env().get(key) or str(default)).strip())
    except ValueError:
        return default
    if not math.isfinite(val):
        return default
    return max(minimum, val)


def cdp_port() -> int:
    try:
        return int(os.environ.get("AGY_GEMINI_CDP_PORT") or DEFAULT_CDP_PORT)
    except ValueError:
        return DEFAULT_CDP_PORT


def history_chars() -> int:
    return _int_setting("AGY_GEMINI_HISTORY_CHARS", 6000)


def warm_tab_enabled() -> bool:
    return _bool_setting("AGY_GEMINI_WARM_TAB", True)


def headless_browser_enabled() -> bool:
    return _bool_setting("AGY_GEMINI_HEADLESS", False)


def auto_allow_all() -> bool:
    return _bool_setting("AGY_GEMINI_AUTO_ALLOW_ALL", True)


def max_turns_per_chat() -> int:
    return _int_setting("AGY_GEMINI_MAX_TURNS_PER_CHAT", 30)


def auto_compact_enabled() -> bool:
    return _bool_setting("AGY_GEMINI_AUTO_COMPACT", True)


def compact_mode() -> str:
    raw = (child_env().get("AGY_GEMINI_COMPACT_MODE") or "chat").strip().lower()
    return raw if raw in ("chat", "task") else "chat"


def compact_model() -> str:
    raw = (child_env().get("AGY_GEMINI_COMPACT_MODEL") or "auto").strip()
    return raw or "auto"


def compact_min_uncompacted_turns() -> int:
    return _int_setting("AGY_GEMINI_COMPACT_MIN_TURNS", 4, minimum=1)


def compact_max_tokens() -> int:
    return _int_setting("AGY_GEMINI_COMPACT_MAX_TOKENS", 600_000, minimum=0)


def compact_max_tool_calls() -> int:
    return _int_setting("AGY_GEMINI_COMPACT_MAX_TOOL_CALLS", 200, minimum=0)


def compact_max_dom_chars() -> int:
    return _int_setting("AGY_GEMINI_COMPACT_MAX_DOM_CHARS", 180_000, minimum=0)


def compact_soft_ratio() -> float:
    return min(1.0, _float_setting("AGY_GEMINI_COMPACT_SOFT_RATIO", 0.80, minimum=0.0))


def compact_idle_minutes() -> float:
    return _float_setting("AGY_GEMINI_COMPACT_IDLE_MINUTES", 15.0, minimum=0.0)


def keep_session_tab_enabled() -> bool:
    return _bool_setting("AGY_GEMINI_KEEP_SESSION_TAB", True)


def session_tab_ttl() -> int:
    return _int_setting("AGY_GEMINI_SESSION_TAB_TTL", 300, minimum=30)


def new_tab_cooldown() -> float:
    return _float_setting("AGY_GEMINI_NEW_TAB_COOLDOWN", 6.0)


def max_concurrent_turns() -> int:
    return _int_setting("AGY_GEMINI_MAX_CONCURRENT", 5, minimum=0)


def auto_open_verify_enabled() -> bool:
    return _bool_setting("AGY_GEMINI_AUTO_OPEN_VERIFY", True)


def verify_wait_seconds() -> int:
    return _int_setting("AGY_GEMINI_VERIFY_WAIT", 180, minimum=10)


def verify_visible_cooldown_seconds() -> int:
    return _int_setting("AGY_GEMINI_VERIFY_VISIBLE_COOLDOWN", 900, minimum=0)


def auto_delete_chats_enabled() -> bool:
    return _bool_setting("AGY_GEMINI_AUTO_DELETE_CHATS", True)


def chat_ttl_hours() -> float:
    return _float_setting("AGY_GEMINI_CHAT_TTL_HOURS", 24.0)


def auto_delete_max_tabs() -> int:
    return _int_setting("AGY_GEMINI_AUTO_DELETE_MAX_TABS", 2, minimum=0)


def auto_delete_max_items() -> int:
    return _int_setting("AGY_GEMINI_AUTO_DELETE_MAX_ITEMS", 5, minimum=1)


def auto_delete_delay() -> float:
    return _float_setting("AGY_GEMINI_AUTO_DELETE_DELAY", 10.0)


def require_permission_enabled() -> bool:
    raw = child_env().get("AGY_GEMINI_REQUIRE_PERMISSION")
    if raw is None or not raw.strip():
        raw = read_env_file(SERVER_ENV).get("AGY_GEMINI_REQUIRE_PERMISSION")
    if raw is None or not raw.strip():
        return False
    return raw.strip().lower() not in ("0", "false", "no", "off")


def effective_setting(key: str, default: str = "") -> tuple[str, str]:
    """Return (value, source) where source is 'env', 'config', or 'default'."""
    entries = read_env_file(CONFIG)
    if key in entries:
        if key in os.environ and os.environ[key] != entries[key]:
            return os.environ[key], "env"
        return entries[key], "config"
    if os.environ.get(key):
        return os.environ[key], "env"
    return default, "default"


# ---------------------------------------------------------------- I/O & HTTP helpers
def is_loopback_url(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def opener_for_url(url: str, *, bypass_proxy: bool | None = None) -> urllib.request.OpenerDirector:
    if bypass_proxy is None:
        bypass_proxy = is_loopback_url(url)
    return _NO_PROXY_OPENER if bypass_proxy else _DEFAULT_OPENER


def read_json(path: Path | str, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path | str, data, *, indent: int | None = None, fsync: bool = True) -> None:
    write_private(path, json.dumps(data, indent=indent), fsync=fsync)


def file_uri_to_path(uri: str) -> str:
    raw = urllib.parse.unquote(urllib.parse.urlsplit(uri).path or "")
    if re.match(r"^/[A-Za-z]:[\\/]", raw):
        raw = raw[1:]
    return os.path.normpath(raw) if raw else ""


def http_get(url: str, timeout: float = 3.0, *, bypass_proxy: bool = True) -> tuple[int, str]:
    """GET a URL; returns (status_code, body) or (0, error message)."""
    opener = opener_for_url(url, bypass_proxy=bypass_proxy)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "agy-gemini"})
        with opener.open(req, timeout=timeout) as r:
            return int(r.status), r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return int(e.code), body
    except (OSError, ValueError) as e:
        return 0, str(e)


def http_health_ok(url: str, timeout: float = 2.0, *, use_proxy: bool = False, expect_app: str | None = None) -> bool:
    code, body = http_get(url, timeout=timeout, bypass_proxy=not use_proxy)
    if not (200 <= code < 400):
        return False
    if expect_app:
        try:
            data = json.loads(body)
        except ValueError:
            return False
        return isinstance(data, dict) and data.get("ok") is True and data.get("app") == expect_app
    return True


def tail_lines(path: Path | str, n: int, max_bytes: int = 512 * 1024) -> list[str]:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - max_bytes))
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    lines = data.splitlines()
    return lines[-n:] if n > 0 else []


def rotate_log(path: Path | str, limit: int) -> None:
    p = Path(path)
    try:
        if p.exists() and p.stat().st_size > limit:
            bak = p.with_name(p.name + ".1")
            bak.unlink(missing_ok=True)
            os.replace(p, bak)
    except OSError:
        pass


def open_log_file(path: Path | str, limit: int) -> int:
    p = Path(path)
    private_dir(p.parent)
    rotate_log(p, limit)
    return os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)


def read_pid(path: Path | str) -> int:
    try:
        return int(Path(path).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def is_junction_or_symlink(path: Path | str) -> bool:
    p = Path(path)
    try:
        return p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction())
    except OSError:
        return False


def private_dir(path: Path | str) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    if is_junction_or_symlink(p) or not p.is_dir():
        raise OSError(f"{p} is not a plain folder")
    if os.name != "nt":
        try:
            if p.stat().st_mode & 0o077:
                os.chmod(p, 0o700)
        except OSError:
            pass
    return p


def _replace(src: Path, dst: Path) -> None:
    last: OSError | None = None
    for attempt in range(8):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last = exc
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            last = exc
        time.sleep(0.02 * (attempt + 1))
    if last is not None:
        raise last


def write_private(path: Path | str, text: str, *, fsync: bool = True) -> None:
    """Atomically replace a file (never follows symlinks)."""
    p = Path(path)
    private_dir(p.parent)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        if fsync:
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
    _replace(tmp, p)


def append_private(path: Path | str, text: str) -> None:
    p = Path(path)
    private_dir(p.parent)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


from agy_gemini.core.state import (  # noqa: E402,F401
    _safe_marker_name,
    active_session_ids,
    active_tab_for_run,
    active_tab_targets,
    cancel_marker_path,
    clear_session_cancelled,
    file_lock,
    is_session_cancelled,
    mark_session_cancelled,
    register_active_tab,
    unregister_active_tab,
)


# ---------------------------------------------------------------- config.env management
_CONFIG_KEY_RE = re.compile(r"AGY_GEMINI_[A-Z][A-Z0-9_]*")


def valid_config_key(key: str) -> bool:
    return bool(_CONFIG_KEY_RE.fullmatch(key or ""))


def update_env_file(path: Path | str, updates: dict[str, str | None]) -> Path:
    """Atomically set (str) or remove (None) KEY=VALUE entries in an env file."""
    target = Path(path).expanduser()
    try:
        existing = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        existing = ""
    pending = dict(updates)
    replaced: set[str] = set()
    new_lines: list[str] = []
    for line in existing.splitlines():
        matched = next((k for k in pending if re.match(rf"^\s*(?:export\s+)?{re.escape(k)}\s*=", line)), None)
        if matched is not None:
            if matched not in replaced and pending[matched] is not None:
                new_lines.append(f"{matched}={pending[matched]}")
            replaced.add(matched)
        else:
            new_lines.append(line)
    for k, v in pending.items():
        if k not in replaced and v is not None:
            new_lines.append(f"{k}={v}")
    write_private(target, ("\n".join(new_lines) + "\n") if new_lines else "")
    _ENV_FILE_CACHE.pop(str(target), None)
    return target


def set_config_value(key: str, value: str, path: Path | str | None = None, update_env: bool = True) -> Path:
    if not valid_config_key(key):
        raise ValueError(f"not an AGY_GEMINI_* setting: {key!r}")
    target = update_env_file(CONFIG if path is None else path, {key: value})
    if update_env:
        os.environ[key] = value
    return target


def unset_config_value(key: str, path: Path | str | None = None, update_env: bool = True) -> bool:
    target = Path(path).expanduser() if path is not None else CONFIG
    existed = key in read_env_file(target)
    if existed:
        update_env_file(target, {key: None})
    if update_env:
        os.environ.pop(key, None)
    return existed


def child_env() -> dict[str, str]:
    """Environment for a bridge run: os.environ with config.env refreshed."""
    env = dict(os.environ)
    for k, v in _FROM_FILE.items():
        if env.get(k) == v:
            env.pop(k, None)
    for k, v in read_env_file(CONFIG).items():
        env.setdefault(k, v)
    return env


def current_default_mode(account: str | None = None) -> str:
    return valid_mode(child_env().get("AGY_GEMINI_MODE", DEFAULT_MODE), account)


def current_default_model(*, mode: str | None = None, account: str | None = None) -> str:
    active_mode = valid_mode(mode, account) if mode is not None else current_default_mode(account)
    return _valid_model(child_env().get("AGY_GEMINI_MODEL", ""), mode=active_mode, account=account)


def current_default_thought_level(account: str | None = None) -> str:
    return valid_thought_level(child_env().get("AGY_GEMINI_THOUGHT_LEVEL", ""), account)


def documented_keys() -> tuple[tuple[str, str], ...]:
    return (
        ("AGY_GEMINI_PATH", ""),
        ("AGY_GEMINI_BRIDGE", " ".join(BRIDGE_CMD)),
        ("AGY_GEMINI_ACCOUNT", ""),
        ("AGY_GEMINI_CONNECTOR", DEFAULT_CONNECTOR),
        ("AGY_GEMINI_BROWSER", "(auto-detect Chrome/Edge/Brave/Vivaldi)"),
        ("AGY_GEMINI_BROWSER_PROFILE", str(BROWSER_PROFILE)),
        ("AGY_GEMINI_BROWSER_PROFILE_DIR", "Default"),
        ("AGY_GEMINI_UI_LANG", ""),
        ("AGY_GEMINI_CDP_PORT", str(DEFAULT_CDP_PORT)),
        ("AGY_GEMINI_BROWSER_ARGS", ""),
        ("AGY_GEMINI_HEADLESS", "0"),
        ("AGY_GEMINI_STRIP_PROXY", ""),
        ("AGY_GEMINI_SKIP_SERVER_CHECK", ""),
        ("AGY_GEMINI_MODE", current_default_mode()),
        ("AGY_GEMINI_MODEL", current_default_model()),
        ("AGY_GEMINI_THOUGHT_LEVEL", current_default_thought_level()),
        ("AGY_GEMINI_TIMEOUT", "3600"),
        ("AGY_GEMINI_WINDOW", "0"),
        ("AGY_GEMINI_PAGE_WAIT", "60"),
        ("AGY_GEMINI_TASK_WAIT", "30"),
        ("AGY_GEMINI_HISTORY_CHARS", "6000"),
        ("AGY_GEMINI_WARM_TAB", "1"),
        ("AGY_GEMINI_AUTO_ALLOW_ALL", "1"),
        ("AGY_GEMINI_MAX_TURNS_PER_CHAT", "30"),
        ("AGY_GEMINI_AUTO_COMPACT", "1"),
        ("AGY_GEMINI_COMPACT_MODE", "chat"),
        ("AGY_GEMINI_COMPACT_MODEL", "auto"),
        ("AGY_GEMINI_COMPACT_MIN_TURNS", "4"),
        ("AGY_GEMINI_COMPACT_MAX_TOKENS", "600000"),
        ("AGY_GEMINI_COMPACT_MAX_TOOL_CALLS", "200"),
        ("AGY_GEMINI_COMPACT_MAX_DOM_CHARS", "180000"),
        ("AGY_GEMINI_COMPACT_SOFT_RATIO", "0.80"),
        ("AGY_GEMINI_COMPACT_IDLE_MINUTES", "15"),
        ("AGY_GEMINI_KEEP_SESSION_TAB", "1"),
        ("AGY_GEMINI_SESSION_TAB_TTL", "300"),
        ("AGY_GEMINI_MAX_CONCURRENT", "5"),
        ("AGY_GEMINI_NEW_TAB_COOLDOWN", "6.0"),
        ("AGY_GEMINI_AUTO_OPEN_VERIFY", "1"),
        ("AGY_GEMINI_VERIFY_WAIT", "180"),
        ("AGY_GEMINI_AUTO_DELETE_CHATS", "1"),
        ("AGY_GEMINI_CHAT_TTL_HOURS", "24"),
        ("AGY_GEMINI_AUTO_DELETE_MAX_TABS", "2"),
        ("AGY_GEMINI_AUTO_DELETE_MAX_ITEMS", "5"),
        ("AGY_GEMINI_AUTO_DELETE_DELAY", "10.0"),
        ("AGY_GEMINI_CLIENT_FS", "0"),
        ("AGY_GEMINI_CLIENT_TERMINAL", "0"),
        ("AGY_GEMINI_REQUIRE_PERMISSION", "0"),
        ("AGY_GEMINI_USAGE_CACHE_TTL", "30"),
        ("AGY_GEMINI_USAGE_PROVIDER_ID", ""),
        ("AGY_GEMINI_CACHE", str(CACHE_DIR)),
    )


def debug(msg: str) -> None:
    try:
        rotate_log(AGENT_LOG, 2 * 1024 * 1024)
        append_private(AGENT_LOG, f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{os.getpid()}] {msg}\n")
    except OSError:
        pass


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
    raw = dict(read_env_file(SERVER_ENV) if env is None else env)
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
    raw = (os.environ.get("AGY_GEMINI_ACTIVITY") or "").strip()
    if raw:
        return Path(raw).expanduser()
    state = (read_env_file(SERVER_ENV).get("STATE_DIR") or "").strip()
    return (Path(state).expanduser() if state else STATE_DIR) / "activity.jsonl"


def activity_ts_dir() -> Path:
    return activity_path().parent / "activity-ts"


def activity_ts_path(sid: str, activity_file: Path | None = None) -> Path | None:
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", (sid or "").strip()).strip("._-")[:120]
    if not safe_name:
        return None
    base = activity_file.parent / "activity-ts" if activity_file is not None else activity_ts_dir()
    return base / f"{safe_name}.ts"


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
