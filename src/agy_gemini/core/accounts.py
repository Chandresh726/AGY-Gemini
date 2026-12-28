"""Multi-account registry, AccountContext paths/ports, and backward-compatible primary synthesis."""

from __future__ import annotations

import os
import re
import shutil
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agy_gemini.core import io as _io
from agy_gemini.core import paths as _paths
from agy_gemini.core import settings as _settings
from agy_gemini.core import state as _state

PRIMARY_ACCOUNT_ID = "primary"
VALID_LB_STRATEGIES: tuple[str, ...] = ("least_used", "priority", "round_robin", "least_busy")
DEFAULT_LB_STRATEGY = "least_used"
_ACCOUNT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_WIN_RESERVED_NAMES = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})


@dataclass(frozen=True)
class AccountContext:
    """Resolved runtime configuration and isolated paths for a single Gemini browser account."""

    id: str
    email: str
    cdp_port: int
    profile_dir: Path
    cache_dir: Path
    profile_name: str = "Default"
    enabled: bool = True
    priority: int = 1
    weight: int = 1
    max_concurrent: int = 0
    connector: str = ""
    is_primary: bool = False

    @property
    def account_key(self) -> str:
        """Cache key used in ``accounts.json`` (email when known, else id/default)."""
        return (self.email or ("default" if self.is_primary else self.id)).strip().lower()

    @property
    def browser_pid(self) -> Path:
        return _paths.BROWSER_PID if self.is_primary else (self.cache_dir / "browser.pid")

    @property
    def browser_log(self) -> Path:
        return _paths.BROWSER_LOG if self.is_primary else (self.cache_dir / "browser.log")

    @property
    def warm_tab_file(self) -> Path:
        return _paths.WARM_TAB_FILE if self.is_primary else (self.cache_dir / "warm-tab.json")

    @property
    def session_tabs_file(self) -> Path:
        return _paths.SESSION_TABS_FILE if self.is_primary else (self.cache_dir / "session-tabs.json")

    @property
    def usage_cache(self) -> Path:
        return _paths.USAGE_CACHE if self.is_primary else (self.cache_dir / "usage.json")

    @property
    def verify_flag(self) -> Path:
        return self.cache_dir / "verify-visible.flag"

    @property
    def last_new_tab_file(self) -> Path:
        return self.cache_dir / "last-new-tab.ts"

    def lock_path(self, name: str) -> Path:
        return self.cache_dir / name

    def effective_connector(self) -> str:
        return self.connector.strip() or (
            _settings.setting("AGY_GEMINI_CONNECTOR", _paths.DEFAULT_CONNECTOR).strip()
            or _paths.DEFAULT_CONNECTOR
        )

    def effective_max_concurrent(self) -> int:
        if self.max_concurrent > 0:
            return self.max_concurrent
        return _settings.max_concurrent_turns()

    def to_registry_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "email": self.email,
            "cdp_port": self.cdp_port,
            "profile_dir": str(self.profile_dir),
            "profile_name": self.profile_name,
            "enabled": self.enabled,
            "priority": self.priority,
            "weight": self.weight,
            "max_concurrent": self.max_concurrent,
            "connector": self.connector,
        }


def slugify_account_id(raw: str) -> str:
    """Normalize a user-provided account name into a safe filesystem/registry identifier."""
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", (raw or "").strip().lower()).strip("-_")[:32].rstrip("-_")
    if not cleaned or cleaned in _WIN_RESERVED_NAMES or not _ACCOUNT_ID_RE.fullmatch(cleaned):
        return ""
    return cleaned


def _parse_bool(val: Any, *, default: bool = True) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("0", "false", "no", "off", ""):
            return False
        if low in ("1", "true", "yes", "on"):
            return True
    return default


def _is_symlink_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
        return bool(getattr(st, "st_file_attributes", 0) & 0x400)
    except OSError:
        return True


def _is_strict_subpath(child: Path, base: Path) -> bool:
    try:
        if _is_symlink_or_junction(child):
            return False
        real_child = os.path.normcase(os.path.realpath(child))
        real_base = os.path.normcase(os.path.realpath(base))
        if real_child == real_base:
            return False
        return os.path.commonpath([real_child, real_base]) == real_base
    except (OSError, ValueError):
        return False


def default_primary_account() -> AccountContext:
    """Synthesize the default primary account from existing single-account config/paths."""
    email = _settings.setting("AGY_GEMINI_ACCOUNT").strip()
    raw_prof = _settings.setting("AGY_GEMINI_BROWSER_PROFILE").strip()
    prof = Path(raw_prof).expanduser() if raw_prof else _paths.BROWSER_PROFILE
    prof_name = (_settings.setting("AGY_GEMINI_BROWSER_PROFILE_DIR") or "Default").strip() or "Default"
    return AccountContext(
        id=PRIMARY_ACCOUNT_ID,
        email=email,
        cdp_port=_settings.cdp_port(),
        profile_dir=prof,
        cache_dir=_paths.CACHE_DIR,
        profile_name=prof_name,
        enabled=True,
        priority=1,
        weight=1,
        max_concurrent=0,
        connector="",
        is_primary=True,
    )


def _registry_path() -> Path:
    return _paths.ACCOUNTS_REGISTRY


def _account_cache_dir(aid: str, *, is_primary: bool) -> Path:
    return _paths.CACHE_DIR if is_primary else (_paths.CACHE_DIR / "accounts" / aid)


def _account_profile_dir(aid: str, raw_profile: str | None, *, is_primary: bool) -> Path:
    if raw_profile and str(raw_profile).strip():
        return Path(str(raw_profile).strip()).expanduser()
    if is_primary:
        raw_env = _settings.setting("AGY_GEMINI_BROWSER_PROFILE").strip()
        return Path(raw_env).expanduser() if raw_env else _paths.BROWSER_PROFILE
    return _paths.HOME / "accounts" / aid / "browser-profile"


def _parse_account_entry(raw: dict[str, Any], *, index: int) -> AccountContext | None:
    if not isinstance(raw, dict):
        return None
    aid = slugify_account_id(str(raw.get("id") or ""))
    if not aid:
        return None
    is_primary = aid == PRIMARY_ACCOUNT_ID
    try:
        port = int(raw.get("cdp_port") or (_settings.cdp_port() if is_primary else _paths.DEFAULT_CDP_PORT + index))
    except (TypeError, ValueError):
        port = _settings.cdp_port() if is_primary else (_paths.DEFAULT_CDP_PORT + index)
    if not (1 <= port <= 65535):
        port = _settings.cdp_port() if is_primary else (_paths.DEFAULT_CDP_PORT + index)
    email = str(raw.get("email") or "").strip()
    if is_primary and not email:
        email = _settings.setting("AGY_GEMINI_ACCOUNT").strip()
    prof = _account_profile_dir(aid, raw.get("profile_dir"), is_primary=is_primary)
    prof_name = str(raw.get("profile_name") or "Default").strip() or "Default"
    try:
        priority = max(1, int(raw.get("priority") or (index + 1)))
    except (TypeError, ValueError):
        priority = index + 1
    try:
        weight = max(1, int(raw.get("weight") or 1))
    except (TypeError, ValueError):
        weight = 1
    try:
        max_conc = max(0, int(raw.get("max_concurrent") or 0))
    except (TypeError, ValueError):
        max_conc = 0
    return AccountContext(
        id=aid,
        email=email,
        cdp_port=port,
        profile_dir=prof,
        cache_dir=_account_cache_dir(aid, is_primary=is_primary),
        profile_name=prof_name,
        enabled=_parse_bool(raw.get("enabled", True), default=True),
        priority=priority,
        weight=weight,
        max_concurrent=max_conc,
        connector=str(raw.get("connector") or "").strip(),
        is_primary=is_primary,
    )


def load_registry_raw() -> dict[str, Any]:
    data = _io.read_json(_registry_path(), None)
    return data if isinstance(data, dict) else {}


def save_registry_raw(data: dict[str, Any]) -> None:
    _io.write_json(_registry_path(), data)


def registry_strategy() -> str:
    env_raw = _settings.setting("AGY_GEMINI_LB_STRATEGY").strip().lower()
    if env_raw in VALID_LB_STRATEGIES:
        return env_raw
    raw = str(load_registry_raw().get("strategy") or "").strip().lower()
    return raw if raw in VALID_LB_STRATEGIES else DEFAULT_LB_STRATEGY


def set_registry_strategy(strategy: str) -> str:
    """Persist the load-balancing strategy in ``accounts.json``."""
    norm = str(strategy or "").strip().lower()
    if norm not in VALID_LB_STRATEGIES:
        raise ValueError(f"invalid strategy {strategy!r}; choose one of: {', '.join(VALID_LB_STRATEGIES)}")
    with _state.file_lock(_registry_path().with_suffix(".lock")):
        data = _ensure_registry_seeded_locked()
        data["strategy"] = norm
        save_registry_raw(data)
    return norm


def list_accounts(*, enabled_only: bool = False) -> list[AccountContext]:
    """Return configured accounts, synthesizing ``primary`` when no registry file exists."""
    data = load_registry_raw()
    raw_items = data.get("accounts")
    parsed: list[AccountContext] = []
    seen_ids: set[str] = set()
    if isinstance(raw_items, list):
        for idx, item in enumerate(raw_items):
            acct = _parse_account_entry(item, index=idx)
            if acct is not None and acct.id not in seen_ids:
                seen_ids.add(acct.id)
                parsed.append(acct)
    if not parsed:
        parsed = [default_primary_account()]
    if enabled_only:
        return [a for a in parsed if a.enabled]
    return parsed


def enabled_accounts() -> list[AccountContext]:
    """Return all enabled accounts ordered by (priority, id)."""
    return list_accounts(enabled_only=True)


def is_multi_account() -> bool:
    return len(list_accounts()) > 1


def find_account(ref: str | AccountContext | None) -> AccountContext | None:
    """Look up an account by AccountContext, id, or email (case-insensitive)."""
    if isinstance(ref, AccountContext):
        return ref
    needle = (ref or "").strip().lower()
    if not needle:
        return None
    for acct in list_accounts():
        if acct.id.lower() == needle or (acct.email and acct.email.lower() == needle):
            return acct
    return None


def resolve_account(ref: str | AccountContext | None = None, *, strict: bool = False) -> AccountContext:
    """Resolve an account reference to an AccountContext (defaults to primary when ``ref`` is empty)."""
    if isinstance(ref, AccountContext):
        return ref
    all_accts = list_accounts()
    primary = next((a for a in all_accts if a.is_primary), all_accts[0])
    needle = (ref or "").strip()
    if not needle:
        return primary
    low = needle.lower()
    for acct in all_accts:
        if acct.id.lower() == low or (acct.email and acct.email.lower() == low):
            return acct
    if strict:
        raise KeyError(f"unknown account: {needle!r}")
    # Backward compatibility: if an unconfigured email is passed on a single-account setup, keep primary browser.
    if len(all_accts) == 1 and "@" in needle:
        return primary
    raise KeyError(f"unknown account: {needle!r}")


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.15)
        try:
            return s.connect_ex(("127.0.0.1", port)) == 0
        except OSError:
            return False


def next_free_cdp_port(start: int | None = None, *, reserved: set[int] | None = None) -> int:
    """Allocate the next unused loopback port for a new account's Chromium CDP endpoint."""
    used = {a.cdp_port for a in list_accounts()}
    if reserved:
        used.update(reserved)
    base = int(start if start is not None else _settings.cdp_port())
    for port in range(max(1024, base), 65535):
        if port in used:
            continue
        if not _port_in_use(port):
            return port
    raise RuntimeError("no free local TCP port available for Chromium CDP")


def _ensure_registry_seeded_locked() -> dict[str, Any]:
    data = load_registry_raw()
    raw_items = data.get("accounts")
    if isinstance(raw_items, list) and raw_items:
        return data
    primary = default_primary_account()
    return {
        "version": 1,
        "strategy": DEFAULT_LB_STRATEGY,
        "accounts": [primary.to_registry_dict()],
    }


def add_account(
    account_id: str | None = None,
    *,
    email: str = "",
    cdp_port: int | None = None,
    profile_dir: Path | str | None = None,
    profile_name: str = "Default",
    priority: int | None = None,
    weight: int = 1,
    max_concurrent: int = 0,
    connector: str = "",
) -> AccountContext:
    """Register a new Gemini account with an isolated browser profile and CDP port."""
    with _state.file_lock(_registry_path().with_suffix(".lock")):
        data = _ensure_registry_seeded_locked()
        existing = [
            a for idx, item in enumerate(data.get("accounts") or [])
            if (a := _parse_account_entry(item, index=idx)) is not None
        ]
        existing_ids = {a.id for a in existing}
        existing_ports = {a.cdp_port for a in existing}
        existing_emails = {a.email.lower() for a in existing if a.email}

        clean_email = (email or "").strip()
        if clean_email and clean_email.lower() in existing_emails:
            raise ValueError(f"account with email {clean_email!r} is already registered")

        if account_id:
            aid = slugify_account_id(account_id)
            if not aid:
                raise ValueError(f"invalid account id {account_id!r} (use letters, digits, hyphens, underscores)")
            if aid in existing_ids:
                raise ValueError(f"account id {aid!r} already exists")
        else:
            n = len(existing) + 1
            while f"acct-{n}" in existing_ids:
                n += 1
            aid = f"acct-{n}"

        if cdp_port is not None:
            port = int(cdp_port)
            if not (1024 <= port <= 65535):
                raise ValueError(f"invalid cdp_port {port}")
            if port in existing_ports:
                raise ValueError(f"cdp_port {port} is already assigned to another account")
        else:
            port = next_free_cdp_port(reserved=existing_ports)

        prof = _account_profile_dir(aid, str(profile_dir) if profile_dir else None, is_primary=False)
        acct = AccountContext(
            id=aid,
            email=clean_email,
            cdp_port=port,
            profile_dir=prof,
            cache_dir=_account_cache_dir(aid, is_primary=False),
            profile_name=(profile_name or "Default").strip() or "Default",
            enabled=True,
            priority=max(1, int(priority)) if priority is not None else (len(existing) + 1),
            weight=max(1, int(weight)),
            max_concurrent=max(0, int(max_concurrent)),
            connector=(connector or "").strip(),
            is_primary=False,
        )
        data.setdefault("version", 1)
        data.setdefault("strategy", DEFAULT_LB_STRATEGY)
        data["accounts"] = [a.to_registry_dict() for a in existing] + [acct.to_registry_dict()]
        save_registry_raw(data)
        return acct


def update_account(ref: str, **fields: Any) -> AccountContext:
    """Update fields (email, enabled, priority, weight, max_concurrent, connector, cdp_port) on a registered account."""
    allowed = {"email", "enabled", "priority", "weight", "max_concurrent", "connector", "cdp_port", "profile_name"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"unsupported account fields: {', '.join(sorted(unknown))}")
    with _state.file_lock(_registry_path().with_suffix(".lock")):
        data = _ensure_registry_seeded_locked()
        raw_items = list(data.get("accounts") or [])
        low = (ref or "").strip().lower()
        slug = slugify_account_id(low)
        target_idx = -1
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                continue
            iid = slugify_account_id(str(item.get("id") or ""))
            iemail = str(item.get("email") or "").strip().lower()
            if low and ((slug and iid == slug) or (iemail and iemail == low)):
                target_idx = idx
                break
        if target_idx < 0:
            raise KeyError(f"unknown account: {ref!r}")
        entry = dict(raw_items[target_idx])
        if "email" in fields:
            new_email = str(fields["email"] or "").strip()
            for idx, item in enumerate(raw_items):
                if idx != target_idx and isinstance(item, dict):
                    other = str(item.get("email") or "").strip().lower()
                    if new_email and other == new_email.lower():
                        raise ValueError(f"email {new_email!r} is already assigned to account {item.get('id')!r}")
            entry["email"] = new_email
        if "cdp_port" in fields:
            new_port = int(fields["cdp_port"])
            if not (1024 <= new_port <= 65535):
                raise ValueError(f"invalid cdp_port {new_port}")
            for idx, item in enumerate(raw_items):
                if idx != target_idx and isinstance(item, dict):
                    try:
                        other_port = int(item.get("cdp_port") or 0)
                    except (TypeError, ValueError):
                        other_port = 0
                    if other_port == new_port:
                        raise ValueError(f"cdp_port {new_port} is already assigned to account {item.get('id')!r}")
            entry["cdp_port"] = new_port
        if "enabled" in fields:
            entry["enabled"] = _parse_bool(fields["enabled"], default=True)
        if "priority" in fields:
            entry["priority"] = max(1, int(fields["priority"]))
        if "weight" in fields:
            entry["weight"] = max(1, int(fields["weight"]))
        if "max_concurrent" in fields:
            entry["max_concurrent"] = max(0, int(fields["max_concurrent"]))
        if "connector" in fields:
            entry["connector"] = str(fields["connector"] or "").strip()
        if "profile_name" in fields:
            entry["profile_name"] = str(fields["profile_name"] or "Default").strip() or "Default"
        raw_items[target_idx] = entry
        data["accounts"] = raw_items
        save_registry_raw(data)
        updated = _parse_account_entry(entry, index=target_idx)
        assert updated is not None
        return updated


def remove_account(ref: str, *, delete_profile: bool = False) -> AccountContext:
    """Remove an account from the registry (refuses to remove the last remaining or primary account)."""
    with _state.file_lock(_registry_path().with_suffix(".lock")):
        data = load_registry_raw()
        raw_items = list(data.get("accounts") or [])
        if not raw_items:
            raise KeyError(f"unknown account: {ref!r}")
        low = (ref or "").strip().lower()
        slug = slugify_account_id(low)
        target_idx = -1
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                continue
            iid = slugify_account_id(str(item.get("id") or ""))
            iemail = str(item.get("email") or "").strip().lower()
            if low and ((slug and iid == slug) or (iemail and iemail == low)):
                target_idx = idx
                break
        if target_idx < 0:
            raise KeyError(f"unknown account: {ref!r}")
        removed = _parse_account_entry(raw_items[target_idx], index=target_idx)
        assert removed is not None
        if removed.is_primary:
            raise ValueError("cannot remove the primary account")
        if len(raw_items) <= 1:
            raise ValueError("cannot remove the last remaining account")
        raw_items.pop(target_idx)
        data["accounts"] = raw_items
        save_registry_raw(data)
    if _is_strict_subpath(removed.cache_dir, _paths.CACHE_DIR / "accounts"):
        shutil.rmtree(removed.cache_dir, ignore_errors=True)
    if delete_profile and removed.profile_dir.exists() and _is_strict_subpath(removed.profile_dir, _paths.HOME / "accounts"):
        shutil.rmtree(removed.profile_dir, ignore_errors=True)
    return removed
