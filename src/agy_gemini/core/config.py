"""Backwards-compatible re-export facade for AGY-Gemini core I/O, paths, models, settings, and state."""

from __future__ import annotations

import sys
import types

from agy_gemini.core import io as _io
from agy_gemini.core import models as _models
from agy_gemini.core import paths as _paths
from agy_gemini.core import settings as _settings
from agy_gemini.core import state as _state
from agy_gemini.core.io import (  # noqa: F401
    _CONFIG_KEY_RE,
    _DEFAULT_OPENER,
    _ENV_FILE_CACHE,
    _NO_PROXY_OPENER,
    _replace,
    append_private,
    file_uri_to_path,
    http_get,
    http_health_ok,
    http_health_payload,
    is_junction_or_symlink,
    is_loopback_url,
    open_log_file,
    opener_for_url,
    private_dir,
    read_env_file,
    read_json,
    read_pid,
    rotate_log,
    tail_lines,
    update_env_file,
    valid_config_key,
    write_json,
    write_private,
)
from agy_gemini.core.models import (  # noqa: F401
    _MODE_PLAN_LOCK,
    _MODE_QUOTA_SOFT,
    _MODE_QUOTA_STRONG,
    DEFAULT_MODE,
    DEFAULT_THINKING_LEVELS,
    DEFAULT_THOUGHT_LEVEL,
    FALLBACK_MODEL,
    LEGACY_MODEL_ALIASES,
    MODEL_DESCRIPTIONS,
    MODEL_PICKER_LABELS,
    VALID_MODELS,
    VALID_MODES,
    _norm_mode_key,
    _normalize_catalog_entry,
    _pick_account_entry,
    _slug_model_id,
    _valid_model,
    account_cache_data,
    account_supports_mode_model,
    available_models_for_account,
    available_models_for_mode,
    available_modes_for_account,
    cached_mode_entry,
    cached_modes_catalog,
    cached_task_mode_ids,
    cached_task_modes_catalog,
    cached_thinking_levels,
    combined_models_for_account,
    current_default_mode,
    current_default_model,
    current_default_thought_level,
    format_mode_model_id,
    mode_is_plan_locked,
    mode_quota_message,
    model_supports_thought_level,
    normalize_model_id,
    split_mode_model_id,
    task_mode_enabled,
    union_combined_models,
    union_models_for_mode,
    union_modes_for_accounts,
    union_thinking_levels,
    valid_mode,
    valid_thought_level,
)
from agy_gemini.core.paths import (  # noqa: F401
    ACCOUNT_CACHE,
    ACCOUNTS_REGISTRY,
    ACTIVE_DIR,
    ACTIVE_TABS_DIR,
    AGENT_LOG,
    APP_NAME,
    BRIDGE_CMD,
    BROWSER_LOG,
    BROWSER_PID,
    BROWSER_PROFILE,
    CACHE_DIR,
    CANCEL_DIR,
    CLI_LAST_DIR,
    CONFIG,
    DEFAULT_CDP_PORT,
    DEFAULT_CONNECTOR,
    DEFAULT_PORT,
    DELETE_FAILED_FILE,
    DELETE_QUEUE_FILE,
    EXT_FOR_MIME,
    HOME,
    HOUSEKEEPING_LOG,
    LOGS_DIR,
    MEDIA_EXTS,
    SANDBOX_PATH,
    SERVER_ENV,
    SERVER_LOG,
    SERVER_PID,
    SESS_DIR,
    SESSION_TABS_FILE,
    STATE_DIR,
    STATE_FOLDER,
    TIMEOUT,
    TMP_DIR,
    USAGE_CACHE,
    WARM_TAB_FILE,
    WINDOW,
    _norm,
    _parse_extra_roots,
    _path_from_env,
    activity_path,
    activity_ts_dir,
    activity_ts_path,
    default_home,
    default_workspace,
    is_under,
    sandbox_root,
    sandbox_roots,
    server_settings,
    to_host_path,
    to_model_path,
)
from agy_gemini.core.settings import (  # noqa: F401
    _FROM_FILE,
    _SETTINGS_SPEC,
    _bool_setting,
    _float_setting,
    _int_setting,
    _setting_str,
    auto_allow_all,
    auto_compact_enabled,
    auto_delete_chats_enabled,
    auto_delete_delay,
    auto_delete_max_items,
    auto_delete_max_tabs,
    auto_open_verify_enabled,
    cdp_port,
    chat_ttl_hours,
    child_env,
    compact_idle_minutes,
    compact_max_dom_chars,
    compact_max_tokens,
    compact_max_tool_calls,
    compact_min_uncompacted_turns,
    compact_mode,
    compact_model,
    compact_soft_ratio,
    debug,
    documented_keys,
    effective_setting,
    headless_browser_enabled,
    history_chars,
    idle_browser_ttl,
    keep_session_tab_enabled,
    lb_strategy,
    max_concurrent_turns,
    new_tab_cooldown,
    require_permission_enabled,
    session_tab_ttl,
    set_config_value,
    setting,
    unset_config_value,
    verify_visible_cooldown_seconds,
    verify_wait_seconds,
    warm_tab_enabled,
)
from agy_gemini.core.state import (  # noqa: F401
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

_SUBMODULES: tuple[types.ModuleType, ...] = (_io, _paths, _settings, _models, _state)
_ATTR_OWNER: dict[str, types.ModuleType] = {}
for _mod in _SUBMODULES:
    for _name in dir(_mod):
        if (
            _name in globals()
            and not (_name.startswith("__") and _name.endswith("__"))
            and not isinstance(getattr(_mod, _name, None), types.ModuleType)
        ):
            _ATTR_OWNER[_name] = _mod


class _ConfigFacade(types.ModuleType):
    """Propagate monkeypatches on ``agy_gemini.core.config`` to the owning submodule."""

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        target = _ATTR_OWNER.get(name)
        if target is not None:
            setattr(target, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        target = _ATTR_OWNER.get(name)
        if target is not None and hasattr(target, name):
            delattr(target, name)


sys.modules[__name__].__class__ = _ConfigFacade
