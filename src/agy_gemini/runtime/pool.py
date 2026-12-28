"""Multi-account load balancer, cooldown tracking, and idle browser reaper."""

from __future__ import annotations

import concurrent.futures
import dataclasses
import datetime
import json
import time
from pathlib import Path

from agy_gemini.browser import chrome, usage
from agy_gemini.core import accounts, config
from agy_gemini.runtime import activity

DEFAULT_USAGE_COOLDOWN_S = 600.0
DEFAULT_VERIFY_COOLDOWN_S = 900.0


def _pool_state_path() -> Path:
    return config.CACHE_DIR / "account-pool.json"


def _pool_lock_path() -> Path:
    return _pool_state_path().with_suffix(".lock")


def _read_state() -> dict:
    data = config.read_json(_pool_state_path(), {})
    if not isinstance(data, dict):
        data = {}
    return {
        "rr_cursor": int(data.get("rr_cursor") or 0),
        "cooldowns": dict(data.get("cooldowns") or {}) if isinstance(data.get("cooldowns"), dict) else {},
        "last_used": dict(data.get("last_used") or {}) if isinstance(data.get("last_used"), dict) else {},
    }


def _write_state(state: dict) -> None:
    path = _pool_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    config.write_private(path, json.dumps(state, indent=2), fsync=False)


def mark_account_cooldown(
    account_id: str,
    *,
    reason: str = "usage_limit",
    seconds: float | None = None,
    until: float | None = None,
    model: str = "",
) -> None:
    """Record a temporary cooldown for ``account_id`` (e.g. after quota limit or verification)."""
    aid = str(account_id or "").strip().lower()
    if not aid:
        return
    now = time.time()
    if until is not None and float(until) > now:
        deadline = round(float(until), 1)
    else:
        dur = (
            float(seconds)
            if seconds is not None
            else (DEFAULT_VERIFY_COOLDOWN_S if reason == "verification" else DEFAULT_USAGE_COOLDOWN_S)
        )
        deadline = round(now + max(0.0, dur), 1)
    try:
        with config.file_lock(_pool_lock_path()):
            st = _read_state()
            st["cooldowns"][aid] = {
                "until": deadline,
                "reason": str(reason or "cooldown"),
                "model": str(model or "").strip().lower(),
            }
            _write_state(st)
    except OSError:
        pass


def clear_account_cooldown(account_id: str) -> None:
    aid = str(account_id or "").strip().lower()
    if not aid:
        return
    try:
        with config.file_lock(_pool_lock_path()):
            st = _read_state()
            if aid in st["cooldowns"]:
                st["cooldowns"].pop(aid, None)
                _write_state(st)
    except OSError:
        pass


def touch_account_used(account_id: str, *, now: float | None = None) -> None:
    aid = str(account_id or "").strip().lower()
    if not aid:
        return
    ts = round(time.time() if now is None else float(now), 1)
    try:
        with config.file_lock(_pool_lock_path()):
            st = _read_state()
            st["last_used"][aid] = ts
            _write_state(st)
    except OSError:
        pass


def get_account_cooldown(account_id: str, *, now: float | None = None) -> dict | None:
    aid = str(account_id or "").strip().lower()
    if not aid:
        return None
    cur_now = time.time() if now is None else float(now)
    entry = _read_state()["cooldowns"].get(aid)
    if not isinstance(entry, dict):
        return None
    until = float(entry.get("until") or 0.0)
    if until <= cur_now:
        return None
    return entry


def _parse_iso_ts(raw: str | None) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        dt = datetime.datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s)
        return dt.timestamp() if dt.tzinfo is not None else None
    except ValueError:
        return None


def earliest_pool_reset_iso(*, now: datetime.datetime | None = None) -> str | None:
    """Return the earliest future UTC ISO-8601 reset timestamp across enabled accounts.

    When all enabled accounts are exhausted, the pool unblocks as soon as the *first*
    enabled account resets, so reporting the minimum future reset avoids over-blocking
    upstream schedulers (e.g. T3 Code DelegateLaunches).
    """
    ref_utc = now if now is not None else datetime.datetime.now(datetime.UTC)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=datetime.UTC)
    ref_ts = ref_utc.timestamp()
    st = _read_state()
    cooldowns = st["cooldowns"]
    candidates: list[float] = []

    for ctx in accounts.enabled_accounts():
        acct_reset: float | None = None
        try:
            snap = usage._read_cache(acct=ctx)
        except Exception:
            snap = None
        if snap is not None:
            spent_resets: list[float] = []
            for win in snap.windows:
                if win.used_percent is None or win.used_percent < 100.0 or not win.resets_at:
                    continue
                ts = _parse_iso_ts(win.resets_at)
                if ts is not None and ts > ref_ts:
                    spent_resets.append(ts)
            if spent_resets:
                # For a single account, it unblocks when its latest spent window resets.
                acct_reset = max(spent_resets)
        cd = cooldowns.get(ctx.id) if isinstance(cooldowns.get(ctx.id), dict) else None
        if cd is not None and str(cd.get("reason") or "") == "usage_limit":
            cd_until = float(cd.get("until") or 0.0)
            if cd_until > ref_ts:
                acct_reset = max(acct_reset, cd_until) if acct_reset is not None else cd_until
        if acct_reset is not None:
            candidates.append(acct_reset)

    if not candidates:
        return None
    earliest_dt = datetime.datetime.fromtimestamp(min(candidates), tz=datetime.UTC).replace(microsecond=0)
    return earliest_dt.isoformat().replace("+00:00", "Z")


@dataclasses.dataclass(frozen=True)
class AccountHealth:
    ctx: accounts.AccountContext
    active_tabs: int
    verification_active: bool
    cooldown_reason: str
    cooldown_until: float
    session_pct: float | None
    weekly_pct: float | None
    supports_request: bool
    eligible: bool
    skip_reason: str = ""

    @property
    def max_usage_pct(self) -> float:
        vals = [v for v in (self.session_pct, self.weekly_pct) if v is not None]
        return max(vals) if vals else 0.0


def snapshot_usage_pcts(ctx: accounts.AccountContext, *, now: float | None = None) -> tuple[float | None, float | None]:
    try:
        snap = usage._read_cache(acct=ctx)
    except Exception:
        return None, None
    if snap is None:
        return None, None
    cur_now = time.time() if now is None else float(now)
    s_pct: float | None = None
    w_pct: float | None = None
    for win in snap.windows:
        if win.used_percent is None:
            continue
        reset_ts = _parse_iso_ts(win.resets_at)
        pct = 0.0 if (reset_ts is not None and reset_ts <= cur_now) else float(win.used_percent)
        if win.kind == "session":
            s_pct = pct if s_pct is None else max(s_pct, pct)
        elif win.kind == "weekly":
            w_pct = pct if w_pct is None else max(w_pct, pct)
    return s_pct, w_pct


_snapshot_pcts = snapshot_usage_pcts


def effective_strategy() -> str:
    """Return active load-balancing strategy: explicit env/config.env override > accounts.json > default."""
    return accounts.registry_strategy()


def _run_counts_by_account(*, exclude_run_key: str = "") -> dict[str, int]:
    counts: dict[str, int] = {}
    for rk, aid in activity.active_run_accounts().items():
        if exclude_run_key and rk == exclude_run_key:
            continue
        key = str(aid or "").strip().lower()
        if not key:
            continue
        counts[key] = counts.get(key, 0) + 1
    return counts


def inspect_pool(
    *,
    mode: str = "chat",
    model: str = "auto",
    exclude_ids: set[str] | None = None,
    now: float | None = None,
    active_counts: dict[str, int] | None = None,
    exclude_run_key: str = "",
) -> list[AccountHealth]:
    """Inspect all enabled accounts and compute health/eligibility for ``(mode, model)``."""
    cur_now = time.time() if now is None else float(now)
    excluded = {str(x or "").strip().lower() for x in (exclude_ids or set()) if x}
    st = _read_state()
    cooldowns = st["cooldowns"]
    norm_model = config.normalize_model_id(model, mode=mode) if model else "auto"
    run_counts = (
        dict(active_counts)
        if active_counts is not None
        else _run_counts_by_account(exclude_run_key=exclude_run_key)
    )

    enabled = accounts.enabled_accounts()

    def _check_verifying(c: accounts.AccountContext) -> bool:
        try:
            return bool(chrome.verification_active(acct=c))
        except Exception:
            return False

    if len(enabled) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(enabled))) as ex:
            verifying_map = dict(zip((c.id for c in enabled), ex.map(_check_verifying, enabled), strict=True))
    else:
        verifying_map = {c.id: _check_verifying(c) for c in enabled}

    out: list[AccountHealth] = []
    for ctx in enabled:
        aid = ctx.id
        tab_count = len(config.active_tab_targets(account_id=aid, exclude_run_key=exclude_run_key))
        active_tabs = max(tab_count, int(run_counts.get(aid, 0) or 0))
        verifying = verifying_map.get(aid, False)

        cd = cooldowns.get(aid) if isinstance(cooldowns.get(aid), dict) else None
        cd_until = float(cd.get("until") or 0.0) if cd else 0.0
        cd_active = cd is not None and cd_until > cur_now
        cd_reason = str(cd.get("reason") or "cooldown") if cd_active else ""
        cd_model = str(cd.get("model") or "").strip().lower() if cd_active else ""
        # Model-scoped usage cooldowns only block that specific model (or auto if model wasn't known).
        cd_blocks = cd_active and (
            cd_reason != "usage_limit"
            or not cd_model
            or cd_model == "auto"
            or not norm_model
            or norm_model == "auto"
            or cd_model == norm_model
        )

        acct_key = ctx.account_key
        # Check plan entitlement only (include_quota=True); temporary quota limits are
        # enforced dynamically via reset-aware cooldowns, snapshot_usage_pcts, and runtime failover.
        supports = config.account_supports_mode_model(
            acct_key, mode, norm_model, include_quota=True, strict=True,
        )
        s_pct, w_pct = _snapshot_pcts(ctx, now=cur_now)

        skip_reason = ""
        if aid in excluded:
            skip_reason = "excluded"
        elif verifying:
            skip_reason = "verification_active"
        elif cd_blocks:
            skip_reason = cd_reason or "cooldown"
        elif not supports:
            skip_reason = "unsupported_model"
        elif (s_pct is not None and s_pct >= 100.0) or (w_pct is not None and w_pct >= 100.0):
            skip_reason = "quota_exhausted"

        out.append(AccountHealth(
            ctx=ctx,
            active_tabs=active_tabs,
            verification_active=verifying,
            cooldown_reason=cd_reason,
            cooldown_until=cd_until if cd_active else 0.0,
            session_pct=s_pct,
            weekly_pct=w_pct,
            supports_request=supports,
            eligible=(skip_reason == ""),
            skip_reason=skip_reason,
        ))
    return out


def _pick_round_robin(candidates: list[AccountHealth]) -> AccountHealth:
    ordered = sorted(candidates, key=lambda h: (h.ctx.priority, h.ctx.id))
    try:
        with config.file_lock(_pool_lock_path()):
            st = _read_state()
            cursor = int(st.get("rr_cursor") or 0)
            chosen = ordered[cursor % len(ordered)]
            st["rr_cursor"] = (cursor + 1) % max(1, len(ordered))
            st["last_used"][chosen.ctx.id] = round(time.time(), 1)
            _write_state(st)
            return chosen
    except OSError:
        return ordered[0]


def has_candidate(
    *,
    mode: str = "chat",
    model: str = "auto",
    exclude_ids: set[str] | None = None,
    explicit_account: str = "",
) -> bool:
    """Return True if at least one enabled account can serve ``(mode, model)`` ignoring concurrency."""
    excluded = {str(x or "").strip().lower() for x in (exclude_ids or set()) if x}
    explicit = str(explicit_account or "").strip()
    if explicit:
        ctx = accounts.find_account(explicit)
        return ctx is not None and ctx.enabled and ctx.id not in excluded
    if not accounts.is_multi_account():
        ctx = accounts.resolve_account(None)
        return ctx.id not in excluded
    health = inspect_pool(mode=mode, model=model, exclude_ids=excluded)
    if any(h.eligible for h in health):
        return True
    return any(
        h.ctx.id not in excluded
        and not h.verification_active
        and h.cooldown_reason != "verification"
        and h.supports_request
        for h in health
    )


def select_account(
    *,
    mode: str = "chat",
    model: str = "auto",
    exclude_ids: set[str] | None = None,
    strategy: str | None = None,
    explicit_account: str = "",
    max_active: int = 0,
    use_account_limits: bool = False,
    active_counts: dict[str, int] | None = None,
    exclude_run_key: str = "",
) -> accounts.AccountContext | None:
    """Select the best enabled account for a new Gemini chat turn."""
    excluded = {str(x or "").strip().lower() for x in (exclude_ids or set()) if x}
    explicit = str(explicit_account or "").strip()

    def _slot_limit(ctx: accounts.AccountContext) -> int:
        return ctx.effective_max_concurrent() if use_account_limits else max_active

    if explicit:
        ctx = accounts.find_account(explicit)
        if ctx is None or not ctx.enabled or ctx.id in excluded:
            return None
        lim = _slot_limit(ctx)
        if lim > 0:
            run_counts = (
                dict(active_counts)
                if active_counts is not None
                else _run_counts_by_account(exclude_run_key=exclude_run_key)
            )
            tab_count = len(config.active_tab_targets(account_id=ctx.id, exclude_run_key=exclude_run_key))
            if max(tab_count, int(run_counts.get(ctx.id, 0) or 0)) >= lim:
                return None
        touch_account_used(ctx.id)
        return ctx

    if not accounts.is_multi_account():
        ctx = accounts.resolve_account(None)
        if ctx.id in excluded:
            return None
        return ctx

    pool = inspect_pool(
        mode=mode,
        model=model,
        exclude_ids=excluded,
        active_counts=active_counts,
        exclude_run_key=exclude_run_key,
    )
    if not pool:
        return None

    def _has_slot(h: AccountHealth) -> bool:
        lim = _slot_limit(h.ctx)
        return lim <= 0 or h.active_tabs < lim

    eligible = [h for h in pool if h.eligible]
    if eligible:
        # When healthy accounts exist, respect per-account concurrency rather than spilling onto exhausted accounts.
        candidates = [h for h in eligible if _has_slot(h)]
    else:
        # Soft fallback: allow accounts with stale 100% cached usage or expiring usage-limit cooldowns,
        # while still excluding explicitly excluded accounts, active/cooldown verification, and unsupported models.
        soft = [
            h for h in pool
            if h.ctx.id not in excluded
            and not h.verification_active
            and h.cooldown_reason != "verification"
            and h.supports_request
        ]
        candidates = [h for h in soft if _has_slot(h)]
    if not candidates:
        return None

    strat = (strategy or effective_strategy() or "least_used").strip().lower()
    if strat == "round_robin":
        return _pick_round_robin(candidates).ctx

    if strat == "priority":
        chosen = min(candidates, key=lambda h: (h.ctx.priority, h.active_tabs, h.max_usage_pct, h.ctx.id))
    elif strat == "least_busy":
        chosen = min(candidates, key=lambda h: (h.active_tabs, h.ctx.priority, h.max_usage_pct, h.ctx.id))
    else:  # "least_used" (default)
        chosen = min(candidates, key=lambda h: (h.max_usage_pct, h.active_tabs, h.ctx.priority, h.ctx.id))

    touch_account_used(chosen.ctx.id)
    return chosen.ctx


def reap_idle_browsers(*, ttl: int | None = None, now: float | None = None) -> list[str]:
    """Stop non-primary Chrome instances that have been idle longer than ``ttl`` seconds."""
    if not accounts.is_multi_account():
        return []
    effective_ttl = config.idle_browser_ttl() if ttl is None else int(ttl)
    if effective_ttl <= 0:
        return []
    cur_now = time.time() if now is None else float(now)
    last_used = _read_state()["last_used"]
    reaped: list[str] = []
    for ctx in accounts.list_accounts():
        if ctx.is_primary:
            continue
        if config.active_tab_targets(account_id=ctx.id):
            continue
        last_ts = float(last_used.get(ctx.id) or 0.0)
        if last_ts > 0.0 and (cur_now - last_ts) < effective_ttl:
            continue
        try:
            if chrome.verification_active(acct=ctx):
                continue
            if not chrome.cdp_up(acct=ctx):
                continue
        except Exception:
            continue
        if last_ts <= 0.0:
            # First time seeing this running browser without a recorded timestamp: record now instead of killing immediately.
            touch_account_used(ctx.id, now=cur_now)
            continue
        if (cur_now - last_ts) >= effective_ttl:
            try:
                ctx.cache_dir.mkdir(parents=True, exist_ok=True)
                with (
                    config.file_lock(ctx.lock_path("browser-tabs.lock"), blocking=False),
                    config.file_lock(ctx.lock_path("browser-probe.lock"), blocking=False),
                ):
                    if config.active_tab_targets(account_id=ctx.id):
                        continue
                    if chrome.verification_active(acct=ctx):
                        continue
                    chrome.stop_browser(acct=ctx)
                    reaped.append(ctx.id)
            except (BlockingIOError, OSError, TimeoutError):
                continue
            except Exception as exc:
                config.debug(f"reap_idle_browsers({ctx.id}): {exc}")
    return reaped
