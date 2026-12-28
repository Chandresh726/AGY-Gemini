"""ACP session configOptions building, mode/model/thinking syncing, and persistence."""

from __future__ import annotations

import json
import re

from agy_gemini.core import accounts, config
from agy_gemini.runtime.runner import Session


def _enabled_account_keys() -> list[str | None] | None:
    if not accounts.is_multi_account():
        return None
    enabled = accounts.enabled_accounts()
    if not enabled:
        return None
    return [ctx.email or None for ctx in enabled]


def available_modes() -> list[dict[str, str]]:
    keys = _enabled_account_keys()
    if keys is not None:
        return config.union_modes_for_accounts(keys)
    return config.available_modes_for_account()


def available_models(mode: str | None = None) -> list[dict[str, str]]:
    keys = _enabled_account_keys()
    if mode is None:
        return config.union_combined_models(keys) if keys is not None else config.combined_models_for_account()
    return config.union_models_for_mode(mode, keys) if keys is not None else config.available_models_for_mode(mode)


def available_thinking_levels() -> list[dict[str, str]]:
    keys = _enabled_account_keys()
    return config.union_thinking_levels(keys) if keys is not None else config.cached_thinking_levels()


def _build_config_options(s: Session) -> list[dict]:
    modes = available_modes()
    mode_ids = {m["value"] for m in modes}
    active_mode = s.mode if s.mode in mode_ids else "chat"
    if active_mode != s.mode:
        s.mode = active_mode
        s.task = active_mode == "task"

    mode_models = available_models(active_mode)
    model_ids = {m["modelId"] for m in mode_models}
    norm_model = config.normalize_model_id(s.model)
    if norm_model in model_ids:
        active_model = norm_model
    elif mode_models:
        active_model = mode_models[0]["modelId"]
    else:
        active_model = config.current_default_model(mode=active_mode)
    if active_model != s.model:
        s.model = active_model

    combined = available_models(None)
    active_qualified = config.format_mode_model_id(active_mode, active_model)
    opts: list[dict] = [
        {
            "id": "model",
            "name": "Model",
            "description": "Gemini model and mode (Chat or Task)",
            "category": "model",
            "type": "select",
            "currentValue": active_qualified,
            "options": [{"value": m["modelId"], "name": m["name"]} for m in combined],
        },
    ]
    if config.model_supports_thought_level(active_mode, active_model):
        levels = available_thinking_levels()
        level_ids = {lvl["value"] for lvl in levels}
        active_level = s.thought_level if s.thought_level in level_ids else config.valid_thought_level(None)
        if active_level not in level_ids and levels:
            active_level = levels[0]["value"]
        if active_level != s.thought_level:
            s.thought_level = active_level
        opts.append({
            "id": "thought_level",
            "name": "Thinking level",
            "description": "Reasoning depth for Chat mode",
            "category": "thought_level",
            "type": "select",
            "currentValue": active_level,
            "options": levels,
        })
    return opts


def _session_config_payload(s: Session) -> dict:
    config_options = _build_config_options(s)
    model_opt = config_options[0]
    levels = available_thinking_levels()
    effort_meta = [{"value": lvl["value"], "label": lvl["name"]} for lvl in levels]
    available_models_payload: list[dict[str, object]] = []
    for o in model_opt["options"]:
        m_mode, m_id = config.split_mode_model_id(o["value"])
        supports_effort = config.model_supports_thought_level(m_mode or s.mode, m_id)
        model_meta: dict[str, object] = (
            {"supportsReasoningEffort": True, "reasoningEfforts": effort_meta}
            if supports_effort
            else {"supportsReasoningEffort": False}
        )
        available_models_payload.append({
            "modelId": o["value"],
            "name": o["name"],
            "_meta": model_meta,
        })
    return {
        "configOptions": config_options,
        "models": {
            "currentModelId": model_opt["currentValue"],
            "availableModels": available_models_payload,
        },
    }


def _persist_session_config(s: Session) -> None:
    """Persist mode/model/thought_level on disk without replacing the live Session or clobbering saved cwd."""
    with config.file_lock(config.SESS_DIR / f"{s.id}.meta.lock", timeout=5):
        disk = config.read_json(config.SESS_DIR / f"{s.id}.json", None)
        if isinstance(disk, dict):
            disk["mode"] = s.mode
            disk["model"] = s.model
            disk["thought_level"] = s.thought_level
            if s.chat_mode:
                disk["chat_mode"] = s.chat_mode
            config.write_private(config.SESS_DIR / f"{s.id}.json", json.dumps(disk), fsync=False)
        else:
            s.save()


def _switch_mode_and_persist(s: Session, target_mode: str, target_model: str | None = None) -> list[dict]:
    """Update session mode under ``turn.lock``; defer chat rollover/compaction until the next turn."""
    if s.proc is not None:
        raise BlockingIOError("cannot change mode while a task is running in this session")
    with config.file_lock(config.SESS_DIR / f"{s.id}.turn.lock", blocking=False):
        old_mode = s.mode
        if s.chat and not s.chat_mode:
            s.chat_mode = old_mode
        s.mode = target_mode
        s.task = target_mode == "task"
        if target_model is not None:
            s.model = target_model
        else:
            mode_models = available_models(s.mode)
            model_ids = {m["modelId"] for m in mode_models}
            if s.model not in model_ids and mode_models:
                s.model = mode_models[0]["modelId"]
        opts = _build_config_options(s)
        _persist_session_config(s)
        return opts


def _apply_config_option(s: Session, config_id: str, raw_value: object) -> list[dict]:
    cid = str(config_id or "").strip()
    val = str(raw_value or "").strip()
    if cid == "mode":
        allowed_modes = {m["value"] for m in available_modes()}
        norm = val.lower()
        if norm not in allowed_modes:
            raise ValueError(f"unknown mode {raw_value!r}")
        if norm != s.mode:
            return _switch_mode_and_persist(s, norm)
    elif cid == "model":
        parsed_mode, parsed_model = config.split_mode_model_id(val)
        if parsed_mode is not None:
            allowed_modes = {m["value"] for m in available_modes()}
            if parsed_mode not in allowed_modes:
                raise ValueError(f"unknown model {raw_value!r}")
            target_mode = parsed_mode
        else:
            target_mode = s.mode
        norm = config.normalize_model_id(parsed_model, mode=target_mode)
        mode_models = available_models(target_mode)
        allowed_models = {m["modelId"] for m in mode_models}
        if (not norm or norm not in allowed_models) and parsed_mode is None:
            for alt_mode in (m["value"] for m in available_modes() if m["value"] != target_mode):
                alt_norm = config.normalize_model_id(parsed_model, mode=alt_mode)
                if alt_norm and alt_norm in {m["modelId"] for m in available_models(alt_mode)}:
                    target_mode, norm, allowed_models = alt_mode, alt_norm, {alt_norm}
                    break
        if not norm or norm not in allowed_models:
            raise ValueError(f"unknown model {raw_value!r}")
        if target_mode != s.mode:
            return _switch_mode_and_persist(s, target_mode, norm)
        s.model = norm
    elif cid == "thought_level":
        if not config.model_supports_thought_level(s.mode, s.model):
            raise ValueError("thought_level is not available for the current mode/model")
        levels = available_thinking_levels()
        allowed_levels = {lvl["value"] for lvl in levels}
        norm = re.sub(r"[^a-z0-9]+", "_", val.lower()).strip("_")
        if norm not in allowed_levels:
            raise ValueError(f"unknown thought_level {raw_value!r}")
        s.thought_level = norm
    else:
        raise ValueError(f"unknown configId {config_id!r}")
    opts = _build_config_options(s)
    _persist_session_config(s)
    return opts
