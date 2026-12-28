"""Gemini model, mode, and thinking-level catalog plus quota/plan-lock heuristics."""

from __future__ import annotations

import re

from agy_gemini.core import io as _io
from agy_gemini.core import paths as _paths
from agy_gemini.core import settings as _settings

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


def account_cache_data() -> dict:
    data = _io.read_json(_paths.ACCOUNT_CACHE, {})
    return data if isinstance(data, dict) else {}


def _pick_account_entry(account: str | None = None, *, strict: bool = False) -> dict:
    data = account_cache_data()
    if strict:
        acct = (account or "").strip().lower()
        return data[acct] if acct and isinstance(data.get(acct), dict) else {}
    acct = (account if account is not None else (_settings.effective_setting("AGY_GEMINI_ACCOUNT", "")[0] or "")).strip().lower()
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


def _norm_mode_key(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").replace("&", " and ").strip()).lower()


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


def cached_modes_catalog(account: str | None = None, *, strict: bool = False) -> list[dict]:
    """Return cached live Gemini mode picker entries for ``account``."""
    raw = _pick_account_entry(account, strict=strict).get("modes_catalog")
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


def task_mode_enabled(account: str | None = None, *, strict: bool = False) -> bool:
    """Return True unless the cached account explicitly recorded ``task_mode: false``."""
    entry = _pick_account_entry(account, strict=strict)
    if isinstance(entry.get("task_mode"), bool):
        return entry["task_mode"]
    return True


def cached_task_modes_catalog(account: str | None = None, *, strict: bool = False) -> list[dict]:
    """Return cached live Gemini Task-mode picker entries for ``account``."""
    raw = _pick_account_entry(account, strict=strict).get("task_modes_catalog")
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


def cached_task_mode_ids(account: str | None = None, *, strict: bool = False) -> list[str]:
    """Return canonical model IDs available in Task mode (if probed), else empty list."""
    raw = _pick_account_entry(account, strict=strict).get("task_mode_ids")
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


def cached_thinking_levels(account: str | None = None, *, strict: bool = False) -> list[dict[str, str]]:
    """Return cached Thinking level choices for Chat mode, falling back to defaults."""
    raw = _pick_account_entry(account, strict=strict).get("thinking_levels")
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


def available_models_for_mode(
    mode: str,
    account: str | None = None,
    *,
    include_quota: bool = True,
    strict: bool = False,
) -> list[dict[str, str]]:
    """Return unlocked model choices for ``mode`` ('chat' or 'task') in Gemini Web order."""
    norm_mode = "task" if str(mode or "").strip().lower() == "task" else "chat"
    if norm_mode == "task":
        task_catalog = cached_task_modes_catalog(account, strict=strict)
        if task_catalog:
            choices = [
                m for m in task_catalog
                if str(m["id"]) != "auto" and (not m.get("locked") or (include_quota and mode_quota_message(m)))
            ]
            if not choices:
                return [{"modelId": "helium", "name": MODEL_DESCRIPTIONS["helium"]}]
            return [{"modelId": str(m["id"]), "name": str(m["display_name"])} for m in choices]
    catalog = cached_modes_catalog(account, strict=strict)
    if not catalog:
        ids = ("helium", "neon", "carbon") if norm_mode == "task" else ("auto", "helium", "neon", "carbon")
        return [{"modelId": mid, "name": MODEL_DESCRIPTIONS[mid]} for mid in ids]
    choices = [m for m in catalog if not m.get("locked") or (include_quota and mode_quota_message(m))]
    if norm_mode == "task":
        task_ids = cached_task_mode_ids(account, strict=strict)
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


def current_default_mode(account: str | None = None) -> str:
    return valid_mode(_settings._setting_str("AGY_GEMINI_MODE") or DEFAULT_MODE, account)


def current_default_model(*, mode: str | None = None, account: str | None = None) -> str:
    active_mode = valid_mode(mode, account) if mode is not None else current_default_mode(account)
    return _valid_model(_settings._setting_str("AGY_GEMINI_MODEL") or "", mode=active_mode, account=account)


def current_default_thought_level(account: str | None = None) -> str:
    return valid_thought_level(_settings._setting_str("AGY_GEMINI_THOUGHT_LEVEL") or "", account)


def account_supports_mode_model(
    account: str | None,
    mode: str,
    model_id: str,
    *,
    include_quota: bool = False,
    strict: bool = False,
) -> bool:
    """Return True when ``account`` can serve ``(mode, model_id)`` based on cached probe data.

    Unprobed accounts (no cached catalog yet) return True optimistically unless
    ``mode == 'task'`` is explicitly recorded as ``task_mode: false``.
    """
    norm_mode = "task" if str(mode or "").strip().lower() == "task" else "chat"
    if norm_mode == "task" and not task_mode_enabled(account, strict=strict):
        return False
    norm_model = normalize_model_id(model_id, account, mode=norm_mode)
    if not norm_model:
        return True
    if norm_mode == "task" and norm_model == "auto":
        return False
    if norm_mode == "task":
        catalog = cached_task_modes_catalog(account, strict=strict) or cached_modes_catalog(account, strict=strict)
    else:
        catalog = cached_modes_catalog(account, strict=strict)
    if not catalog:
        return True
    available = available_models_for_mode(norm_mode, account, include_quota=include_quota, strict=strict)
    return norm_model in {m["modelId"] for m in available}


def union_modes_for_accounts(account_keys: list[str | None]) -> list[dict[str, str]]:
    """Return union of ACP mode choices across ``account_keys``."""
    if not account_keys:
        return available_modes_for_account()
    modes = [{"value": "chat", "name": "Chat", "description": "Standard Gemini chat with optional thinking level"}]
    if any(task_mode_enabled(k, strict=True) for k in account_keys):
        modes.append({"value": "task", "name": "Task", "description": "Gemini Task mode for multi-step work"})
    return modes


def union_models_for_mode(
    mode: str,
    account_keys: list[str | None],
    *,
    include_quota: bool = True,
) -> list[dict[str, str]]:
    """Return deduplicated union of available models for ``mode`` across ``account_keys``."""
    if not account_keys:
        return available_models_for_mode(mode, include_quota=include_quota)
    norm_mode = "task" if str(mode or "").strip().lower() == "task" else "chat"
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for key in account_keys:
        if norm_mode == "task" and not task_mode_enabled(key, strict=True):
            continue
        for m in available_models_for_mode(norm_mode, key, include_quota=include_quota, strict=True):
            mid = str(m["modelId"])
            if mid not in seen:
                seen.add(mid)
                out.append(dict(m))
    if not out:
        return available_models_for_mode(norm_mode, include_quota=include_quota)
    return out


def union_thinking_levels(account_keys: list[str | None]) -> list[dict[str, str]]:
    """Return deduplicated union of cached thinking levels across ``account_keys``."""
    if not account_keys:
        return cached_thinking_levels()
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for key in account_keys:
        entry = _pick_account_entry(key, strict=True)
        if not isinstance(entry.get("thinking_levels"), list):
            continue
        for lvl in cached_thinking_levels(key, strict=True):
            val = str(lvl["value"])
            if val not in seen:
                seen.add(val)
                out.append(dict(lvl))
    return out if out else cached_thinking_levels()


def union_combined_models(
    account_keys: list[str | None],
    *,
    include_quota: bool = True,
) -> list[dict[str, str]]:
    """Return union of mode-qualified model choices (``chat/<id>`` and ``task/<id>``) across ``account_keys``."""
    if not account_keys:
        return combined_models_for_account(include_quota=include_quota)
    out: list[dict[str, str]] = []
    has_task = any(task_mode_enabled(k, strict=True) for k in account_keys)
    for mode, label in (("chat", "Chat"), ("task", "Task")):
        if mode == "task" and not has_task:
            continue
        for m in union_models_for_mode(mode, account_keys, include_quota=include_quota):
            mid = str(m["modelId"])
            name = str(m["name"])
            out.append({
                "modelId": format_mode_model_id(mode, mid),
                "name": f"{name} ({label})",
            })
    return out
