"""Activity JSONL logging, diff capture, ACP permission gating, and @safe decorator."""

from __future__ import annotations

import contextvars
import functools
import json
import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from agy_gemini.core import config
from agy_gemini.mcp import client_proxy, confinement

ACTIVITY_MAX = 5 * 1024 * 1024
MAX_OUTPUT = 30_000
_activity_lock = threading.Lock()
_activity_writes = 0
_SID_TOUCH_LAST: dict[str, float] = {}
_SID_TOUCH_DEBOUNCE_S = 5.0
_current_mcp_session: contextvars.ContextVar[str] = contextvars.ContextVar("agyg_mcp_session", default="")
_current_turn_sid: contextvars.ContextVar[str] = contextvars.ContextVar("agyg_turn_sid", default="")
_current_call_id: contextvars.ContextVar[str] = contextvars.ContextVar("agyg_call_id", default="")
_SESSION_ALLOW_ALWAYS: dict[str, set[str]] = {}
_PERM_LOCK = threading.Lock()
_MAX_DIFF_OLD_BYTES = 256 * 1024
_RUN_PROGRESS_INTERVAL_S = 1.0


def _srv():
    return sys.modules.get("agy_gemini.mcp.server")


def _cfg(name: str, default: Any = None) -> Any:
    srv = _srv()
    return getattr(srv, name, default) if srv is not None else default


def _activity_log() -> Path:
    val = _cfg("ACTIVITY_LOG", None)
    if val is not None:
        return Path(val)
    return config.STATE_DIR / "activity.jsonl"


def _emit_activity(**rec: Any) -> None:
    fn = _cfg("activity", activity)
    fn(**rec)


def _truncate(text: str) -> str:
    max_out = int(_cfg("MAX_OUTPUT", MAX_OUTPUT))
    if len(text) <= max_out:
        return text
    return (
        f"{text[:max_out // 2]}\n... ({len(text) - max_out} chars cut from {len(text)} chars / "
        f"{text.count(chr(10)) + 1} lines) ...\n{text[-max_out // 2:]}"
    )


def _touch_sid_activity(sid: str) -> None:
    if (marker := config.activity_ts_path(sid, _activity_log())) is None:
        return
    now = time.time()
    with _activity_lock:
        last = _SID_TOUCH_LAST.get(sid, 0.0)
        if now - last < _SID_TOUCH_DEBOUNCE_S and marker.exists():
            return
        if len(_SID_TOUCH_LAST) >= 256:
            for k in [k for k, ts in _SID_TOUCH_LAST.items() if now - ts >= _SID_TOUCH_DEBOUNCE_S]:
                _SID_TOUCH_LAST.pop(k, None)
            while len(_SID_TOUCH_LAST) >= 256:
                _SID_TOUCH_LAST.pop(next(iter(_SID_TOUCH_LAST)))
        _SID_TOUCH_LAST[sid] = now
    try:
        config.private_dir(marker.parent)
        os.utime(marker, (now, now)) if marker.exists() else marker.write_text(f"{now:.3f}\n", encoding="utf-8")
    except OSError:
        pass


def activity(**rec: Any) -> None:
    global _activity_writes
    rec["ts"] = time.time()
    if (mcp_sid := _current_mcp_session.get()):
        rec["mcp_session"] = mcp_sid
    if (turn_sid := str(rec.get("sid") or _current_turn_sid.get() or "").strip()):
        rec["sid"] = turn_sid
        _touch_sid_activity(turn_sid)
    log_path = _activity_log()
    try:
        with _activity_lock:
            _activity_writes += 1
            if _activity_writes % 100 == 1:
                config.rotate_log(log_path, ACTIVITY_MAX)
            config.append_private(log_path, json.dumps(rec, default=str) + "\n")
    except OSError:
        pass


def _mask_host_paths(msg: str) -> str:
    if not _cfg("FULL", False):
        all_roots = (*confinement._sandbox_roots(), *confinement._sandbox_skill_roots())
        for prefix, root in sorted(all_roots, key=lambda pair: len(pair[1]), reverse=True):
            msg = msg.replace(root, prefix).replace(root.replace("\\", "/"), prefix)
    return msg


def _result_ok(tool_name: str, result: object) -> bool:
    if tool_name != "run_command":
        return True
    text = str(result or "")
    return not (text.startswith("[killed ") or (text.startswith("[exit code ") and not text.startswith("[exit code 0]")))


def _capture_write_old_text(kwargs: dict) -> str | None:
    raw_path = kwargs.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    resolve_fn = _cfg("resolve", confinement.resolve)
    max_diff = int(_cfg("_MAX_DIFF_OLD_BYTES", _MAX_DIFF_OLD_BYTES))
    try:
        full = resolve_fn(raw_path, write=False, cwd=kwargs.get("cwd"))
        if config.is_junction_or_symlink(full) or not os.path.isfile(full):
            return None
        if os.path.getsize(full) > max_diff:
            return None
        with open(full, "r", encoding="utf-8", errors="strict", newline="") as f:
            return f.read()
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _capture_write_diff_extra(kwargs: dict) -> dict[str, object]:
    """Capture complete before/after text for write_file diffs, or mark omitted if too large."""
    content = kwargs.get("content")
    max_diff = int(_cfg("_MAX_DIFF_OLD_BYTES", _MAX_DIFF_OLD_BYTES))
    if not isinstance(content, str) or len(content.encode("utf-8", errors="ignore")) > max_diff:
        return {"diff_omitted": True}
    raw_path = kwargs.get("path")
    resolve_fn = _cfg("resolve", confinement.resolve)
    if isinstance(raw_path, str) and raw_path.strip():
        try:
            full = resolve_fn(raw_path, write=False, cwd=kwargs.get("cwd"))
            if not config.is_junction_or_symlink(full) and os.path.isfile(full):
                old_text = _capture_write_old_text(kwargs)
                if old_text is None:
                    return {"diff_omitted": True}
                return {"old_text": old_text, "new_text": content}
        except (OSError, ValueError):
            pass
    return {"new_text": content}


def _request_acp_permission(
    tool_name: str, summary: str, *, path: str | None = None, cwd: str | None = None,
) -> None:
    """Request interactive approval via ACP session/request_permission when enabled."""
    if not config.require_permission_enabled():
        return
    root = str(_cfg("ROOT", ""))
    br = client_proxy.resolve_bridge(cwd or root, sid=_current_turn_sid.get(), allow_ambiguous=False)
    if not br or not br.get("rpc_url"):
        raise PermissionError(
            f"Permission required for {tool_name}, but no connected ACP client bridge is available to approve it."
        )
    allow_always = _cfg("_SESSION_ALLOW_ALWAYS", _SESSION_ALLOW_ALWAYS)
    sid = str(br.get("sid") or "")
    if sid:
        with _PERM_LOCK:
            if tool_name in allow_always.get(sid, ()):
                return
    call_id = _current_call_id.get()
    perm_kind = "execute" if tool_name == "run_command" else ("delete" if tool_name == "delete_file" else "edit")
    tool_call: dict[str, object] = {
        "toolCallId": f"agyg-{call_id}" if call_id else f"agyg-perm-{secrets.token_hex(4)}",
        "title": summary[:200],
        "kind": perm_kind,
        "status": "pending",
    }
    if path:
        tool_call["locations"] = [{"path": path}]
    try:
        res = client_proxy.call_acp_client(
            br,
            "session/request_permission",
            {
                "sessionId": sid,
                "toolCall": tool_call,
                "options": [
                    {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "allow_always", "name": f"Always allow {tool_name} for session", "kind": "allow_always"},
                    {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
                ],
            },
            timeout=300.0,
        )
    except client_proxy.SessionCancelledError:
        raise
    except RuntimeError as exc:
        raise PermissionError(f"Permission check failed for {tool_name}: {exc}") from exc
    outcome = (res or {}).get("outcome") if isinstance(res, dict) else None
    if isinstance(outcome, dict) and outcome.get("outcome") == "selected":
        option_id = str(outcome.get("optionId") or "")
        if option_id == "allow_always":
            if sid:
                with _PERM_LOCK:
                    if sid not in allow_always and len(allow_always) >= 256:
                        allow_always.pop(next(iter(allow_always)))
                    allow_always.setdefault(sid, set()).add(tool_name)
            return
        if option_id == "allow_once":
            return
    raise PermissionError(f"Permission denied by user for {tool_name}: {summary[:120]}")


def _estimate_chars(obj: object, _depth: int = 0) -> int:
    if isinstance(obj, str):
        return len(obj)
    if _depth >= 8:
        return len(str(obj))
    if isinstance(obj, dict):
        return 2 + sum(_estimate_chars(k, _depth + 1) + _estimate_chars(v, _depth + 1) + 4 for k, v in obj.items())
    if isinstance(obj, (list, tuple, set)):
        return 2 + sum(_estimate_chars(v, _depth + 1) + 2 for v in obj)
    return len(str(obj))


def _tool_begin(name: str, kwargs: dict) -> str:
    try:
        print(f"[tool] {name} {str(kwargs)[:160]}", flush=True)
    except OSError:
        pass
    call_id = secrets.token_hex(6)
    extra: dict[str, object] = {}
    if name == "write_file":
        extra.update(_capture_write_diff_extra(kwargs))
    args_chars = _estimate_chars(kwargs)
    _emit_activity(
        id=call_id,
        tool=name,
        phase="start",
        args={k: (v[:4000] if isinstance(v, str) else v) for k, v in kwargs.items()},
        args_chars=args_chars,
        **extra,
    )
    return call_id


def _log_tool_fail(call_id: str, name: str, exc: BaseException) -> ToolError | None:
    """Log a tool failure to activity JSONL and return a ToolError if exc should be wrapped."""
    if isinstance(exc, (ValueError, OSError, re.error, RuntimeError)):
        msg = _mask_host_paths(f"{type(exc).__name__}: {exc}")
        _emit_activity(id=call_id, tool=name, phase="end", ok=False, preview=msg[:2000], result_chars=len(msg))
        return ToolError(msg)
    err_txt = repr(exc)
    _emit_activity(id=call_id, tool=name, phase="end", ok=False, preview=err_txt[:2000], result_chars=len(err_txt))
    return None


def _tool_fail(call_id: str, name: str, exc: BaseException) -> None:
    wrapped = _log_tool_fail(call_id, name, exc)
    if wrapped is not None:
        raise wrapped from exc
    raise exc


def safe(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        call_id = _tool_begin(fn.__name__, kwargs)
        tok = _current_call_id.set(call_id)
        try:
            result = fn(*args, **kwargs)
        except BaseException as exc:
            _tool_fail(call_id, fn.__name__, exc)
        finally:
            _current_call_id.reset(tok)
        res_str = str(result)
        _emit_activity(
            id=call_id,
            tool=fn.__name__,
            phase="end",
            ok=_result_ok(fn.__name__, result),
            preview=res_str[:2000],
            result_chars=len(res_str),
        )
        return result

    return wrapper
