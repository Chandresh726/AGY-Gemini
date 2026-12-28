"""Declarative settings specification, typed getters, config.env management, and child_env."""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agy_gemini.core import io as _io
from agy_gemini.core import paths as _paths

_FROM_FILE: dict[str, str] = {}


@dataclass(frozen=True)
class _SettingSpec:
    key: str
    kind: str = "str"  # "bool", "int", "float", "str", "choice"
    default: Any = ""
    doc_default: str | Callable[[], str] | None = None
    minimum: int | float | None = None
    maximum: int | float | None = None
    choices: tuple[str, ...] = ()


def _default_mode_doc() -> str:
    from agy_gemini.core import models as _models

    return _models.current_default_mode()


def _default_model_doc() -> str:
    from agy_gemini.core import models as _models

    return _models.current_default_model()


def _default_thought_doc() -> str:
    from agy_gemini.core import models as _models

    return _models.current_default_thought_level()


_SETTINGS_SPEC: tuple[_SettingSpec, ...] = (
    _SettingSpec("AGY_GEMINI_PATH", "str", ""),
    _SettingSpec("AGY_GEMINI_BRIDGE", "str", "", doc_default=lambda: " ".join(_paths.BRIDGE_CMD)),
    _SettingSpec("AGY_GEMINI_ACCOUNT", "str", ""),
    _SettingSpec("AGY_GEMINI_CONNECTOR", "str", _paths.DEFAULT_CONNECTOR),
    _SettingSpec("AGY_GEMINI_BROWSER", "str", "", doc_default="(auto-detect Chrome/Edge/Brave/Vivaldi)"),
    _SettingSpec("AGY_GEMINI_BROWSER_PROFILE", "str", "", doc_default=lambda: str(_paths.BROWSER_PROFILE)),
    _SettingSpec("AGY_GEMINI_BROWSER_PROFILE_DIR", "str", "Default"),
    _SettingSpec("AGY_GEMINI_BROWSER_DIRECT", "bool", False, doc_default="0"),
    _SettingSpec("AGY_GEMINI_UI_LANG", "str", ""),
    _SettingSpec("AGY_GEMINI_CDP_PORT", "int", _paths.DEFAULT_CDP_PORT, doc_default=lambda: str(_paths.DEFAULT_CDP_PORT)),
    _SettingSpec("AGY_GEMINI_BROWSER_ARGS", "str", ""),
    _SettingSpec("AGY_GEMINI_HEADLESS", "bool", False, doc_default="0"),
    _SettingSpec("AGY_GEMINI_STRIP_PROXY", "str", ""),
    _SettingSpec("AGY_GEMINI_SKIP_SERVER_CHECK", "str", ""),
    _SettingSpec("AGY_GEMINI_SKIP_LOCAL_HEALTH", "str", ""),
    _SettingSpec("AGY_GEMINI_MODE", "str", "chat", doc_default=_default_mode_doc),
    _SettingSpec("AGY_GEMINI_MODEL", "str", "auto", doc_default=_default_model_doc),
    _SettingSpec("AGY_GEMINI_THOUGHT_LEVEL", "str", "medium", doc_default=_default_thought_doc),
    _SettingSpec("AGY_GEMINI_TIMEOUT", "str", "3600"),
    _SettingSpec("AGY_GEMINI_WINDOW", "str", "0"),
    _SettingSpec("AGY_GEMINI_PAGE_WAIT", "int", 60, doc_default="60", minimum=1),
    _SettingSpec("AGY_GEMINI_TASK_WAIT", "int", 30, doc_default="30", minimum=1),
    _SettingSpec("AGY_GEMINI_LOST_TAB_GRACE", "int", 300, doc_default="300", minimum=0),
    _SettingSpec("AGY_GEMINI_HISTORY_CHARS", "int", 6000, doc_default="6000", minimum=0),
    _SettingSpec("AGY_GEMINI_WARM_TAB", "bool", True, doc_default="1"),
    _SettingSpec("AGY_GEMINI_AUTO_ALLOW_ALL", "bool", True, doc_default="1"),
    _SettingSpec("AGY_GEMINI_AUTO_COMPACT", "bool", True, doc_default="1"),
    _SettingSpec("AGY_GEMINI_COMPACT_MODE", "choice", "chat", doc_default="chat", choices=("chat", "task")),
    _SettingSpec("AGY_GEMINI_COMPACT_MODEL", "str", "auto", doc_default="auto"),
    _SettingSpec("AGY_GEMINI_COMPACT_MIN_TURNS", "int", 4, doc_default="4", minimum=1),
    _SettingSpec("AGY_GEMINI_COMPACT_MAX_TOKENS", "int", 600_000, doc_default="600000", minimum=0),
    _SettingSpec("AGY_GEMINI_COMPACT_MAX_TOOL_CALLS", "int", 200, doc_default="200", minimum=0),
    _SettingSpec("AGY_GEMINI_COMPACT_MAX_DOM_CHARS", "int", 180_000, doc_default="180000", minimum=0),
    _SettingSpec("AGY_GEMINI_COMPACT_SOFT_RATIO", "float", 0.80, doc_default="0.80", minimum=0.0, maximum=1.0),
    _SettingSpec("AGY_GEMINI_COMPACT_IDLE_MINUTES", "float", 15.0, doc_default="15", minimum=0.0),
    _SettingSpec("AGY_GEMINI_KEEP_SESSION_TAB", "bool", True, doc_default="1"),
    _SettingSpec("AGY_GEMINI_SESSION_TAB_TTL", "int", 300, doc_default="300", minimum=30),
    _SettingSpec("AGY_GEMINI_MAX_CONCURRENT", "int", 5, doc_default="5", minimum=0),
    _SettingSpec("AGY_GEMINI_NEW_TAB_COOLDOWN", "float", 6.0, doc_default="6.0", minimum=0.0),
    _SettingSpec("AGY_GEMINI_AUTO_OPEN_VERIFY", "bool", True, doc_default="1"),
    _SettingSpec("AGY_GEMINI_VERIFY_WAIT", "int", 180, doc_default="180", minimum=10),
    _SettingSpec("AGY_GEMINI_VERIFY_VISIBLE_COOLDOWN", "int", 900, doc_default="900", minimum=0),
    _SettingSpec("AGY_GEMINI_AUTO_DELETE_CHATS", "bool", True, doc_default="1"),
    _SettingSpec("AGY_GEMINI_CHAT_TTL_HOURS", "float", 24.0, doc_default="24", minimum=0.0),
    _SettingSpec("AGY_GEMINI_AUTO_DELETE_MAX_TABS", "int", 2, doc_default="2", minimum=0),
    _SettingSpec("AGY_GEMINI_AUTO_DELETE_MAX_ITEMS", "int", 5, doc_default="5", minimum=1),
    _SettingSpec("AGY_GEMINI_AUTO_DELETE_DELAY", "float", 10.0, doc_default="10.0", minimum=0.0),
    _SettingSpec("AGY_GEMINI_CLIENT_FS", "bool", False, doc_default="0"),
    _SettingSpec("AGY_GEMINI_CLIENT_TERMINAL", "bool", False, doc_default="0"),
    _SettingSpec("AGY_GEMINI_REQUIRE_PERMISSION", "bool", False, doc_default="0"),
    _SettingSpec("AGY_GEMINI_SKILLS_DIRS", "str", ""),
    _SettingSpec("AGY_GEMINI_USAGE_CACHE_TTL", "int", 30, doc_default="30", minimum=0),
    _SettingSpec("AGY_GEMINI_USAGE_PROVIDER_ID", "str", ""),
    _SettingSpec(
        "AGY_GEMINI_LB_STRATEGY",
        "choice",
        "least_used",
        doc_default="least_used",
        choices=("least_used", "priority", "round_robin", "least_busy"),
    ),
    _SettingSpec("AGY_GEMINI_IDLE_BROWSER_TTL", "int", 1800, doc_default="1800", minimum=0),
    _SettingSpec("AGY_GEMINI_CACHE", "str", "", doc_default=lambda: str(_paths.CACHE_DIR)),
    _SettingSpec("AGY_GEMINI_STATE", "str", "", doc_default=lambda: str(_paths.STATE_DIR)),
    _SettingSpec("AGY_GEMINI_ACTIVITY", "str", ""),
    _SettingSpec("AGY_GEMINI_CLIENT_PROFILE", "str", ""),
    _SettingSpec("AGY_GEMINI_ALLOW_SELF_EDIT", "bool", False, doc_default="0"),
    _SettingSpec("AGY_GEMINI_HIDDEN", "str", ""),
    _SettingSpec("AGY_GEMINI_ALLOW", "str", ""),
    _SettingSpec("AGY_GEMINI_READONLY", "str", ""),
    _SettingSpec("AGY_GEMINI_WRITABLE", "str", ""),
    _SettingSpec("AGY_GEMINI_ALLOWED_HOSTS", "str", ""),
    _SettingSpec("AGY_GEMINI_ALLOWED_ORIGINS", "str", ""),
)

_SETTINGS_BY_KEY: dict[str, _SettingSpec] = {spec.key: spec for spec in _SETTINGS_SPEC}


# ---------------------------------------------------------------- env & single-key lookup
def _default_child_env() -> dict[str, str]:
    """Environment for a bridge run: os.environ with config.env refreshed."""
    env = dict(os.environ)
    for k, v in _FROM_FILE.items():
        if env.get(k) == v:
            env.pop(k, None)
    for k, v in _io.read_env_file(_paths.CONFIG).items():
        env.setdefault(k, v)
    extra_path = (env.get("AGY_GEMINI_PATH") or "").strip()
    if extra_path:
        cur_path = env.get("PATH", "")
        if not cur_path.startswith(extra_path + os.pathsep) and cur_path != extra_path:
            env["PATH"] = extra_path + os.pathsep + cur_path if cur_path else extra_path
    return env


child_env = _default_child_env


def _setting_str(key: str) -> str | None:
    """Fast single-key lookup without cloning os.environ (still honors mocked child_env)."""
    if child_env is not _default_child_env:
        return child_env().get(key)
    val = os.environ.get(key)
    if val is not None:
        if _FROM_FILE.get(key) == val:
            return _io.read_env_file(_paths.CONFIG).get(key)
        return val
    return _io.read_env_file(_paths.CONFIG).get(key)


def setting(key: str, default: str = "") -> str:
    """Return a runtime setting from os.environ or config.env, falling back to default when unset."""
    val = _setting_str(key)
    return default if val is None else val


def _bool_setting(key: str, default: bool = True) -> bool:
    raw = (_setting_str(key) or ("1" if default else "0")).strip().lower()
    return raw not in ("0", "false", "no", "off")


def _int_setting(key: str, default: int, *, minimum: int = 0) -> int:
    try:
        return max(minimum, int((_setting_str(key) or str(default)).strip()))
    except ValueError:
        return default


def _float_setting(key: str, default: float, *, minimum: float = 0.0) -> float:
    try:
        val = float((_setting_str(key) or str(default)).strip())
    except ValueError:
        return default
    if not math.isfinite(val):
        return default
    return max(minimum, val)


def _get_spec_value(key: str) -> Any:
    spec = _SETTINGS_BY_KEY[key]
    if spec.kind == "bool":
        return _bool_setting(spec.key, bool(spec.default))
    if spec.kind == "int":
        val = _int_setting(spec.key, int(spec.default), minimum=int(spec.minimum or 0))
        return min(int(spec.maximum), val) if spec.maximum is not None else val
    if spec.kind == "float":
        val = _float_setting(spec.key, float(spec.default), minimum=float(spec.minimum or 0.0))
        return min(float(spec.maximum), val) if spec.maximum is not None else val
    if spec.kind == "choice":
        raw = (_setting_str(spec.key) or str(spec.default)).strip().lower()
        return raw if raw in spec.choices else str(spec.default)
    raw = (_setting_str(spec.key) or str(spec.default)).strip()
    return raw or str(spec.default)


# ---------------------------------------------------------------- typed getters
def cdp_port() -> int:
    try:
        return int((_setting_str("AGY_GEMINI_CDP_PORT") or "").strip() or _paths.DEFAULT_CDP_PORT)
    except ValueError:
        return _paths.DEFAULT_CDP_PORT


def history_chars() -> int:
    return int(_get_spec_value("AGY_GEMINI_HISTORY_CHARS"))


def warm_tab_enabled() -> bool:
    return bool(_get_spec_value("AGY_GEMINI_WARM_TAB"))


def headless_browser_enabled() -> bool:
    return bool(_get_spec_value("AGY_GEMINI_HEADLESS"))


def auto_allow_all() -> bool:
    return bool(_get_spec_value("AGY_GEMINI_AUTO_ALLOW_ALL"))


def auto_compact_enabled() -> bool:
    return bool(_get_spec_value("AGY_GEMINI_AUTO_COMPACT"))


def compact_mode() -> str:
    return str(_get_spec_value("AGY_GEMINI_COMPACT_MODE"))


def compact_model() -> str:
    return str(_get_spec_value("AGY_GEMINI_COMPACT_MODEL"))


def compact_min_uncompacted_turns() -> int:
    return int(_get_spec_value("AGY_GEMINI_COMPACT_MIN_TURNS"))


def compact_max_tokens() -> int:
    return int(_get_spec_value("AGY_GEMINI_COMPACT_MAX_TOKENS"))


def compact_max_tool_calls() -> int:
    return int(_get_spec_value("AGY_GEMINI_COMPACT_MAX_TOOL_CALLS"))


def compact_max_dom_chars() -> int:
    return int(_get_spec_value("AGY_GEMINI_COMPACT_MAX_DOM_CHARS"))


def compact_soft_ratio() -> float:
    return float(_get_spec_value("AGY_GEMINI_COMPACT_SOFT_RATIO"))


def compact_idle_minutes() -> float:
    return float(_get_spec_value("AGY_GEMINI_COMPACT_IDLE_MINUTES"))


def keep_session_tab_enabled() -> bool:
    return bool(_get_spec_value("AGY_GEMINI_KEEP_SESSION_TAB"))


def session_tab_ttl() -> int:
    return int(_get_spec_value("AGY_GEMINI_SESSION_TAB_TTL"))


def new_tab_cooldown() -> float:
    return float(_get_spec_value("AGY_GEMINI_NEW_TAB_COOLDOWN"))


def max_concurrent_turns() -> int:
    return int(_get_spec_value("AGY_GEMINI_MAX_CONCURRENT"))


def auto_open_verify_enabled() -> bool:
    return bool(_get_spec_value("AGY_GEMINI_AUTO_OPEN_VERIFY"))


def verify_wait_seconds() -> int:
    return int(_get_spec_value("AGY_GEMINI_VERIFY_WAIT"))


def verify_visible_cooldown_seconds() -> int:
    return int(_get_spec_value("AGY_GEMINI_VERIFY_VISIBLE_COOLDOWN"))


def lb_strategy() -> str:
    return str(_get_spec_value("AGY_GEMINI_LB_STRATEGY"))


def idle_browser_ttl() -> int:
    return int(_get_spec_value("AGY_GEMINI_IDLE_BROWSER_TTL"))


def auto_delete_chats_enabled() -> bool:
    return bool(_get_spec_value("AGY_GEMINI_AUTO_DELETE_CHATS"))


def chat_ttl_hours() -> float:
    return float(_get_spec_value("AGY_GEMINI_CHAT_TTL_HOURS"))


def auto_delete_max_tabs() -> int:
    return int(_get_spec_value("AGY_GEMINI_AUTO_DELETE_MAX_TABS"))


def auto_delete_max_items() -> int:
    return int(_get_spec_value("AGY_GEMINI_AUTO_DELETE_MAX_ITEMS"))


def auto_delete_delay() -> float:
    return float(_get_spec_value("AGY_GEMINI_AUTO_DELETE_DELAY"))


def require_permission_enabled() -> bool:
    raw = _setting_str("AGY_GEMINI_REQUIRE_PERMISSION")
    if raw is None or not raw.strip():
        raw = _io.read_env_file(_paths.SERVER_ENV).get("AGY_GEMINI_REQUIRE_PERMISSION")
    if raw is None or not raw.strip():
        return False
    return raw.strip().lower() not in ("0", "false", "no", "off")


# ---------------------------------------------------------------- config.env management
def effective_setting(key: str, default: str = "") -> tuple[str, str]:
    """Return (value, source) where source is 'env', 'config', or 'default'."""
    entries = _io.read_env_file(_paths.CONFIG)
    if key in entries:
        if key in os.environ and os.environ[key] != entries[key]:
            return os.environ[key], "env"
        return entries[key], "config"
    if os.environ.get(key):
        return os.environ[key], "env"
    return default, "default"


def set_config_value(key: str, value: str, path: Path | str | None = None, update_env: bool = True) -> Path:
    if not _io.valid_config_key(key):
        raise ValueError(f"not an AGY_GEMINI_* setting: {key!r}")
    target = _io.update_env_file(_paths.CONFIG if path is None else path, {key: value})
    if update_env:
        os.environ[key] = value
    return target


def unset_config_value(key: str, path: Path | str | None = None, update_env: bool = True) -> bool:
    target = Path(path).expanduser() if path is not None else _paths.CONFIG
    existed = key in _io.read_env_file(target)
    if existed:
        _io.update_env_file(target, {key: None})
    if update_env:
        os.environ.pop(key, None)
    return existed


def documented_keys() -> tuple[tuple[str, str], ...]:
    out: list[tuple[str, str]] = []
    for spec in _SETTINGS_SPEC:
        if callable(spec.doc_default):
            default_str = str(spec.doc_default())
        elif spec.doc_default is not None:
            default_str = spec.doc_default
        elif isinstance(spec.default, bool):
            default_str = "1" if spec.default else "0"
        else:
            default_str = str(spec.default)
        out.append((spec.key, default_str))
    return tuple(out)


def debug(msg: str) -> None:
    try:
        _io.rotate_log(_paths.AGENT_LOG, 2 * 1024 * 1024)
        _io.append_private(_paths.AGENT_LOG, f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{os.getpid()}] {msg}\n")
    except OSError:
        pass
