"""Read Gemini web UI usage limits over CDP with short-TTL caching and multi-surface formatters."""

from __future__ import annotations

import concurrent.futures
import dataclasses
import datetime
import re
import threading
import time
from collections.abc import Sequence
from typing import Any

from agy_gemini.browser import cdp, chrome
from agy_gemini.core import accounts, config

USAGE_URL = "https://gemini.google.com/usage"
DEFAULT_USAGE_CACHE_TTL = 30.0
DEFAULT_USAGE_BACKGROUND_MIN_AGE = 300.0

_FETCH_LOCK = threading.Lock()
_FETCH_LOCKS: dict[str, threading.Lock] = {}
_FETCH_LOCKS_GUARD = threading.Lock()


def _fetch_lock_for(acct_id: str) -> threading.Lock:
    if acct_id in ("", accounts.PRIMARY_ACCOUNT_ID):
        return _FETCH_LOCK
    with _FETCH_LOCKS_GUARD:
        lock = _FETCH_LOCKS.get(acct_id)
        if lock is None:
            lock = threading.Lock()
            _FETCH_LOCKS[acct_id] = lock
        return lock

_MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_PCT_USED_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*used\b", re.I)
_PCT_REMAINING_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*(?:remaining|left)\b", re.I)
_PCT_BARE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*%$")
_RESET_LINE_RE = re.compile(r"^resets?\b", re.I)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")

# Noise / UI chrome lines to skip when parsing the main text of gemini.google.com/usage
_IGNORE_LINES = frozenset({
    "info",
    "learn more",
    "upgrade",
    "arrow_forward_ios",
    "usage limits",
    "usage settings",
})
_STOP_SECTION_RE = re.compile(r"^(?:get \d+x more usage|usage settings|extra usage)\b", re.I)
_PLAN_BADGE_RE = re.compile(r"^(?:PRO|ULTRA|FREE|PLUS|ADVANCED|BUSINESS|ENTERPRISE|AI\s+(?:PRO|ULTRA|PLUS))$", re.I)

_KNOWN_SECTIONS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"^(?:current\s+usage|current\s+session|session\s+limit|5[- ]?hour\s+limit)$", re.I), "session", "session"),
    (re.compile(r"^weekly\s+(?:limit|usage)$", re.I), "weekly", "weekly"),
    (re.compile(r"^monthly\s+(?:limit|usage)$", re.I), "monthly", "monthly"),
)
_GENERIC_SECTION_RE = re.compile(r"^(?:daily|hourly|[a-z0-9][a-z0-9 -]{1,28})\s+(?:limit|usage)$", re.I)

_EXTRACT_USAGE_JS = r"""(() => {
    const main = document.querySelector('main, [role="main"]') || document.body;
    const acct = [...document.querySelectorAll('a[aria-label^="Google Account"], button[aria-label^="Google Account"]')]
        .map(el => el.getAttribute('aria-label') || '')
        .join(' ');
    return {
        url: location.href,
        signedOut: location.hostname === 'accounts.google.com' ||
            [...document.querySelectorAll('a,button')].some(e => /^sign in$/i.test((e.innerText || '').trim())),
        accountRaw: acct,
        mainText: (main?.innerText || '').trim(),
    };
})()"""


class UsageError(RuntimeError):
    """Raised when Gemini usage limits cannot be read from the bridge browser."""


@dataclasses.dataclass(frozen=True)
class UsageWindow:
    id: str
    kind: str  # "session" | "weekly" | "monthly" | "other"
    label: str
    used_percent: float | None = None
    resets_at: str | None = None  # ISO-8601 UTC timestamp
    resets_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "used_percent": self.used_percent,
            "resets_at": self.resets_at,
            "resets_text": self.resets_text,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UsageWindow:
        pct = data.get("used_percent")
        return cls(
            id=str(data.get("id") or "other"),
            kind=str(data.get("kind") or "other"),
            label=str(data.get("label") or ""),
            used_percent=float(pct) if isinstance(pct, (int, float)) else None,
            resets_at=str(data["resets_at"]) if data.get("resets_at") else None,
            resets_text=str(data.get("resets_text") or ""),
        )


@dataclasses.dataclass(frozen=True)
class UsageSnapshot:
    account: str
    plan: str
    fetched_at: str  # ISO-8601 UTC timestamp
    windows: tuple[UsageWindow, ...]
    extra_usage: str = ""
    raw_text: str = ""
    source: str = "live"  # "live" | "cache" | "stale"
    account_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "account": self.account,
            "plan": self.plan,
            "fetched_at": self.fetched_at,
            "windows": [w.to_dict() for w in self.windows],
            "extra_usage": self.extra_usage,
            "raw_text": self.raw_text,
            "source": self.source,
        }
        if self.account_id:
            out["account_id"] = self.account_id
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, source: str | None = None) -> UsageSnapshot:
        raw_windows = data.get("windows") or ()
        windows = tuple(UsageWindow.from_dict(w) for w in raw_windows if isinstance(w, dict))
        return cls(
            account=str(data.get("account") or ""),
            plan=str(data.get("plan") or ""),
            fetched_at=str(data.get("fetched_at") or ""),
            windows=windows,
            extra_usage=str(data.get("extra_usage") or ""),
            raw_text=str(data.get("raw_text") or ""),
            source=source or str(data.get("source") or "cache"),
            account_id=str(data.get("account_id") or ""),
        )


def usage_cache_ttl() -> float:
    raw, _ = config.effective_setting("AGY_GEMINI_USAGE_CACHE_TTL", str(int(DEFAULT_USAGE_CACHE_TTL)))
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        return DEFAULT_USAGE_CACHE_TTL


def usage_provider_id() -> str:
    raw, _ = config.effective_setting("AGY_GEMINI_USAGE_PROVIDER_ID", "")
    return str(raw or "").strip()


def _utc_iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_clock(hour_s: str, minute_s: str, ampm: str | None) -> tuple[int, int] | None:
    hour, minute = int(hour_s), int(minute_s)
    if minute < 0 or minute > 59:
        return None
    if ampm:
        ap = ampm.lower()
        if hour < 1 or hour > 12:
            return None
        if ap == "pm" and hour != 12:
            hour += 12
        elif ap == "am" and hour == 12:
            hour = 0
    elif hour < 0 or hour > 23:
        return None
    return hour, minute


def parse_reset_time(text: str, *, now: datetime.datetime | None = None) -> str | None:
    """Parse a Gemini reset string (e.g. 'Resets at 9:38 pm', 'Resets on 26 Dec at 2:38 pm') to ISO-8601 UTC."""
    s = re.sub(r"\s+", " ", (text or "").strip())
    if not s:
        return None
    ref = now if now is not None else datetime.datetime.now().astimezone()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=datetime.datetime.now().astimezone().tzinfo)

    # 1. Relative: "Resets in 2 hr 15 min", "Resets in 45 min", "Resets in 1 day 3 hours"
    m_rel = re.search(
        r"\bin\s+(?:(\d+)\s*(?:days?|d)\b\s*)?(?:(\d+)\s*(?:hours?|hrs?|h)\b\s*)?(?:(\d+)\s*(?:minutes?|mins?|m)\b)?",
        s,
        re.I,
    )
    if m_rel and any(m_rel.groups()):
        days = int(m_rel.group(1) or 0)
        hours = int(m_rel.group(2) or 0)
        mins = int(m_rel.group(3) or 0)
        if days or hours or mins:
            return _utc_iso(ref + datetime.timedelta(days=days, hours=hours, minutes=mins))

    # 2. Explicit date + time: "26 Dec at 2:38 pm", "Dec 26, 2026 at 2:38 pm", "26 Dec, 14:38"
    month_pat = "|".join(_MONTHS)
    m_dmy = re.search(
        rf"\b(\d{{1,2}})\s+({month_pat})(?:\s+(\d{{4}}))?(?:,|\s+at)?\s+(\d{{1,2}}):(\d{{2}})\s*(am|pm)?\b",
        s,
        re.I,
    )
    m_mdy = re.search(
        rf"\b({month_pat})\s+(\d{{1,2}})(?:,?\s+(\d{{4}}))?(?:,|\s+at)?\s+(\d{{1,2}}):(\d{{2}})\s*(am|pm)?\b",
        s,
        re.I,
    )
    if m_dmy or m_mdy:
        if m_dmy:
            day, month_name, year_s, h_s, min_s, ampm = m_dmy.groups()
        else:
            month_name, day, year_s, h_s, min_s, ampm = m_mdy.groups()
        clock = _parse_clock(h_s, min_s, ampm)
        if clock is None:
            return None
        month = _MONTHS[month_name.lower()]
        year = int(year_s) if year_s else ref.year
        try:
            dt = datetime.datetime(year, month, int(day), clock[0], clock[1], tzinfo=ref.tzinfo)
        except ValueError:
            return None
        if not year_s and dt < ref - datetime.timedelta(days=1):
            try:
                dt = dt.replace(year=year + 1)
            except ValueError:
                return None
        return _utc_iso(dt)

    # 3. Time-only: "Resets at 9:38 pm", "Resets tomorrow at 9:38 pm", "Resets at 21:38"
    m_time = re.search(r"\b(?:(tomorrow)\s+)?(?:at\s+)?(\d{1,2}):(\d{2})\s*(am|pm)?\b", s, re.I)
    if m_time:
        tomorrow_flag, h_s, min_s, ampm = m_time.groups()
        clock = _parse_clock(h_s, min_s, ampm)
        if clock is None:
            return None
        dt = ref.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0)
        if tomorrow_flag or dt <= ref - datetime.timedelta(minutes=1):
            dt += datetime.timedelta(days=1)
        return _utc_iso(dt)

    return None


def _classify_section(line: str) -> tuple[str, str, str] | None:
    """Return (id, kind, label) if `line` starts a usage window section, else None."""
    cleaned = re.sub(r"\s+", " ", line.strip())
    if not cleaned or cleaned.lower() in _IGNORE_LINES:
        return None
    for pat, wid, kind in _KNOWN_SECTIONS:
        if pat.match(cleaned):
            return wid, kind, cleaned
    if _GENERIC_SECTION_RE.match(cleaned) and not cleaned.lower().startswith("extra "):
        slug = re.sub(r"[^a-z0-9]+", "-", cleaned.lower()).strip("-")[:32] or "other"
        return slug, "other", cleaned
    return None


def parse_usage_text(
    text: str,
    *,
    account: str = "",
    now: datetime.datetime | None = None,
    source: str = "live",
) -> UsageSnapshot:
    """Parse raw text from gemini.google.com/usage into a normalized UsageSnapshot."""
    ref = now if now is not None else datetime.datetime.now().astimezone()
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]

    plan = ""
    extra_usage = ""
    windows: list[UsageWindow] = []

    # Plan badge usually appears right after "Usage limits"
    for idx, line in enumerate(lines[:6]):
        if _PLAN_BADGE_RE.match(line):
            plan = line.upper()
            break
        if line.lower() == "usage limits" and idx + 1 < len(lines) and _PLAN_BADGE_RE.match(lines[idx + 1]):
            plan = lines[idx + 1].upper()
            break

    # Extra usage setting (e.g. "Extra usage\nOff")
    for idx, line in enumerate(lines):
        if line.lower() == "extra usage" and idx + 1 < len(lines):
            nxt = lines[idx + 1]
            if nxt.lower() not in _IGNORE_LINES and len(nxt) <= 40:
                extra_usage = nxt
            break

    cur: dict[str, Any] | None = None

    def _flush() -> None:
        nonlocal cur
        if cur is not None and (cur["used_percent"] is not None or cur["resets_text"]):
            windows.append(UsageWindow(
                id=cur["id"],
                kind=cur["kind"],
                label=cur["label"],
                used_percent=cur["used_percent"],
                resets_at=cur["resets_at"],
                resets_text=cur["resets_text"],
            ))
        cur = None

    for line in lines:
        low = line.lower()
        if low in _IGNORE_LINES:
            continue
        if _STOP_SECTION_RE.match(line):
            _flush()
            continue

        sec = _classify_section(line)
        if sec is not None:
            _flush()
            wid, kind, label = sec
            cur = {"id": wid, "kind": kind, "label": label, "used_percent": None, "resets_at": None, "resets_text": ""}
            continue

        if cur is None:
            continue

        if cur["used_percent"] is None:
            if (m := _PCT_USED_RE.search(line)):
                cur["used_percent"] = max(0.0, min(100.0, float(m.group(1))))
                continue
            if (m := _PCT_REMAINING_RE.search(line)):
                cur["used_percent"] = max(0.0, min(100.0, round(100.0 - float(m.group(1)), 2)))
                continue
            if (m := _PCT_BARE_RE.match(line)):
                cur["used_percent"] = max(0.0, min(100.0, float(m.group(1))))
                continue

        if not cur["resets_text"] and _RESET_LINE_RE.match(line):
            cur["resets_text"] = line
            cur["resets_at"] = parse_reset_time(line, now=ref)

    _flush()

    return UsageSnapshot(
        account=account.strip(),
        plan=plan,
        fetched_at=_utc_iso(ref),
        windows=tuple(windows),
        extra_usage=extra_usage,
        raw_text=(text or "").strip(),
        source=source,
    )


def _resolve_ctx(acct: accounts.AccountContext | str | None) -> accounts.AccountContext | None:
    return accounts.resolve_account(acct) if acct is not None else None


def _cache_path(ctx: accounts.AccountContext | None) -> Any:
    return ctx.usage_cache if ctx is not None else config.USAGE_CACHE


def _read_cache(
    *,
    max_age: float | None = None,
    acct: accounts.AccountContext | str | None = None,
) -> UsageSnapshot | None:
    ctx = _resolve_ctx(acct)
    data = config.read_json(_cache_path(ctx), None)
    if not isinstance(data, dict) or not data.get("fetched_at"):
        return None
    if max_age is not None:
        if max_age <= 0:
            return None
        ts = float(data.get("fetched_ts") or 0.0)
        if ts <= 0 or (time.time() - ts) > max_age:
            return None
    snap = UsageSnapshot.from_dict(data, source="cache")
    if ctx is not None and not snap.account_id:
        snap = dataclasses.replace(snap, account_id=ctx.id)
    return snap


def _write_cache(snap: UsageSnapshot, *, acct: accounts.AccountContext | str | None = None) -> None:
    ctx = _resolve_ctx(acct)
    payload = snap.to_dict()
    payload["fetched_ts"] = time.time()
    try:
        config.write_json(_cache_path(ctx), payload, fsync=False)
    except OSError:
        pass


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


def _account_last_used_ts(ctx: accounts.AccountContext | None) -> float:
    aid = ctx.id if ctx is not None else accounts.PRIMARY_ACCOUNT_ID
    data = config.read_json(config.CACHE_DIR / "account-pool.json", None)
    if not isinstance(data, dict):
        return 0.0
    last_used = data.get("last_used")
    if not isinstance(last_used, dict):
        return 0.0
    try:
        return float(last_used.get(aid) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _needs_smart_launch(
    stale: UsageSnapshot | None,
    *,
    ctx: accounts.AccountContext | None,
    now: float | None = None,
) -> bool:
    """Return True when a stopped browser should be launched to scrape fresh usage."""
    if stale is None:
        return True
    cur_now = time.time() if now is None else float(now)
    for win in stale.windows:
        if (win.used_percent or 0.0) > 0.0:
            reset_ts = _parse_iso_ts(win.resets_at)
            if reset_ts is not None and reset_ts <= cur_now:
                return True
    fetched_ts = _parse_iso_ts(stale.fetched_at)
    if fetched_ts is not None and _account_last_used_ts(ctx) > fetched_ts:
        return True
    return False


def fetch_usage(
    *,
    force_refresh: bool = False,
    timeout: float = 20.0,
    ensure_running: bool = False,
    allow_stale: bool = False,
    smart_launch: bool = False,
    acct: accounts.AccountContext | str | None = None,
) -> UsageSnapshot:
    """Read Gemini usage limits from https://gemini.google.com/usage using a temporary CDP tab."""
    ctx = _resolve_ctx(acct)
    ttl = usage_cache_ttl()
    read_c = (lambda ma: _read_cache(max_age=ma, acct=ctx)) if ctx is not None else (lambda ma: _read_cache(max_age=ma))
    if not force_refresh and ttl > 0:
        cached = read_c(ttl)
        if cached is not None:
            return cached

    fetch_lock = _fetch_lock_for(ctx.id if ctx is not None else "")
    lock_file = ctx.lock_path("usage-fetch.lock") if ctx is not None else (config.CACHE_DIR / "usage-fetch.lock")
    with fetch_lock:
        # Re-check cache in case another caller just refreshed it.
        if not force_refresh and ttl > 0:
            cached = read_c(ttl)
            if cached is not None:
                return cached

        if ctx is not None:
            ctx.cache_dir.mkdir(parents=True, exist_ok=True)
        with config.file_lock(lock_file):
            if not force_refresh and ttl > 0:
                cached = read_c(ttl)
                if cached is not None:
                    return cached

            is_up = chrome.cdp_up(acct=ctx) if ctx is not None else chrome.cdp_up()
            if not is_up:
                stale = read_c(None)
                should_launch = ensure_running or (smart_launch and _needs_smart_launch(stale, ctx=ctx))
                if should_launch:
                    try:
                        if ctx is not None:
                            chrome.ensure_browser(acct=ctx)
                        else:
                            chrome.ensure_browser()
                    except Exception:
                        if allow_stale and not force_refresh and stale is not None:
                            return dataclasses.replace(stale, source="stale")
                        raise
                elif allow_stale and not force_refresh:
                    if stale is not None:
                        return dataclasses.replace(stale, source="stale")
                    raise UsageError(
                        "Bridge browser is not running and no cached usage snapshot exists yet. "
                        "Start it with `agy-gemini browser open` or send a prompt first."
                    )
                else:
                    raise UsageError(
                        "Bridge browser is not running. Start it with `agy-gemini browser open` or send a prompt first."
                    )

            verifying = chrome.verification_active(acct=ctx) if ctx is not None else chrome.verification_active()
            if verifying:
                if allow_stale and not force_refresh:
                    stale = read_c(None)
                    if stale is not None:
                        return dataclasses.replace(stale, source="stale")
                raise UsageError(
                    "Google browser verification is active in Chrome. Complete verification and retry."
                )

            if not force_refresh:
                if ctx is not None:
                    chrome.pace_new_tab(acct=ctx)
                else:
                    chrome.pace_new_tab()
            else:
                if ctx is not None:
                    chrome.mark_new_tab_opened(acct=ctx)
                else:
                    chrome.mark_new_tab_opened()

            port = ctx.cdp_port if ctx is not None else config.cdp_port()
            usage_url = chrome.with_ui_lang(USAGE_URL)
            try:
                tid, _ = cdp.create_tab(port, usage_url, timeout=min(timeout, 20.0))
            except cdp.CDPError as exc:
                raise UsageError(f"Could not open {usage_url} in the bridge browser: {exc}") from exc

            br = chrome.Browser(session="agyg-usage", acct=ctx) if ctx is not None else chrome.Browser(session="agyg-usage")
            if not br.attach_target(tid):
                if ctx is not None:
                    chrome.close_cdp_target(tid, port, acct=ctx)
                else:
                    chrome.close_cdp_target(tid, port)
                raise UsageError("Could not attach to the temporary usage tab over CDP.")

            try:
                deadline = time.monotonic() + max(5.0, float(timeout))
                result: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    raw = br.eval_js(_EXTRACT_USAGE_JS)
                    if isinstance(raw, dict):
                        result = raw
                        if chrome.is_verification_url(str(result.get("url") or "")):
                            if allow_stale and not force_refresh:
                                stale = read_c(None)
                                if stale is not None:
                                    return dataclasses.replace(stale, source="stale")
                            raise UsageError(
                                "Google browser verification is active in Chrome. Complete verification and retry."
                            )
                        if result.get("signedOut"):
                            raise UsageError(
                                "No Google account is signed in to the bridge browser. "
                                "Run `agy-gemini browser open` and sign in at gemini.google.com."
                            )
                        main_text = str(result.get("mainText") or "")
                        if "%" in main_text or "resets" in main_text.lower():
                            break
                    time.sleep(0.35)

                main_text = str(result.get("mainText") or "").strip()
                if not main_text:
                    raise UsageError("Gemini usage page did not render any content before timing out.")

                acct_raw = str(result.get("accountRaw") or "")
                m_email = _EMAIL_RE.search(acct_raw)
                account = m_email.group(0) if m_email else (ctx.email if ctx is not None else "")
                snap = parse_usage_text(main_text, account=account, source="live")
                if ctx is not None:
                    snap = dataclasses.replace(snap, account_id=ctx.id)
                if snap.windows:
                    if ctx is not None:
                        _write_cache(snap, acct=ctx)
                    else:
                        _write_cache(snap)
                return snap
            finally:
                br.close(close_target=True)


def fetch_all_usage(
    *,
    force_refresh: bool = False,
    timeout: float = 20.0,
    ensure_running: bool = False,
    allow_stale: bool = True,
    smart_launch: bool = False,
    enabled_only: bool = True,
) -> list[tuple[accounts.AccountContext, UsageSnapshot | None, str | None]]:
    """Fetch usage snapshots across all configured accounts (in parallel when > 1)."""
    accts = accounts.list_accounts(enabled_only=enabled_only)
    if not accts:
        return []

    def _one(ctx: accounts.AccountContext) -> tuple[accounts.AccountContext, UsageSnapshot | None, str | None]:
        try:
            snap = fetch_usage(
                force_refresh=force_refresh,
                timeout=timeout,
                ensure_running=ensure_running,
                allow_stale=allow_stale,
                smart_launch=smart_launch,
                acct=ctx,
            )
            return ctx, snap, None
        except Exception as exc:
            return ctx, None, str(exc)

    if len(accts) == 1:
        return [_one(accts[0])]

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(accts))) as pool:
        futs = [pool.submit(_one, ctx) for ctx in accts]
        return [fut.result() for fut in futs]


def refresh_usage_if_stale(
    *,
    min_age: float | None = None,
    timeout: float = 12.0,
    acct: accounts.AccountContext | str | None = None,
) -> bool:
    """Best-effort cache refresh while the bridge browser is already running.

    Only runs when usage tracking has been opted into (a cache file already exists
    or AGY_GEMINI_USAGE_PROVIDER_ID is configured), never launches Chrome, and never raises.
    """
    ctx = _resolve_ctx(acct)
    cache_file = _cache_path(ctx)
    if not (cache_file.exists() or usage_provider_id()):
        return False
    is_up = chrome.cdp_up(acct=ctx) if ctx is not None else chrome.cdp_up()
    verifying = chrome.verification_active(acct=ctx) if ctx is not None else chrome.verification_active()
    cooldown = chrome.new_tab_cooldown_remaining(acct=ctx) if ctx is not None else chrome.new_tab_cooldown_remaining()
    if not is_up or verifying or cooldown > 0:
        return False
    ttl = (
        max(DEFAULT_USAGE_BACKGROUND_MIN_AGE, usage_cache_ttl())
        if min_age is None
        else max(0.0, float(min_age))
    )
    cached = _read_cache(max_age=ttl, acct=ctx) if ctx is not None else _read_cache(max_age=ttl)
    if ttl > 0 and cached is not None:
        return False
    try:
        if ctx is not None:
            fetch_usage(force_refresh=True, timeout=timeout, ensure_running=False, acct=ctx)
        else:
            fetch_usage(force_refresh=True, timeout=timeout, ensure_running=False)
        return True
    except Exception:
        return False


def _fmt_pct(pct: float | None) -> str:
    if pct is None:
        return "—"
    return f"{int(pct)}%" if float(pct).is_integer() else f"{pct:.1f}%"


def _fmt_rem(pct: float | None) -> str:
    if pct is None:
        return "—"
    rem = max(0.0, 100.0 - float(pct))
    return f"{int(rem)}%" if rem.is_integer() else f"{rem:.1f}%"


def format_markdown(snap: UsageSnapshot) -> str:
    """Format UsageSnapshot as concise Markdown for ACP `/usage`."""
    header = "### Gemini Usage Limits"
    meta_parts: list[str] = []
    if snap.plan:
        meta_parts.append(f"**Plan:** {snap.plan}")
    if snap.account:
        meta_parts.append(f"**Account:** `{snap.account}`")
    if snap.extra_usage:
        meta_parts.append(f"**Extra usage:** {snap.extra_usage}")

    lines = [header]
    if meta_parts:
        lines.append(" · ".join(meta_parts))
    lines.append("")

    if snap.windows:
        lines.append("| Window | Used | Remaining | Reset |")
        lines.append("| --- | ---: | ---: | --- |")
        for w in snap.windows:
            reset_col = w.resets_text or (w.resets_at or "—")
            lines.append(f"| {w.label} | {_fmt_pct(w.used_percent)} | {_fmt_rem(w.used_percent)} | {reset_col} |")
    else:
        lines.append("_Could not parse individual usage windows from Gemini. Raw page text:_")
        lines.append("")
        lines.append("```")
        lines.append((snap.raw_text or "(empty)")[:800])
        lines.append("```")

    freshness = (
        "cached — bridge browser idle"
        if snap.source == "stale"
        else ("cached" if snap.source == "cache" else "live")
    )
    lines.append("")
    lines.append(f"_Fetched {snap.fetched_at} ({freshness}). Run `/usage refresh` to force a live check._")
    return "\n".join(lines)


def format_text(snap: UsageSnapshot) -> str:
    """Format UsageSnapshot as plain text for CLI output."""
    title = "Gemini Usage Limits"
    if snap.plan:
        title += f" ({snap.plan})"
    lines = [title]
    if snap.account:
        lines.append(f"Account:     {snap.account}")
    if snap.extra_usage:
        lines.append(f"Extra usage: {snap.extra_usage}")
    if snap.windows:
        for w in snap.windows:
            reset = f"  ({w.resets_text})" if w.resets_text else (f"  (resets {w.resets_at})" if w.resets_at else "")
            lines.append(f"  {w.label:<16} {_fmt_pct(w.used_percent):>5} used  ({_fmt_rem(w.used_percent)} remaining){reset}")
    else:
        lines.append("  (No structured usage windows parsed)")
    lines.append(f"Fetched:     {snap.fetched_at} ({snap.source})")
    return "\n".join(lines)


def _t3_account_entry(
    snap: UsageSnapshot,
    *,
    pid: str,
    acct_ctx: accounts.AccountContext | None = None,
    multi: bool = False,
) -> dict[str, Any] | None:
    windows_out: list[dict[str, Any]] = []
    for w in snap.windows:
        if w.used_percent is None:
            continue
        entry: dict[str, Any] = {
            "id": w.id,
            "kind": w.kind if w.kind in ("session", "weekly", "monthly", "other") else "other",
            "label": w.label,
            "usedPercent": round(float(w.used_percent), 2),
        }
        if w.resets_at:
            entry["resetsAt"] = w.resets_at
        windows_out.append(entry)
    if not windows_out:
        return None
    acct_id = (
        snap.account
        or (acct_ctx.email if acct_ctx is not None else "")
        or (acct_ctx.id if acct_ctx is not None else "")
        or snap.account_id
        or "primary"
    )
    if multi:
        tag = acct_ctx.id if acct_ctx is not None else (snap.account_id or acct_id)
        label = f"Gemini Web ({tag} · {snap.plan})" if snap.plan else f"Gemini Web ({tag})"
    else:
        label = f"Gemini Web ({snap.plan})" if snap.plan else "Gemini Web (AGY-Gemini)"
    acct_entry: dict[str, Any] = {
        "id": acct_id,
        "label": label,
        "windows": windows_out,
    }
    if pid:
        acct_entry["providerInstanceId"] = pid
    return acct_entry


def to_t3_quota_payload(
    snap: UsageSnapshot,
    *,
    provider_instance_id: str | None = None,
) -> dict[str, Any]:
    """Convert UsageSnapshot into T3 Code's HTTP quota source JSON schema (version 1)."""
    pid = (provider_instance_id if provider_instance_id is not None else usage_provider_id()).strip()
    entry = _t3_account_entry(snap, pid=pid, multi=False)
    return {
        "version": 1,
        "accounts": [entry] if entry is not None else [],
    }


def to_t3_quota_payload_multi(
    results: Sequence[tuple[accounts.AccountContext, UsageSnapshot | None, str | None]],
    *,
    provider_instance_id: str | None = None,
) -> dict[str, Any]:
    """Convert multi-account usage results into T3 Code's HTTP quota schema v1 (`accounts: [...]`)."""
    pid = (provider_instance_id if provider_instance_id is not None else usage_provider_id()).strip()
    multi = len(results) > 1
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for ctx, snap, _err in results:
        if snap is None:
            continue
        entry = _t3_account_entry(snap, pid=pid, acct_ctx=ctx, multi=multi)
        if entry is None:
            continue
        if entry["id"] in seen_ids:
            entry["id"] = f"{entry['id']}#{ctx.id}"
        seen_ids.add(entry["id"])
        out.append(entry)
    return {"version": 1, "accounts": out}


def format_markdown_multi(
    results: Sequence[tuple[accounts.AccountContext, UsageSnapshot | None, str | None]],
) -> str:
    """Format multi-account usage snapshots as concise Markdown for ACP `/usage`."""
    if len(results) == 1 and results[0][1] is not None:
        return format_markdown(results[0][1])
    blocks: list[str] = ["### Gemini Usage Limits (All Accounts)"]
    for ctx, snap, err in results:
        heading = f"#### `{ctx.id}`" + (f" ({ctx.email})" if ctx.email else "")
        blocks.append("")
        blocks.append(heading)
        if snap is None:
            blocks.append(f"_Unavailable: {err or 'no cached snapshot'}_")
            continue
        meta: list[str] = []
        if snap.plan:
            meta.append(f"**Plan:** {snap.plan}")
        if snap.account and snap.account.lower() != ctx.email.lower():
            meta.append(f"**Account:** `{snap.account}`")
        if snap.extra_usage:
            meta.append(f"**Extra usage:** {snap.extra_usage}")
        if meta:
            blocks.append(" · ".join(meta))
        if snap.windows:
            blocks.append("| Window | Used | Remaining | Reset |")
            blocks.append("| --- | ---: | ---: | --- |")
            for w in snap.windows:
                reset_col = w.resets_text or (w.resets_at or "—")
                blocks.append(f"| {w.label} | {_fmt_pct(w.used_percent)} | {_fmt_rem(w.used_percent)} | {reset_col} |")
        else:
            blocks.append("_(No structured usage windows parsed)_")
        freshness = (
            "cached — browser idle"
            if snap.source == "stale"
            else ("cached" if snap.source == "cache" else "live")
        )
        blocks.append(f"_Fetched {snap.fetched_at} ({freshness})._")
    blocks.append("")
    blocks.append("_Run `/usage refresh` to force a live check, or `/usage <account>` for one account._")
    return "\n".join(blocks)


def format_text_multi(
    results: Sequence[tuple[accounts.AccountContext, UsageSnapshot | None, str | None]],
) -> str:
    """Format multi-account usage snapshots as plain text for CLI output."""
    if len(results) == 1 and results[0][1] is not None:
        return format_text(results[0][1])
    sections: list[str] = []
    for ctx, snap, err in results:
        tag = f"[{ctx.id}]" + (f" {ctx.email}" if ctx.email else "")
        if snap is None:
            sections.append(f"{tag}\n  Unavailable: {err or 'no cached snapshot'}")
        else:
            sections.append(f"{tag}\n" + format_text(snap))
    return "\n\n".join(sections)
