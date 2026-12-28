"""Account/mode catalog cache, quota marking, and live account probing."""

from __future__ import annotations

import re
import time
from collections.abc import Callable

from agy_gemini.browser import chrome, gemini_dom, launcher, tab_pool
from agy_gemini.core import accounts, config

_TASK_TOGGLE_WAIT = 6
_ACCOUNT_LABEL_JS = '[...document.querySelectorAll("a[aria-label^=\\"Google Account\\"]")].map(a=>a.getAttribute("aria-label")).join(" ")'
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")


def account_info(account: str) -> dict:
    info = config.account_cache_data().get((account or "default").lower())
    return info if isinstance(info, dict) else {}


def update_account_info(account: str, **values) -> None:
    try:
        with config.file_lock(config.ACCOUNT_CACHE.with_suffix(".lock")):
            data = config.account_cache_data()
            key = (account or "default").lower()
            entry = data.get(key) if isinstance(data.get(key), dict) else {}
            entry.update(values)
            data[key] = entry
            config.write_json(config.ACCOUNT_CACHE, data)
    except OSError:
        pass


def remember_picker_catalog(account: str, catalog: list[dict]) -> None:
    try:
        with config.file_lock(config.ACCOUNT_CACHE.with_suffix(".lock")):
            data = config.account_cache_data()
            key = (account or "default").lower()
            acct_entry = data.get(key) if isinstance(data.get(key), dict) else {}
            prev_raw = acct_entry.get("modes_catalog") if isinstance(acct_entry.get("modes_catalog"), list) else []
            previous = {
                gemini_dom._norm_label(entry["label"]): entry
                for entry in prev_raw if isinstance(entry, dict) and entry.get("label")
            }
            for entry in catalog:
                prior = previous.get(gemini_dom._norm_label(entry.get("label") or ""))
                if (
                    prior and not prior.get("locked") and entry.get("locked") and entry.get("disabled")
                    and not config.mode_is_plan_locked(entry) and not config.mode_quota_message(entry)
                ):
                    entry["quota_message"] = str(entry.get("sublabel") or "").strip() or "Gemini usage limit reached."
                if prior and config.mode_quota_message(entry) and prior.get("model_name"):
                    entry.update(id=prior["id"], model_name=prior["model_name"], display_name=prior["display_name"])
            acct_entry.update(modes_catalog=catalog, modes_checked=int(time.time()))
            data[key] = acct_entry
            config.write_json(config.ACCOUNT_CACHE, data)
    except OSError:
        pass


def _catalog_entry_matches(entry: dict, key_norm: str) -> bool:
    norm_entry = config._normalize_catalog_entry(entry)
    candidates = {
        config._norm_mode_key(entry.get("id") or ""),
        config._norm_mode_key(entry.get("model_name") or ""),
        config._norm_mode_key(entry.get("label") or ""),
    }
    if norm_entry:
        candidates.update({
            config._norm_mode_key(norm_entry.get("id") or ""),
            config._norm_mode_key(norm_entry.get("legacy_id") or ""),
        })
    return key_norm in candidates


def _resolve_cache_acct_key(data: dict, account: str) -> str:
    acct_key = (account or "").strip().lower()
    if acct_key and isinstance(data.get(acct_key), dict):
        return acct_key
    if isinstance(data.get("default"), dict):
        return "default"
    candidates = [k for k, v in data.items() if isinstance(v, dict) and isinstance(v.get("modes_catalog"), list)]
    return candidates[0] if len(candidates) == 1 else ""


def mark_mode_quota_limited(account: str, model: str, message: str) -> None:
    key_norm = config._norm_mode_key(config.normalize_model_id(model, account) or model)
    msg = str(message or "").strip() or "Gemini usage limit reached."
    if not key_norm:
        return
    try:
        with config.file_lock(config.ACCOUNT_CACHE.with_suffix(".lock")):
            data = config.account_cache_data()
            acct_key = _resolve_cache_acct_key(data, account)
            if not acct_key:
                return
            acct_entry = data[acct_key]
            updated = False
            for cat_key in ("modes_catalog", "task_modes_catalog"):
                catalog = acct_entry.get(cat_key)
                if not isinstance(catalog, list):
                    continue
                for entry in catalog:
                    if isinstance(entry, dict) and _catalog_entry_matches(entry, key_norm):
                        entry["locked"] = True
                        entry["quota_message"] = msg
                        updated = True
                        break
            if updated:
                acct_entry["modes_checked"] = int(time.time())
                config.write_json(config.ACCOUNT_CACHE, data)
    except OSError:
        pass


def clear_mode_quota_limited(account: str, model: str) -> None:
    """Clear a stale temporary quota lock for ``model`` when it is confirmed unlocked."""
    key_norm = config._norm_mode_key(config.normalize_model_id(model, account) or model)
    if not key_norm:
        return
    try:
        with config.file_lock(config.ACCOUNT_CACHE.with_suffix(".lock")):
            data = config.account_cache_data()
            acct_key = _resolve_cache_acct_key(data, account)
            if not acct_key:
                return
            acct_entry = data[acct_key]
            updated = False
            for cat_key in ("modes_catalog", "task_modes_catalog"):
                catalog = acct_entry.get(cat_key)
                if not isinstance(catalog, list):
                    continue
                for entry in catalog:
                    if not isinstance(entry, dict) or not _catalog_entry_matches(entry, key_norm):
                        continue
                    if entry.get("quota_message") or (entry.get("locked") and not config.mode_is_plan_locked(entry)):
                        entry["locked"] = False
                        entry.pop("quota_message", None)
                        updated = True
                        break
            if updated:
                acct_entry["modes_checked"] = int(time.time())
                config.write_json(config.ACCOUNT_CACHE, data)
    except OSError:
        pass


def task_mode_known(account: str) -> bool | None:
    v = account_info(account).get("task_mode")
    return v if isinstance(v, bool) else None


def remember_plan(account: str, paid: bool) -> None:
    update_account_info(account, plan="paid" if paid else "free", plan_checked=int(time.time()))


def detect_signed_in_account(*, acct: accounts.AccountContext | str | None = None) -> str | None:
    """Return the signed-in Google email on an open Gemini tab, ``""`` if signed out, or ``None`` if unknown."""
    ctx = accounts.resolve_account(acct) if acct is not None else None
    pages = launcher.cdp_pages(acct=ctx) if ctx is not None else launcher.cdp_pages()
    gem_tab = next((p for p in pages if "gemini.google.com" in str(p.get("url") or "")), None)
    if not gem_tab or not gem_tab.get("id"):
        return None
    br = chrome.Browser(session="agyg-account-check", acct=ctx) if ctx is not None else chrome.Browser(session="agyg-account-check")
    if not br.attach_target(str(gem_tab["id"])):
        return None
    js = f'location.hostname === "accounts.google.com" ? "__SIGNIN__" : {_ACCOUNT_LABEL_JS}'
    try:
        for attempt in range(3):
            shown = br.eval_js(js) or ""
            if shown == "__SIGNIN__":
                return ""
            if (m := _EMAIL_RE.search(str(shown))):
                return m.group(0)
            if attempt < 2:
                time.sleep(0.5)
        return "" if br.eval_js(gemini_dom.SIGNED_OUT_JS) else None
    finally:
        br.close(close_target=False)


def _check_account_on_tab(br: chrome.Browser, account: str) -> str:
    shown = ""
    for i in range(10):
        if (shown := str(br.eval_js(_ACCOUNT_LABEL_JS) or "")):
            break
        if i >= 2 and br.eval_js(gemini_dom.SIGNED_OUT_JS):
            raise RuntimeError(
                "No Google account is signed in to the bridge browser. "
                "Run `agy-gemini browser open`, sign in at gemini.google.com, then try again."
            )
        time.sleep(1.0)
    m = _EMAIL_RE.search(shown)
    shown_email = m.group(0) if m else shown.strip()
    if not account:
        return shown_email
    if account.lower() not in shown.lower():
        if shown_email:
            raise RuntimeError(
                f"The bridge browser is signed in as {shown_email}, but AGY-Gemini is set to use {account} (AGY_GEMINI_ACCOUNT). "
                f"To use {shown_email}, run: agy-gemini account use {shown_email}  To keep {account}, run `agy-gemini browser open` and sign it in again."
            )
        raise RuntimeError(
            f"Couldn't see which Google account Gemini opened (expected {account}). "
            "Run `agy-gemini browser open` and check that it's signed in."
        )
    return shown_email or account


def _probe_account(
    account: str | None,
    connector: str | None,
    *,
    acct: accounts.AccountContext | str | None = None,
) -> dict:
    ctx = accounts.resolve_account(acct) if acct is not None else None
    acct_email = (
        (ctx.email if ctx is not None else config.setting("AGY_GEMINI_ACCOUNT").strip())
        if account is None
        else account
    )
    conn = connector or (
        ctx.effective_connector()
        if ctx is not None
        else (config.setting("AGY_GEMINI_CONNECTOR", config.DEFAULT_CONNECTOR).strip() or config.DEFAULT_CONNECTOR)
    )
    if ctx is not None:
        launcher.ensure_browser(acct=ctx)
        br = chrome.Browser(session="agyg-probe", acct=ctx)
    else:
        launcher.ensure_browser()
        br = chrome.Browser(session="agyg-probe")
    br.open_url(tab_pool.gemini_chat_url(acct_email))
    try:
        br.wait_fn(gemini_dom.EDITOR_READY_JS, 30_000, label="editor_ready")
        try:
            br.wait_fn('document.readyState === "complete"', 10_000)
        except RuntimeError:
            pass
        shown_account = _check_account_on_tab(br, acct_email)
        url = br.get_url()
        m_prefix = re.match(r"(https://[^/]+/u/\d+)", url) or re.match(r"(https://[^/]+)", url)
        catalog = gemini_dom.read_picker_modes(br)
        acct_key = shown_account or acct_email or (ctx.account_key if ctx is not None else "")
        if catalog:
            remember_picker_catalog(acct_key, catalog)
        modes = {e["id"]: not e["locked"] or bool(config.mode_quota_message(e)) for e in catalog} or {"auto": True}

        thinking_levels = gemini_dom.read_picker_thinking_levels(br)
        if not thinking_levels:
            first_non_auto = next((e for e in catalog if e["id"] != "auto" and not e.get("locked")), None)
            if first_non_auto:
                btn = br.try_ref(gemini_dom._PICKER_BTN_RE, tries=4, delay=0.5)
                if btn:
                    br.click_ref(btn)
                    try:
                        br.wait_fn("!!document.querySelector('[role=\"menuitemradio\"]')", 2500)
                    except RuntimeError:
                        time.sleep(0.25)
                    try:
                        br.click_text(str(first_non_auto["label"]))
                        time.sleep(0.3)
                        thinking_levels = gemini_dom.read_picker_thinking_levels(br)
                    except RuntimeError:
                        br.press_key("Escape")
        if thinking_levels:
            update_account_info(acct_key, thinking_levels=thinking_levels)

        task_btn = br.try_ref(gemini_dom._TASK_BTN_RE, tries=_TASK_TOGGLE_WAIT, delay=1.0)
        task_mode = bool(task_btn)
        update_account_info(acct_key, task_mode=task_mode)
        task_mode_ids: list[str] = []
        if task_btn:
            try:
                br.click_ref(task_btn)
                br.wait_fn(gemini_dom._TASK_SELECTED_JS, 8000, label="task_mode_selected")
                task_catalog = gemini_dom.read_picker_modes(br)
                task_mode_ids = [str(e["id"]) for e in task_catalog if str(e.get("id") or "") != "auto"]
                if task_catalog:
                    update_account_info(acct_key, task_mode_ids=task_mode_ids, task_modes_catalog=task_catalog)
            except Exception:
                pass

        has_connector = False
        if (box := br.try_ref(gemini_dom._PROMPT_BOX_RE, tries=3, delay=0.5)):
            conn_ref, _ = gemini_dom._type_connector(br, box, conn, tries=8, delay=0.5)
            has_connector = bool(conn_ref)
            for cmd in (("press", "Escape"), ("click", box), ("press", "Control+a"), ("press", "Backspace")):
                br.run(*cmd, check=False)

        return {
            "account": shown_account,
            "modes": modes,
            "models": [m for m in catalog if modes[m["id"]]],
            "locked_models": [m for m in catalog if not modes[m["id"]]],
            "task_mode": task_mode,
            "task_mode_ids": task_mode_ids,
            "thinking_levels": thinking_levels,
            "connector": has_connector,
            "url_prefix": m_prefix.group(1) if m_prefix else "https://gemini.google.com",
        }
    finally:
        br.close(close_target=True)


def probe_account(
    account: str | None = None,
    connector: str | None = None,
    *,
    on_finish: Callable[[], None] | None = None,
    acct: accounts.AccountContext | str | None = None,
) -> dict:
    """Probe the live Gemini account catalog, thinking levels, task mode, and connector availability."""
    ctx = accounts.resolve_account(acct) if acct is not None else None
    probe_lock = ctx.lock_path("browser-probe.lock") if ctx is not None else (config.CACHE_DIR / "browser-probe.lock")
    try:
        with config.file_lock(probe_lock):
            if ctx is not None:
                return _probe_account(account, connector, acct=ctx)
            return _probe_account(account, connector)
    finally:
        if on_finish is not None:
            on_finish()
        elif ctx is not None:
            tab_pool.prune_idle_tabs(acct=ctx)
        else:
            tab_pool.prune_idle_tabs()
