"""ACP (Agent Client Protocol) package facade preserving module-level compatibility."""

from __future__ import annotations

import sys
import types

from agy_gemini.browser import chrome
from agy_gemini.runtime import inbox
from agy_gemini.runtime.acp import config_sync as _config_sync
from agy_gemini.runtime.acp import history as _history
from agy_gemini.runtime.acp import server as _server
from agy_gemini.runtime.acp import sink as _sink
from agy_gemini.runtime.acp.config_sync import (
    _apply_config_option as _apply_config_option,
)
from agy_gemini.runtime.acp.config_sync import (
    _build_config_options as _build_config_options,
)
from agy_gemini.runtime.acp.config_sync import (
    _persist_session_config as _persist_session_config,
)
from agy_gemini.runtime.acp.config_sync import (
    _session_config_payload as _session_config_payload,
)
from agy_gemini.runtime.acp.config_sync import (
    _switch_mode_and_persist as _switch_mode_and_persist,
)
from agy_gemini.runtime.acp.config_sync import available_models
from agy_gemini.runtime.acp.history import (
    _SESSION_LIST_PAGE_SIZE as _SESSION_LIST_PAGE_SIZE,
)
from agy_gemini.runtime.acp.history import _decode_list_cursor as _decode_list_cursor
from agy_gemini.runtime.acp.history import _encode_list_cursor as _encode_list_cursor
from agy_gemini.runtime.acp.history import (
    _replay_session_history as _replay_session_history,
)
from agy_gemini.runtime.acp.history import _utc_iso as _utc_iso
from agy_gemini.runtime.acp.history import list_sessions
from agy_gemini.runtime.acp.server import _ACP_IMAGE_EXTS as _ACP_IMAGE_EXTS
from agy_gemini.runtime.acp.server import _CTRL_CHARS_RE as _CTRL_CHARS_RE
from agy_gemini.runtime.acp.server import (
    _SUPPORTED_PROTOCOL_VERSIONS as _SUPPORTED_PROTOCOL_VERSIONS,
)
from agy_gemini.runtime.acp.server import (
    AGENT_INFO,
    ACPServer,
    _default_server,
    prompt_text,
)
from agy_gemini.runtime.acp.server import _close_session_tabs as _close_session_tabs
from agy_gemini.runtime.acp.server import (
    _ensure_server_running as _ensure_server_running,
)
from agy_gemini.runtime.acp.server import (
    _image_marker_from_uri as _image_marker_from_uri,
)
from agy_gemini.runtime.acp.server import _is_abs_path as _is_abs_path
from agy_gemini.runtime.acp.server import (
    _parse_system_prompt_param as _parse_system_prompt_param,
)
from agy_gemini.runtime.acp.server import (
    _persist_session_title as _persist_session_title,
)
from agy_gemini.runtime.acp.server import (
    _persist_system_prompt as _persist_system_prompt,
)
from agy_gemini.runtime.acp.server import _save_media_blob as _save_media_blob
from agy_gemini.runtime.acp.server import _session_not_found as _session_not_found
from agy_gemini.runtime.acp.sink import _BRIDGE_LOG_RE as _BRIDGE_LOG_RE
from agy_gemini.runtime.acp.sink import _BRIDGE_NOTICE_RE as _BRIDGE_NOTICE_RE
from agy_gemini.runtime.acp.sink import _ISO_OFFSET_RE as _ISO_OFFSET_RE
from agy_gemini.runtime.acp.sink import (
    ACP_AUTH_REQUIRED,
    ACP_INTERNAL_ERROR,
    ACP_INVALID_PARAMS,
    ACP_INVALID_REQUEST,
    ACP_QUOTA_EXCEEDED,
    ACP_RESOURCE_NOT_FOUND,
    ACP_SESSION_BUSY,
    KIND,
    ACPSink,
    tool_content,
    tool_title,
)
from agy_gemini.runtime.acp.sink import _future_iso_utc as _future_iso_utc
from agy_gemini.runtime.acp.sink import (
    _parse_quota_reset_from_message as _parse_quota_reset_from_message,
)
from agy_gemini.runtime.acp.sink import (
    _resolve_quota_reset_at as _resolve_quota_reset_at,
)
from agy_gemini.runtime.acp.sink import _unwrap_tool as _unwrap_tool

__all__ = [
    "ACPServer",
    "ACPSink",
    "AGENT_INFO",
    "ACP_AUTH_REQUIRED",
    "ACP_INTERNAL_ERROR",
    "ACP_INVALID_PARAMS",
    "ACP_INVALID_REQUEST",
    "ACP_QUOTA_EXCEEDED",
    "ACP_RESOURCE_NOT_FOUND",
    "ACP_SESSION_BUSY",
    "KIND",
    "available_models",
    "call_client",
    "chrome",
    "emit_notice",
    "handle",
    "inbox",
    "list_sessions",
    "main",
    "notify",
    "out_lock",
    "prompt_text",
    "send",
    "serve",
    "sessions",
    "text_update",
    "tool_content",
    "tool_title",
]

_SERVER_ATTRS: frozenset[str] = frozenset({
    "out_lock",
    "sessions",
    "_client_info",
    "_client_capabilities",
    "_initialized",
    "_pending_client_calls",
    "_pending_client_sids",
    "_next_client_id",
    "_rpc_url",
    "_rpc_token",
    "send",
    "notify",
    "text_update",
    "emit_notice",
    "_emit_available_commands",
    "_emit_usage_update",
    "_client_supports_skills",
    "_client_supports_compaction",
    "_client_supports_notices",
    "_detect_client_kind",
    "_sync_bridge",
    "call_client",
    "_cancel_pending_client_calls",
    "_resolve_client_response",
    "_handle_rpc_conn",
    "_start_rpc_server",
    "handle",
    "_serve",
    "serve",
})

_SUBMODULES: tuple[types.ModuleType, ...] = (_sink, _config_sync, _history, _server)
_ATTR_OWNER: dict[str, types.ModuleType] = {}
for _mod in _SUBMODULES:
    for _name in dir(_mod):
        if (
            _name in globals()
            and not (_name.startswith("__") and _name.endswith("__"))
            and not isinstance(getattr(_mod, _name, None), types.ModuleType)
        ):
            _ATTR_OWNER[_name] = _mod


class _ACPFacade(types.ModuleType):
    """Delegate default-server attributes to ``_default_server`` and propagate monkeypatches to submodules."""

    def __getattr__(self, name: str) -> object:
        if name == "main":
            return _default_server.serve
        if name in _SERVER_ATTRS:
            return getattr(_default_server, name)
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __setattr__(self, name: str, value: object) -> None:
        if name in _SERVER_ATTRS:
            setattr(_default_server, name, value)
            return
        super().__setattr__(name, value)
        target = _ATTR_OWNER.get(name)
        if target is not None:
            setattr(target, name, value)

    def __delattr__(self, name: str) -> None:
        if name in _SERVER_ATTRS:
            delattr(_default_server, name)
            return
        super().__delattr__(name)
        target = _ATTR_OWNER.get(name)
        if target is not None and hasattr(target, name):
            delattr(target, name)

    def __dir__(self) -> list[str]:
        return sorted(set(super().__dir__()) | _SERVER_ATTRS | {"main"})


sys.modules[__name__].__class__ = _ACPFacade
