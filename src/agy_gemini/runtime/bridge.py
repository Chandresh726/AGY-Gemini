"""agy-gemini bridge: send a project question/task to the Gemini web app over CDP and collect the answer."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from agy_gemini.browser import chrome
from agy_gemini.browser.chrome import (
    Browser, EDITOR_READY_JS as _EDITOR_READY_JS, WARM_SESSION,
    claim_warm_tab, ensure_browser, gemini_chat_url, prewarm_tab, release_warm_tab,
)
from agy_gemini.browser.gemini_ui import (
    _CLICK_SEND_JS,
    _GOOGLE_VERIFICATION_URL,
    _MAX_PASTE_BYTES,
    _PICKER_BTN_RE,
    _PROMPT_BOX_RE,
    _READ_PICKER_MODES_JS,
    _READ_THINKING_LEVELS_JS,
    _TASK_BTN_RE,
    _TASK_SELECTED_JS,
    _THINKING_LEVEL_MENU_RE,
    _accepted,
    _detect_upgrade_modal,
    _dismiss_upgrade_modal,
    _find_connector_item,  # noqa: F401
    _is_google_verification_url,
    _mode_matches,
    _norm_label,
    _paste_prompt,
    _prompt_still_in_composer,
    _read_picker_mode,
    _submit_state,
    _submit_state_js,
    _type_connector,
    _visible_dialog,
    _wait_for_upload_ready,
    extract_limit_message,
    parse_picker_modes,
    parse_thinking_levels,
    read_picker_modes,
    read_picker_thinking_levels,
)
from agy_gemini.core import config
from agy_gemini.core import winplat
from agy_gemini.core.winplat import utf8_stdio
from agy_gemini.mcp import client_proxy
from agy_gemini.runtime import chats, inbox, runner

MODELS = config.MODEL_PICKER_LABELS
_SUBMIT_STATE_JS = _submit_state_js()


class BridgeError(RuntimeError):
    exit_code = 1


class PlanError(BridgeError):
    exit_code = 5


class ConnectorError(BridgeError):
    exit_code = 6


class UsageLimitError(BridgeError):
    exit_code = runner.USAGE_LIMIT_EXIT


class ServerError(BridgeError):
    exit_code = 8


class SignedOutError(BridgeError):
    exit_code = 1


class GoogleVerificationError(BridgeError):
    exit_code = runner.GOOGLE_VERIFICATION_EXIT


class OutsideSandboxError(BridgeError):
    exit_code = 2


class ChatBusyError(BridgeError):
    pass


# ---------------------------------------------------------------- settings & helpers
def account_default() -> str:
    return (os.environ.get("AGY_GEMINI_ACCOUNT") or "").strip()


def connector_name() -> str:
    return (os.environ.get("AGY_GEMINI_CONNECTOR") or config.DEFAULT_CONNECTOR).strip() or config.DEFAULT_CONNECTOR


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


PAGE_LOAD_WAIT = _env_int("AGY_GEMINI_PAGE_WAIT", 60)
TASK_TOGGLE_WAIT = _env_int("AGY_GEMINI_TASK_WAIT", 30)
TASK_TOGGLE_KNOWN_ABSENT_WAIT = 3
_norm_url = chrome.normalize_url
_REPORTABLE_STATUS_RE = re.compile(r"^(?:connecting|reconnecting)\s+to\b", re.I)
_PERMISSION_PROMPT_RE = re.compile(
    r"let gemini (?:use|share info)\b"
    r"|review actions and info you may consider sensitive.{0,120}don['\u2019]t allow\s+allow\s*$",
    re.I | re.S,
)


def _is_permission_prompt_reply(text: str) -> bool:
    return bool(_PERMISSION_PROMPT_RE.search(text or ""))


def _is_transient_setup_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "cdp wait_fn timed out" in msg or "cdp session is closed" in msg


def _browser_pid_dead() -> bool:
    if not config.BROWSER_PID.exists():
        return False
    pid = config.read_pid(config.BROWSER_PID)
    return bool(pid) and not winplat.pid_alive(pid)


def no_tools_re(name: str | None = None) -> re.Pattern:
    words = (name or connector_name()).split()
    conn = "|".join(dict.fromkeys([*(["[\\s_-]+".join(re.escape(w) for w in words)] if words else []), "mcp"]))
    return re.compile(
        r"tool calls? remaining|no (\S+ ){0,3}tool( call)?s? (are |is )?(available|accessible)"
        r"|(tool execution|tools?\b[^.]{0,80}?) (isn't|is not|aren't|are not) available"
        rf"|(can't|cannot|can not|unable to) (access|reach|use) (the )?(vm|({conn})(.?mcp)?|workspace|project|tools)"
        rf"|don't have access to (a |the )?(vm|{conn}|tools)"
        rf"|({conn})[ \t]+session[ \t]+(?:with[ \t]+server[ \t]+)?(?:terminated|expired|disconnected)\b"
        rf"|({conn})[ \t]+session\b[^.\n]{{0,40}}?(?:was|has[ \t]+been|got)[ \t]+(?:terminated|expired|closed|disconnected|lost)\b"
        rf"|terminated[ \t]+(?:this|the|your)[ \t]+(?:thread's[ \t]+|conversation's[ \t]+|chat's[ \t]+)?(?:active[ \t]+|current[ \t]+)?({conn})[ \t]+session\b",
        re.I,
    )


def log(msg: str) -> None:
    print(f"[agy-gemini {time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def _git_exclude_path(project: Path) -> Path | None:
    git_entry = project / ".git"
    if config.is_junction_or_symlink(git_entry):
        return None
    if git_entry.is_file():
        try:
            line = git_entry.read_text(encoding="utf-8", errors="replace").strip()
            if not line.lower().startswith("gitdir:"):
                return None
            gitdir = Path(line.split(":", 1)[1].strip())
            if not gitdir.is_absolute():
                gitdir = (project / gitdir).resolve()
            excl = gitdir / "info" / "exclude"
            return excl if excl.parent.is_dir() else None
        except OSError:
            return None
    if git_entry.is_dir():
        info = git_entry / "info"
        return (info / "exclude") if (not config.is_junction_or_symlink(info) and info.is_dir()) else None
    return None


def _ensure_git_exclude(project: Path) -> None:
    try:
        excl = _git_exclude_path(project)
        if excl is None:
            return
        existing = excl.read_text(encoding="utf-8", errors="replace") if excl.exists() else ""
        compactions_entry = f"/{config.STATE_FOLDER}/compactions/"
        if f"/{config.STATE_FOLDER}/questions/" not in existing:
            with open(excl, "a", encoding="utf-8", newline="\n") as f:
                f.write(
                    f"\n# agy-gemini bridge\n/{config.STATE_FOLDER}/questions/\n/{config.STATE_FOLDER}/answers/\n"
                    f"{compactions_entry}\n/{config.STATE_FOLDER}/bridge.json*\n/{config.STATE_FOLDER}/.lock\n"
                )
        elif compactions_entry not in existing:
            with open(excl, "a", encoding="utf-8", newline="\n") as f:
                prefix = "" if not existing or existing.endswith("\n") else "\n"
                f.write(f"{prefix}{compactions_entry}\n")
    except (OSError, RuntimeError):
        pass


def _turn_session(st: dict, qid: str) -> dict:
    smap = st.get("sessions")
    if isinstance(smap, dict) and isinstance(smap.get(qid), dict):
        return smap[qid]
    return st["session"] if isinstance(st.get("session"), dict) else {}


def _save_turn_session(st: dict, qid: str, sess: dict, *, update_shared: bool = True) -> None:
    smap = st.get("sessions")
    if not isinstance(smap, dict):
        smap = st["sessions"] = {}
    smap[qid] = sess
    if update_shared:
        st["session"] = sess
    inbox.prune_state(st)


def _emit_progress_delta(previous: str, current: str, *, flush: bool = False) -> tuple[str, str]:
    cur = (current or "").strip()
    if not cur:
        return previous, ""
    delta = cur[len(previous):] if (previous and cur.startswith(previous)) else (
        cur.split(previous, 1)[1] if (previous and previous in cur) else cur)
    delta = delta.lstrip()
    if not delta:
        return cur, ""
    if flush or len(delta) >= 120 or "\n\n" in delta or (delta.endswith((".", "!", "?", "\n")) and len(delta) >= 40):
        return cur, delta.strip()
    return previous, ""


def _log_progress(text: str) -> None:
    if text:
        print(f"[progress] {text.replace(chr(13) + chr(10), chr(10)).replace(chr(10), chr(92) + 'n')}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- sandbox mapping & prompt
def _project_arg(project: Path) -> str:
    shown = config.to_model_path(str(project))
    if shown is None:
        raise OutsideSandboxError(
            f"{project} is outside the folder the MCP server shares with the model ({config.sandbox_root()}), "
            "so the model can't see it. Use a folder inside it, or switch the server to full access.")
    return shown.replace("\\", "/")


def prompt_text(project: Path, qid: str, question: str, window: float, session_id: str = "") -> str:
    meta = [qid, *([f"sid: {session_id}"] if session_id else []), f"project: {_project_arg(project)}",
            *([f"window={window:g}m"] if window > 0 else []), "submit_answer"]
    return f"[{' | '.join(meta)}]\n\n{question}"


# ---------------------------------------------------------------- server health
_PUBLIC_HEALTH_CACHE = config.CACHE_DIR / "public-health.json"
_PUBLIC_HEALTH_TTL_S = 60.0


def check_mcp_server() -> None:
    if os.environ.get("AGY_GEMINI_SKIP_SERVER_CHECK") == "1":
        return
    settings = config.server_settings()
    port, public_url = settings["PORT"], settings["PUBLIC_URL"]
    if os.environ.get("AGY_GEMINI_SKIP_LOCAL_HEALTH") != "1":
        local_url = f"http://127.0.0.1:{port}/health"
        if not config.http_health_ok(local_url, timeout=3.0, use_proxy=False, expect_app="agy-gemini"):
            raise ServerError(f'No AGY-Gemini MCP server is answering at {local_url}. Start it with "agy-gemini server start".')
    if not public_url or public_url.rstrip("/") == f"http://127.0.0.1:{port}":
        return
    cached = config.read_json(_PUBLIC_HEALTH_CACHE, {})
    if isinstance(cached, dict) and cached.get("url") == public_url and (time.time() - float(cached.get("ts") or 0)) < _PUBLIC_HEALTH_TTL_S:
        return
    if not config.http_health_ok(f"{public_url}/health", timeout=4.0,
                                 use_proxy=(os.environ.get("AGY_GEMINI_STRIP_PROXY") != "1"), expect_app="agy-gemini"):
        raise ServerError(f'The server is running but {public_url} doesn\'t reach AGY-Gemini; check the tunnel ("agy-gemini tunnel status").')
    try:
        config.write_json(_PUBLIC_HEALTH_CACHE, {"url": public_url, "ts": time.time()}, fsync=False)
    except OSError:
        pass


# ---------------------------------------------------------------- Gemini page automation
def _dismiss_apps_promo(br: Browser) -> dict | None:
    dialog = _visible_dialog(br)
    if not dialog or "get quick info from your email, calendar and photos" not in dialog.get("text", "").lower():
        return dialog
    br.run("click", br.ref(r'button "Not now"'))
    log("dismissed the Google Apps promotion")
    return None


def _select_mode(br: Browser, want: str, alias: str | None = None, account: str = "", model_id: str = "",
                 *, update_cache: bool = True, mode: str | None = None) -> tuple[bool, str, bool]:
    picker_ref, snap = None, ""
    for attempt in range(10):
        snap = br.run("snapshot", "-i")
        if (m_btn := re.search(_PICKER_BTN_RE + r'[^\n]*?\bref=(e\d+)', snap)):
            picker_ref = "@" + m_btn.group(1)
            break
        if attempt < 9:
            time.sleep(1.0)
    if not picker_ref:
        raise RuntimeError(f"couldn't find {_PICKER_BTN_RE!r} on the page")
    current = _read_picker_mode(snap)
    already_selected = _mode_matches(current, want, alias)
    prior = config.cached_mode_entry(model_id or want, account, mode=mode)
    if already_selected:
        if not (prior and config.mode_quota_message(prior)):
            return True, current, False

    br.run("click", picker_ref)
    try:
        br.wait_fn("!!document.querySelector('[role=\"menuitemradio\"]')", 2500)
    except Exception:
        time.sleep(0.2)
    parsed_modes = []
    for read_try in range(2):
        try:
            raw_modes = br.eval(_READ_PICKER_MODES_JS, retry=True)
            parsed_modes = parse_picker_modes(raw_modes if isinstance(raw_modes, list) else [])
        except Exception:
            parsed_modes = []
        if parsed_modes or read_try == 1:
            break
        time.sleep(0.3)
    if parsed_modes and update_cache:
        _remember_picker_catalog(account, parsed_modes)

    want_id = (model_id or "").strip().lower()
    selected = next(
        (m for m in parsed_modes if (want_id and str(m.get("id") or "").lower() == want_id) or _norm_label(m["label"]) == _norm_label(want)),
        None,
    )
    if selected:
        quota = config.mode_quota_message(selected)
        if (not quota and prior and not prior.get("locked") and selected.get("locked")
                and selected.get("disabled") and not config.mode_is_plan_locked(selected)):
            sub = str(selected.get("sublabel") or "").strip()
            ident = {
                _norm_label(str(selected.get(k) or ""))
                for k in ("display_name", "model_name", "label")
                if selected.get(k)
            }
            quota = sub if (sub and _norm_label(sub) not in ident) else "Gemini usage limit reached."
        if quota:
            if model_id or want:
                _mark_mode_quota_limited(account, model_id or want, quota)
            br.run("press", "Escape", check=False)
            raise UsageLimitError(f"{selected['display_name']} has reached its Gemini usage limit. {quota}")
    if already_selected and selected and not selected.get("locked"):
        br.run("press", "Escape", check=False)
        return True, current, False

    want_alt = want.replace(" and ", " & ") if " and " in want else want.replace(" & ", " and ")
    item = re.search(rf'menuitemradio "(?:Selected )?(?:{re.escape(want)}|{re.escape(want_alt)})\b([^"]*)"[^\n]*?\bref=(e\d+)',
                     br.run("snapshot", "-i"), re.I)
    if item and item.group(1).split() and item.group(1).split()[-1].lower() != want.lower():
        alias = item.group(1).split()[-1]
    try:
        br.run("click", "@" + item.group(2)) if item else br.run("find", "text", want, "click")
    except RuntimeError as e:
        br.run("press", "Escape", check=False)
        if prior and not prior.get("locked") and not config.mode_is_plan_locked(selected or {}):
            banners = br.eval("(()=>{" + chrome.BANNERS_JS + "return banners;})()", retry=True)
            if isinstance(banners, list) and (limit_msg := extract_limit_message(*banners)):
                _mark_mode_quota_limited(account, model_id or want, limit_msg)
                raise UsageLimitError(f"{prior.get('display_name') or want} has reached its Gemini usage limit. {limit_msg}") from e
        return False, current, False
    try:
        br.wait_fn("!document.querySelector('[role=\"menuitemradio\"]') || !!document.querySelector('[role=\"dialog\"],[role=\"alertdialog\"]')", 2500)
    except Exception:
        time.sleep(0.2)

    for i in range(8):
        snap = br.run("snapshot", "-i")
        picked = _read_picker_mode(snap)
        if not re.search(r"\bmenuitemradio\b", snap) and picked and _mode_matches(picked, want, alias):
            return True, picked, False
        is_upgrade, not_now_ref = _detect_upgrade_modal(snap, _visible_dialog(br))
        if is_upgrade:
            _dismiss_upgrade_modal(br, not_now_ref)
            return False, _read_picker_mode(br.run("snapshot", "-i", check=False)) or current, True
        if i < 7:
            time.sleep(0.25)
    picked = _read_picker_mode(snap)
    matched = _mode_matches(picked, want, alias)
    if not matched and prior and not prior.get("locked") and not config.mode_is_plan_locked(selected or {}):
        banners = br.eval("(()=>{" + chrome.BANNERS_JS + "return banners;})()", retry=True)
        if isinstance(banners, list) and (limit_msg := extract_limit_message(*banners)):
            _mark_mode_quota_limited(account, model_id or want, limit_msg)
            raise UsageLimitError(f"{prior.get('display_name') or want} has reached its Gemini usage limit. {limit_msg}")
    return matched, picked or current, False


def _select_thought_level(br: Browser, level: str, account: str = "") -> tuple[bool, str]:
    """Select a Gemini Thinking level in Chat mode (best-effort; returns ``(ok, label)``)."""
    target = config.valid_thought_level(level, account)
    cached_levels = config.cached_thinking_levels(account)
    want_name = next((lvl["name"] for lvl in cached_levels if lvl["value"] == target), target.replace("_", " ").title())
    picker_ref = br.try_ref(_PICKER_BTN_RE, tries=6, delay=0.5)
    if not picker_ref:
        return False, ""
    br.run("click", picker_ref)
    try:
        br.wait_fn("!!document.querySelector('[role=\"menuitemradio\"]')", 2500)
    except Exception:
        time.sleep(0.2)
    try:
        snap = br.run("snapshot", "-i")
        m_tl = re.search(_THINKING_LEVEL_MENU_RE + r'[^\n]*?\bref=(e\d+)', snap, re.I)
        if not m_tl:
            return False, ""
        br.run("click", "@" + m_tl.group(1))
        try:
            br.wait_fn("!!document.querySelector('[role=\"menuitemradio\"]:not([data-mode-id])')", 2000)
        except Exception:
            time.sleep(0.25)
        raw_levels = br.eval(_READ_THINKING_LEVELS_JS)
        parsed = parse_thinking_levels(raw_levels if isinstance(raw_levels, list) else [])
        if parsed:
            _update_account_info(account, thinking_levels=parsed)
        matched_raw = None
        for raw in (raw_levels if isinstance(raw_levels, list) else []):
            if not isinstance(raw, dict):
                continue
            lbl = (raw.get("label") or (raw.get("text_lines") or [""])[0] or "").strip()
            slug = re.sub(r"[^a-z0-9]+", "_", lbl.lower()).strip("_")
            if slug == target or _norm_label(lbl) == _norm_label(want_name):
                matched_raw = (lbl or want_name, bool(raw.get("checked")))
                break
        if matched_raw and matched_raw[1]:
            return True, matched_raw[0]
        target_label = matched_raw[0] if matched_raw else want_name
        snap_tl = br.run("snapshot", "-i")
        m_opt = re.search(rf'menuitemradio "(?:Selected )?{re.escape(target_label)}\b[^"]*"[^\n]*?\bref=(e\d+)', snap_tl, re.I)
        if m_opt:
            br.run("click", "@" + m_opt.group(2) if m_opt.lastindex and m_opt.lastindex >= 2 else "@" + m_opt.group(1))
            return True, target_label
        clicked = br.eval(
            f"(()=>{{const want={json.dumps(target)};"
            "const el=[...document.querySelectorAll('[role=\"menuitemradio\"]:not([data-mode-id])')].find(e=>{"
            "const t=((e.querySelector('.label-container .label,.label')?.innerText||e.innerText||'').split(/\\n+/)[0]||'').trim();"
            "return t.toLowerCase().replace(/[^a-z0-9]+/g,'_').replace(/^_+|_+$/g,'')===want;});"
            "if(el){el.click();return true;}return false;})()"
        )
        return (bool(clicked), target_label if clicked else "")
    finally:
        br.run("press", "Escape", check=False)


def check_account(br: Browser, account: str) -> str:
    js = '[...document.querySelectorAll("a[aria-label^=\\"Google Account\\"]")].map(a=>a.getAttribute("aria-label")).join(" ")'
    shown = ""
    for i in range(10):
        if (shown := br.eval(js) or ""):
            break
        if i >= 2 and br.eval(chrome.SIGNED_OUT_JS):
            raise SignedOutError("No Google account is signed in to the bridge browser. Run `agy-gemini browser open`, sign in at gemini.google.com, then try again.")
        time.sleep(1)
    m = re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", shown)
    shown_email = m.group(0) if m else shown.strip()
    if not account:
        log("account: detected in browser (set AGY_GEMINI_ACCOUNT to pin one)")
        return shown_email
    if account.lower() not in shown.lower():
        if shown_email:
            raise RuntimeError(
                f"The bridge browser is signed in as {shown_email}, but AGY-Gemini is set to use {account} (AGY_GEMINI_ACCOUNT). "
                f"To use {shown_email}, run: agy-gemini account use {shown_email}  To keep {account}, run `agy-gemini browser open` and sign it in again.")
        raise RuntimeError(f"Couldn't see which Google account Gemini opened (expected {account}). Run `agy-gemini browser open` and check that it's signed in.")
    return shown_email or account


def detect_signed_in_account() -> str | None:
    gem_tab = next((p for p in chrome.cdp_pages() if "gemini.google.com" in str(p.get("url") or "")), None)
    if not gem_tab or not gem_tab.get("id"):
        return None
    br = Browser(session="agyg-account-check")
    br.attach_target(str(gem_tab["id"]))
    js = ('location.hostname === "accounts.google.com" ? "__SIGNIN__" : '
          '[...document.querySelectorAll("a[aria-label^=\\"Google Account\\"]")].map(a=>a.getAttribute("aria-label")).join(" ")')
    try:
        for attempt in range(3):
            try:
                shown = br.eval(js) or ""
            except Exception:
                return None
            if shown == "__SIGNIN__":
                return None
            if shown and (m := re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", str(shown))):
                return m.group(0)
            if attempt < 2:
                time.sleep(0.5)
        return None
    finally:
        br.close(close_target=False)


def _check_google_verification(url: str) -> None:
    if _is_google_verification_url(url):
        raise GoogleVerificationError(runner.GOOGLE_VERIFICATION_HINT)


_VERIFY_TITLE = "Google verification opened in Chrome — have you completed it?"
_VERIFY_MSG = (
    "Google requires verification in Chrome before continuing. "
    "Complete the check in the Chrome window that opened, then confirm below."
)
_VERIFY_RETRY_MSG = (
    "Chrome is still showing the Google verification check. "
    "Finish it in Chrome, then click Yes to continue, or click No to stop."
)
_VERIFY_CONFIRM = "Yes, verification complete"
_VERIFY_CANCEL = "No, stop"
_VERIFY_CLOSED_MSG = (
    "Chrome was closed or disconnected before Google verification could be confirmed. "
    "Retry to reopen verification in Chrome."
)


def _touch_verify_flag() -> None:
    try:
        config.write_private(config.CACHE_DIR / "verify-visible.flag", f"{time.time():.3f}\n")
    except OSError:
        pass


def _is_gemini_ready(br: Browser) -> bool:
    try:
        cur = br.run("get", "url", check=False)
        return bool(cur and not _is_google_verification_url(cur) and br.eval(_EDITOR_READY_JS) is True)
    except (RuntimeError, subprocess.SubprocessError):
        return False


def _settle_visible_tab(br: Browser, *, timeout_ms: int = 15000) -> bool:
    try:
        br.wait_fn(
            f"({_EDITOR_READY_JS}) || new RegExp({json.dumps(_GOOGLE_VERIFICATION_URL)}).test(location.href)",
            timeout_ms,
        )
    except (RuntimeError, subprocess.SubprocessError):
        return False
    return _is_gemini_ready(br)


def _is_gemini_page_url(url: str) -> bool:
    return bool(
        url
        and not _is_google_verification_url(url)
        and re.match(r"^https://gemini\.google\.com(?:/|$)", url, re.I)
    )


def _probe_open_gemini_tab(br: Browser, *, run_owner: str = "") -> bool:
    prev_target = getattr(br, "target_id", "") or ""
    try:
        pages = chrome.cdp_pages()
    except (OSError, ValueError, RuntimeError):
        return False
    if not isinstance(pages, list):
        return False
    for page in pages:
        if not isinstance(page, dict):
            continue
        tid = str(page.get("id") or "")
        if not tid or tid == prev_target or not _is_gemini_page_url(str(page.get("url") or "")):
            continue
        try:
            if br.attach_target(tid) and _is_gemini_ready(br):
                if run_owner:
                    config.register_active_tab(run_owner, tid)
                return True
        except (RuntimeError, subprocess.SubprocessError):
            continue
    if prev_target and getattr(br, "target_id", "") != prev_target:
        try:
            br.attach_target(prev_target)
        except (RuntimeError, subprocess.SubprocessError):
            pass
    return False


def _check_verification_state(
    br: Browser,
    target_url: str,
    *,
    wait_s: float = 8.0,
    allow_new_tab: bool = True,
    run_owner: str = "",
) -> str:
    """Return ``'ready'``, ``'browser_closed'``, or ``'still_verifying'``."""
    deadline = time.monotonic() + max(0.0, wait_s)
    saw_loading = False
    while True:
        try:
            cur = br.run("get", "url", check=False)
        except (RuntimeError, subprocess.SubprocessError):
            cur = ""
        if cur and not _is_google_verification_url(cur):
            if br.eval(_EDITOR_READY_JS) is True:
                return "ready"
            saw_loading = True
            if time.monotonic() >= deadline:
                break
            time.sleep(1.0)
            continue
        break

    if not cur and chrome.running_headless() is None:
        return "browser_closed"

    if _probe_open_gemini_tab(br, run_owner=run_owner):
        return "ready"

    if allow_new_tab and not saw_loading and (not cur or _is_google_verification_url(cur)):
        prev_target = getattr(br, "target_id", "") or ""
        try:
            br.run("tab", "new", target_url)
            if _settle_visible_tab(br, timeout_ms=min(int(max(wait_s, 1.0) * 1000), 8000)):
                new_target = getattr(br, "target_id", "") or ""
                if new_target and run_owner:
                    config.register_active_tab(run_owner, new_target)
                if prev_target and prev_target != new_target:
                    chrome.close_cdp_target(prev_target)
                return "ready"
            if prev_target:
                br.run("tab", "close", check=False)
                br.attach_target(prev_target)
        except (RuntimeError, subprocess.SubprocessError):
            if prev_target:
                try:
                    br.attach_target(prev_target)
                except (RuntimeError, subprocess.SubprocessError):
                    pass

    return "browser_closed" if chrome.running_headless() is None else "still_verifying"


def _restore_headless_if_safe(
    br: Browser, target_url: str, *, run_owner: str = "", open_target: bool = True,
) -> bool:
    verify_flag = config.CACHE_DIR / "verify-visible.flag"
    if not verify_flag.exists():
        return False
    is_headless = chrome.running_headless()
    if not config.headless_browser_enabled() or is_headless is not False:
        if is_headless is None:
            chrome.clear_stale_pid()
        verify_flag.unlink(missing_ok=True)
        return False
    restarted = False
    stopped = False
    reattach_target = ""
    try:
        with config.file_lock(config.CACHE_DIR / "browser-tabs.lock", timeout=30):
            others = {k: v for k, v in runner.active_runs().items() if k != run_owner}
            if others or config.active_tab_targets(exclude_run_key=run_owner):
                return False
            with config.file_lock(config.CACHE_DIR / "browser-probe.lock", blocking=False):
                if config.active_tab_targets(exclude_run_key=run_owner):
                    return False
                prev_target = br.target_id
                br.close(close_target=False)
                chrome.stop_browser()
                if chrome.running_headless() is not None:
                    reattach_target = prev_target
                else:
                    stopped = True
                    verify_flag.unlink(missing_ok=True)
                    if open_target:
                        chrome.ensure_browser()
                    restarted = True
    except (OSError, TimeoutError, RuntimeError, subprocess.SubprocessError):
        if stopped and open_target:
            raise
        return False
    if reattach_target:
        if open_target:
            br.attach_target(reattach_target)
        return False
    if restarted and open_target:
        br.run("tab", "new", target_url)
        if br.target_id and run_owner:
            config.register_active_tab(run_owner, br.target_id)
        _wait_for_gemini_editor(br, target_url=target_url, allow_recovery=False)
    return restarted


def _recover_google_verification(
    br: Browser,
    target_url: str,
    *,
    project: Path | str | None = None,
    session_id: str = "",
    run_owner: str = "",
) -> bool:
    if not config.auto_open_verify_enabled():
        return False
    wait_s = config.verify_wait_seconds()
    modal_timeout = max(wait_s, 300)
    lock_timeout = 2 * modal_timeout + wait_s + 60
    project_str = str(project) if project else ""
    clean_sid = (session_id or "").strip()
    active_bridge = (
        client_proxy.resolve_bridge(project_str, sid=clean_sid, allow_ambiguous=False)
        if clean_sid else None
    )
    interactive = bool(active_bridge and active_bridge.get("rpc_url"))
    try:
        with config.file_lock(config.CACHE_DIR / "verification.lock", timeout=lock_timeout):
            live_url = br.run("get", "url", check=False)
            if live_url and not _is_google_verification_url(live_url) and br.eval(_EDITOR_READY_JS) is True:
                return True
            is_headless = chrome.running_headless()
            restored_headed_window = False
            if is_headless is False and (not live_url or _is_google_verification_url(live_url)):
                try:
                    br.run("tab", "new", target_url)
                    if br.target_id and run_owner:
                        config.register_active_tab(run_owner, br.target_id)
                    if _settle_visible_tab(br, timeout_ms=10000):
                        return True
                except (RuntimeError, subprocess.SubprocessError):
                    pass
                restored_headed_window = True
                _touch_verify_flag()
                chrome.restore_window(br.target_id)
                if not interactive:
                    _log_progress("Google verification appeared — opening Chrome on your PC. Complete the check and AGY-Gemini will resume automatically.")
            elif is_headless is True:
                busy_msg = (
                    "Google requires browser verification, but other AGY-Gemini turns are running in headless Chrome. "
                    "Retry once they finish or run with AGY_GEMINI_HEADLESS=0."
                )
                try:
                    with config.file_lock(config.CACHE_DIR / "browser-tabs.lock", timeout=30):
                        others = {k: v for k, v in runner.active_runs().items() if k != run_owner}
                        if others or config.active_tab_targets(exclude_run_key=run_owner):
                            raise GoogleVerificationError(busy_msg)
                        with config.file_lock(config.CACHE_DIR / "browser-probe.lock", blocking=False):
                            if config.active_tab_targets(exclude_run_key=run_owner):
                                raise GoogleVerificationError(busy_msg)
                            if not interactive:
                                _log_progress("Google verification appeared — opening Chrome on your PC. Complete the check and AGY-Gemini will resume automatically.")
                            br.close(close_target=False)
                            chrome.stop_browser()
                            chrome.ensure_browser(visible=True)
                            _touch_verify_flag()
                except (BlockingIOError, TimeoutError) as exc:
                    raise GoogleVerificationError(busy_msg) from exc
                br.run("tab", "new", target_url)
                if br.target_id and run_owner:
                    config.register_active_tab(run_owner, br.target_id)
                if _settle_visible_tab(br):
                    return True
            elif not live_url:
                br.run("tab", "new", target_url)
                if br.target_id and run_owner:
                    config.register_active_tab(run_owner, br.target_id)
            elif not interactive:
                _log_progress("Google verification appeared — opening Chrome on your PC. Complete the check and AGY-Gemini will resume automatically.")

            if interactive:
                verify_status = ""
                try:
                    answer = client_proxy.confirm_with_client(
                        project_str,
                        sid=session_id,
                        title=_VERIFY_TITLE,
                        message=_VERIFY_MSG,
                        confirm_label=_VERIFY_CONFIRM,
                        cancel_label=_VERIFY_CANCEL,
                        timeout=float(modal_timeout),
                    )
                    if answer is True:
                        verify_status = _check_verification_state(br, target_url, run_owner=run_owner)
                        if verify_status == "still_verifying":
                            answer = client_proxy.confirm_with_client(
                                project_str,
                                sid=session_id,
                                title=_VERIFY_TITLE,
                                message=_VERIFY_RETRY_MSG,
                                confirm_label=_VERIFY_CONFIRM,
                                cancel_label=_VERIFY_CANCEL,
                                timeout=float(modal_timeout),
                            )
                            if answer is True:
                                verify_status = _check_verification_state(br, target_url, run_owner=run_owner)
                except client_proxy.SessionCancelledError as exc:
                    _restore_headless_if_safe(br, target_url, run_owner=run_owner, open_target=False)
                    raise GoogleVerificationError("Google browser verification was cancelled.") from exc

                if answer is True:
                    if verify_status == "ready":
                        if restored_headed_window:
                            (config.CACHE_DIR / "verify-visible.flag").unlink(missing_ok=True)
                            chrome.position_window_bottom_left(br.target_id)
                        elif (config.CACHE_DIR / "verify-visible.flag").exists():
                            _touch_verify_flag()
                        return True
                    _restore_headless_if_safe(br, target_url, run_owner=run_owner, open_target=False)
                    if verify_status == "browser_closed":
                        raise GoogleVerificationError(_VERIFY_CLOSED_MSG)
                    raise GoogleVerificationError(
                        "Google verification is still active in Chrome. Complete verification in Chrome and retry."
                    )
                if answer is False:
                    _restore_headless_if_safe(br, target_url, run_owner=run_owner, open_target=False)
                    raise GoogleVerificationError(
                        "Google browser verification was cancelled. Complete verification in Chrome and retry."
                    )
                # Modal timed out with no human response: check Chrome once in case the user solved it directly,
                # rather than stacking another full verify_wait_seconds polling loop on top of modal_timeout.
                if _check_verification_state(br, target_url, run_owner=run_owner, allow_new_tab=False) == "ready":
                    if restored_headed_window:
                        (config.CACHE_DIR / "verify-visible.flag").unlink(missing_ok=True)
                        chrome.position_window_bottom_left(br.target_id)
                    elif (config.CACHE_DIR / "verify-visible.flag").exists():
                        _touch_verify_flag()
                    return True
                _restore_headless_if_safe(br, target_url, run_owner=run_owner, open_target=False)
                return False

            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                cur = br.run("get", "url", check=False)
                if cur and not _is_google_verification_url(cur) and br.eval(_EDITOR_READY_JS) is True:
                    if restored_headed_window:
                        (config.CACHE_DIR / "verify-visible.flag").unlink(missing_ok=True)
                        chrome.position_window_bottom_left(br.target_id)
                    elif (config.CACHE_DIR / "verify-visible.flag").exists():
                        _touch_verify_flag()
                    _log_progress("Google verification completed — resuming automatically.")
                    return True
                time.sleep(1.5)
    except GoogleVerificationError:
        raise
    except (OSError, TimeoutError, RuntimeError, subprocess.SubprocessError) as exc:
        log(f"verification recovery did not complete: {exc}")
    return False


def _wait_for_gemini_editor(
    br: Browser,
    *,
    target_url: str = "",
    allow_recovery: bool = False,
    project: Path | str | None = None,
    session_id: str = "",
    run_owner: str = "",
) -> None:
    br.wait_fn(f"({_EDITOR_READY_JS}) || new RegExp({json.dumps(_GOOGLE_VERIFICATION_URL)}).test(location.href)", 30000)
    if _is_google_verification_url(br.run("get", "url", check=False)):
        if allow_recovery and _recover_google_verification(
            br,
            target_url or gemini_chat_url(""),
            project=project,
            session_id=session_id,
            run_owner=run_owner,
        ):
            return
        raise GoogleVerificationError(runner.GOOGLE_VERIFICATION_HINT)


def wait_page_loaded(br: Browser, timeout_s: int | None = None) -> bool:
    timeout_s = timeout_s or _env_int("AGY_GEMINI_PAGE_WAIT", PAGE_LOAD_WAIT)
    try:
        br.wait_fn('document.readyState === "complete"', timeout_s * 1000)
        return True
    except (RuntimeError, subprocess.TimeoutExpired):
        log(f"the Gemini page is still loading after {timeout_s}s; carrying on")
        return False


def _account_info(account: str) -> dict:
    info = config.account_cache_data().get((account or "default").lower())
    return info if isinstance(info, dict) else {}


def _update_account_info(account: str, **values) -> None:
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


def _remember_picker_catalog(account: str, catalog: list[dict]) -> None:
    try:
        with config.file_lock(config.ACCOUNT_CACHE.with_suffix(".lock")):
            data = config.account_cache_data()
            key = (account or "default").lower()
            acct_entry = data.get(key) if isinstance(data.get(key), dict) else {}
            prev_raw = acct_entry.get("modes_catalog") if isinstance(acct_entry.get("modes_catalog"), list) else []
            previous = {
                _norm_label(entry["label"]): entry
                for entry in prev_raw if isinstance(entry, dict) and entry.get("label")
            }
            for entry in catalog:
                prior = previous.get(_norm_label(entry.get("label") or ""))
                if (prior and not prior.get("locked") and entry.get("locked") and entry.get("disabled")
                        and not config.mode_is_plan_locked(entry) and not config.mode_quota_message(entry)):
                    entry["quota_message"] = str(entry.get("sublabel") or "").strip() or "Gemini usage limit reached."
                if prior and config.mode_quota_message(entry) and prior.get("model_name"):
                    entry.update(id=prior["id"], model_name=prior["model_name"], display_name=prior["display_name"])
            acct_entry.update(modes_catalog=catalog, modes_checked=int(time.time()))
            data[key] = acct_entry
            config.write_json(config.ACCOUNT_CACHE, data)
    except OSError:
        pass


def _mark_mode_quota_limited(account: str, model: str, message: str) -> None:
    key_norm = config._norm_mode_key(config.normalize_model_id(model, account) or model)
    msg = str(message or "").strip() or "Gemini usage limit reached."
    if not key_norm:
        return
    try:
        with config.file_lock(config.ACCOUNT_CACHE.with_suffix(".lock")):
            data = config.account_cache_data()
            acct_key = (account or "").strip().lower()
            if not acct_key or not isinstance(data.get(acct_key), dict):
                if isinstance(data.get("default"), dict):
                    acct_key = "default"
                else:
                    candidates = [k for k, v in data.items() if isinstance(v, dict) and isinstance(v.get("modes_catalog"), list)]
                    acct_key = candidates[0] if len(candidates) == 1 else ""
            if not acct_key:
                return
            acct_entry = data[acct_key]
            catalog = acct_entry.get("modes_catalog")
            if not isinstance(catalog, list):
                return
            updated = False
            for entry in catalog:
                if not isinstance(entry, dict):
                    continue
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
                if key_norm in candidates:
                    entry["locked"] = True
                    entry["quota_message"] = msg
                    updated = True
                    break
            if updated:
                acct_entry["modes_checked"] = int(time.time())
                config.write_json(config.ACCOUNT_CACHE, data)
    except OSError:
        pass


def _task_mode_known(account: str) -> bool | None:
    v = _account_info(account).get("task_mode")
    return v if isinstance(v, bool) else None


def remember_plan(account: str, paid: bool) -> None:
    _update_account_info(account, plan="paid" if paid else "free", plan_checked=int(time.time()))


def find_task_toggle(br: Browser, account: str = "", wait_s: int | None = None) -> str | None:
    known = _task_mode_known(account)
    if wait_s is None:
        wait_s = TASK_TOGGLE_KNOWN_ABSENT_WAIT if known is False else TASK_TOGGLE_WAIT
    if (ref := br.try_ref(_TASK_BTN_RE, tries=max(1, int(wait_s)), delay=1.0)):
        if known is not True:
            _update_account_info(account, task_mode=True)
        return ref
    if known is not True:
        _update_account_info(account, task_mode=False)
    return None


def _enter_task_mode(br: Browser, task_btn: str) -> None:
    br.run("click", task_btn)
    try:
        br.wait_fn(_TASK_SELECTED_JS, 8000, label="task_mode_selected")
    except (RuntimeError, subprocess.TimeoutExpired):
        _check_google_verification(br.run("get", "url", check=False))
        _dismiss_apps_promo(br)
        if not br.eval(_TASK_SELECTED_JS, retry=True):
            br.run("click", br.ref(_TASK_BTN_RE))
        try:
            br.wait_fn(_TASK_SELECTED_JS, 15000, label="task_mode_selected")
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            diag = br.eval(
                '(()=>{const el=[...document.querySelectorAll("button,[role=tab]")]'
                '.find(b=>/^task$/i.test((b.innerText||"").trim()));'
                'return el?`present=${el.tagName},selected=${el.getAttribute("aria-selected")||el.getAttribute("aria-pressed")||""}`:"absent";})()',
                retry=True,
            )
            raise RuntimeError(f"{exc} ({diag or 'diag_unavailable'})") from exc


def _resolve_mode_target(model: str, account: str, *, mode: str | None = None) -> tuple[str, str | None]:
    key = config.normalize_model_id(model, account) or (model or "").strip().lower()
    if (cached := config.cached_mode_entry(key, account, mode=mode)):
        return str(cached["label"]), (str(cached.get("model_name") or "") or None)
    if key in MODELS:
        return MODELS[key], (config.MODEL_DESCRIPTIONS.get(key) if key != "auto" else None)
    raise PlanError(f'Unknown Gemini model "{model}". Run `agy-gemini model refresh` to see available models.')


def _submit_prompt(br: Browser, *, qid: str, resume_chat: bool, timeout_s: float = 60.0) -> str:
    before = _submit_state(br)
    before_composer = before["composer"]
    before_uq = before.get("userQueryCount")
    marker = f"Question {qid}" if f"Question {qid}" in before_composer else before_composer[:40]
    br.activate_composer()
    br.run("press", "Enter")

    deadline, first_check = time.monotonic() + timeout_s, time.monotonic()
    retried_send, retried_send_at, retried_dom, last_state = False, 0.0, False, before
    delays, idx = (0.35, 0.75, 1.0), 0
    while True:
        time.sleep(delays[min(idx, len(delays) - 1)])
        idx += 1
        st = _submit_state(br)
        _check_google_verification(st["url"])
        last_state = st
        if _accepted(st, resume_chat=resume_chat, before_composer=before_composer, before_user_queries=before_uq):
            return st["url"] or br.run("get", "url")
        if (limit_msg := extract_limit_message(*st["banners"])):
            raise UsageLimitError(f'Gemini usage limit reached: "{limit_msg}"')
        unsent = _prompt_still_in_composer(st, marker)
        if not retried_send and unsent and not st["dialog"] and st["canSend"] and time.monotonic() - first_check >= 3.0:
            clicked, used_dom = False, False
            if (send_ref := br.try_ref(r'button "Send message"', tries=2, delay=0.25)):
                try:
                    br.run("click", send_ref)
                    clicked = True
                except RuntimeError:
                    pass
            if not clicked:
                clicked = used_dom = bool(br.eval(_CLICK_SEND_JS))
            if clicked:
                log(f"{qid}: Enter did not submit; retried via Send button")
                retried_send, retried_send_at, retried_dom = True, time.monotonic(), used_dom
                continue
        elif retried_send and not retried_dom and unsent and not st["dialog"] and st["canSend"] and time.monotonic() - retried_send_at >= 3.0:
            if br.eval(_CLICK_SEND_JS):
                log(f"{qid}: Send button click did not submit; retried via DOM click")
            retried_dom = True
            continue
        if time.monotonic() >= deadline:
            break

    url = last_state["url"] or ""
    banners = "; ".join(b[:120] for b in last_state["banners"][:2])
    dlg = last_state["dialog"]
    dlg_desc = f" Dialog: {str(dlg.get('heading') or '').strip() or ' '.join(str(dlg.get('text') or '').split())[:160]}." if dlg else ""
    if _prompt_still_in_composer(last_state, marker):
        status = f"Prompt stayed in composer (not submitted; Enter{' + Send button' if retried_send else ''} did not clear it)."
    elif not last_state["composer"]:
        uq_note = (f", user_queries={before_uq}->{last_state.get('userQueryCount')}"
                   if before_uq is not None or last_state.get("userQueryCount") is not None else "")
        reason = "add a user turn" if resume_chat else "assign a chat URL"
        status = (f"Prompt cleared from composer, but Gemini did not start responding or {reason} "
                  f"within {timeout_s:.0f}s (url={url or 'unknown'}{uq_note}).")
    else:
        status = f"Submission state unclear after {timeout_s:.0f}s (url={url or 'unknown'})."
    raise BridgeError(f"{status}{dlg_desc}{f' Banner: {banners}.' if banners else ''}")


def _prepare_paste_text(project: Path, qid: str, question: str, window: float,
                        *, max_bytes: int = _MAX_PASTE_BYTES, session_id: str = "") -> str:
    text = prompt_text(project, qid, question, window, session_id=session_id)
    if len(text.encode("utf-8")) > max_bytes:
        short_q = (f"The full question is saved at {_project_arg(project)}/{config.STATE_FOLDER}/questions/{qid}.md "
                   "(too long to paste directly). Read it completely with read_file before answering.")
        text = prompt_text(project, qid, short_q, window, session_id=session_id)
    return text


_ATTACHED_IMAGE_RE = re.compile(r'\[Attached (?:image|audio|media) [^\]]*?saved at:\s*([^\]\r\n]+?)\]', re.I)
_FILE_URI_IMG_RE = re.compile(r'\((?:attached|see):?\s*(file://[^)\s]+)\)', re.I)
_IMAGE_EXTS = set(config.MEDIA_EXTS)


def _extract_attached_images(question: str) -> list[str]:
    candidates = [m.group(1).strip().strip("\"'") for m in _ATTACHED_IMAGE_RE.finditer(question or "")]
    candidates += [config.file_uri_to_path(m.group(1)) for m in _FILE_URI_IMG_RE.finditer(question or "")]
    found, seen = [], set()
    for raw in candidates:
        if not raw or (pth := Path(raw)).suffix.lower() not in _IMAGE_EXTS:
            continue
        try:
            if pth.is_file() and (key := os.path.normcase(str(pth.resolve()))) not in seen:
                seen.add(key)
                found.append(str(pth.resolve()))
        except OSError:
            continue
    return found


def _pace_new_tab() -> None:
    chrome.pace_new_tab()


def start_chat(br: Browser, project: Path, qid: str, question: str, window: float, model: str | None,
               task: bool = False, account: str | None = None, connector: str | None = None,
               *, reuse_tab: bool = False, resume_chat: str | None = None,
               persistent_chat: bool = False, session_id: str = "",
               thought_level: str | None = None, stop_if_busy: bool = False) -> tuple[str, dict]:
    account = account_default() if account is None else account
    connector = connector or connector_name()
    target_url = chrome.with_ui_lang(resume_chat) if resume_chat else gemini_chat_url(account)
    run_owner = os.environ.get("AGY_GEMINI_RUN_KEY") or f"pid-{os.getpid()}"
    with config.file_lock(config.CACHE_DIR / "browser-probe.lock", timeout=120):
        ensure_browser()
        if not reuse_tab:
            _pace_new_tab()
            br.run("tab", "new", target_url)
        if br.target_id:
            config.register_active_tab(run_owner, br.target_id)
    return _start_chat_in_tab(br, project, qid, question, window, model, task=task, account=account,
                              connector=connector, target_url=target_url, reuse_tab=reuse_tab,
                              resume_chat=resume_chat, persistent_chat=persistent_chat,
                              session_id=session_id, run_owner=run_owner,
                              thought_level=thought_level, stop_if_busy=stop_if_busy)


def _start_chat_in_tab(br: Browser, project: Path, qid: str, question: str, window: float, model: str | None,
                       task: bool = False, account: str = "", connector: str = "", target_url: str = "",
                       *, reuse_tab: bool = False, resume_chat: str | None = None,
                       persistent_chat: bool = False, session_id: str = "", run_owner: str = "",
                       thought_level: str | None = None, stop_if_busy: bool = False) -> tuple[str, dict]:
    if not reuse_tab:
        try:
            _wait_for_gemini_editor(
                br, target_url=target_url, allow_recovery=True,
                project=project, session_id=session_id, run_owner=run_owner,
            )
        except GoogleVerificationError:
            raise
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            if resume_chat:
                raise BridgeError("The saved Gemini conversation did not load. Check it in the dedicated browser profile.") from exc
            raise
    else:
        if _is_google_verification_url(br.run("get", "url", check=False)) and not _recover_google_verification(
            br, target_url, project=project, session_id=session_id, run_owner=run_owner,
        ):
            raise GoogleVerificationError(runner.GOOGLE_VERIFICATION_HINT)
        log("reusing open Gemini conversation tab" if resume_chat else "reusing pre-loaded Gemini tab")
    if br.target_id and run_owner:
        config.register_active_tab(run_owner, br.target_id)

    shown_email = check_account(br, account)
    _dismiss_apps_promo(br)
    if resume_chat:
        want_id = chrome.conversation_id(resume_chat)
        landed = br.run("get", "url")
        if chrome.conversation_id(landed) != want_id:
            time.sleep(1.5)
            landed = br.run("get", "url")
        if chrome.conversation_id(landed) != want_id:
            raise BridgeError(f"The saved Gemini conversation could not be reopened (landed on {landed or 'unknown URL'}).")
        if shown_email.casefold() != account.casefold():
            raise BridgeError("The saved Gemini conversation opened under a different Google account.")
        if br.eval(chrome._IS_GENERATING_JS):
            if stop_if_busy:
                log("saved Gemini conversation is still generating after prior cancel; clicking Stop...")
                br.eval(chrome._STOP_GENERATION_JS)
                busy_deadline = time.monotonic() + 12.0
                reclicked = False
                reclick_at = time.monotonic() + 4.0
                while time.monotonic() < busy_deadline:
                    time.sleep(0.5)
                    if br.eval(chrome._IS_GENERATING_JS) is False:
                        break
                    if not reclicked and time.monotonic() >= reclick_at:
                        reclicked = True
                        br.eval(chrome._STOP_GENERATION_JS)
                else:
                    raise ChatBusyError("The saved Gemini conversation is still responding. Try again once it finishes.")
            else:
                log("saved Gemini conversation is still finishing a prior turn; waiting up to 30s...")
                busy_deadline = time.monotonic() + 30.0
                while time.monotonic() < busy_deadline:
                    time.sleep(1.5)
                    if br.eval(chrome._IS_GENERATING_JS) is False:
                        break
                else:
                    raise ChatBusyError("The saved Gemini conversation is still responding. Try again once it finishes.")
        log(f"resuming Gemini conversation for {qid}")

    if re.fullmatch(r"[^\s@]+@[^\s@]+", shown_email):
        log(f"chat account: {shown_email}")
    elif persistent_chat:
        raise BridgeError("Could not verify the Google account for this conversation. Check the dedicated Gemini browser profile.")

    in_task = False
    if task and not resume_chat:
        if (task_btn := find_task_toggle(br, shown_email or account)):
            _enter_task_mode(br, task_btn)
            in_task = True
            log("mode: Task")
        elif _task_mode_known(shown_email or account):
            log(f"the Task switch didn't load within {TASK_TOGGLE_WAIT}s (slow connection?); using Chat for this chat")
        else:
            log("this account has no Task mode; using Chat")
    if model:
        mode_name = "task" if (in_task or task) else "chat"
        want, alias = _resolve_mode_target(model, shown_email or account, mode=mode_name)
        ok, current, asked_upgrade = _select_mode(
            br, want, alias=alias, account=shown_email or account, model_id=model,
            update_cache=(not resume_chat and not in_task), mode=mode_name,
        )
        if asked_upgrade:
            raise PlanError(f'This Google account can\'t use "{want}": Gemini asks to upgrade. Run `agy-gemini model refresh` to see available models.')
        if not ok:
            raise PlanError(f'This Google account can\'t use "{want}": mode stayed on "{current or "unknown"}". Run `agy-gemini model refresh` to see available models.')
        log(f"model: {current}")
    if not in_task and not task and thought_level and config.model_supports_thought_level("chat", model or "", shown_email or account):
        ok_tl, picked_tl = _select_thought_level(br, thought_level, shown_email or account)
        if ok_tl and picked_tl:
            log(f"thinking level: {picked_tl}")

    if (dlg := _dismiss_apps_promo(br)):
        h, b = dlg.get("heading") or "", " ".join((dlg.get("text") or "").split())[:300]
        raise RuntimeError(f"A dialog is covering the Gemini page: {f'{h}: {b}' if h and not b.startswith(h) else (b or h or 'unknown dialog')}")

    box = br.ref(_PROMPT_BOX_RE)
    conn_ref, seen_items = _type_connector(br, box, connector, tries=10, delay=0.8)
    if not conn_ref:
        extra = f" Available menu items: {', '.join(seen_items)}" if seen_items else " No menu items appeared."
        raise ConnectorError(f'No connector named "{connector}" in this account\'s Gemini. Add it with "agy-gemini setup", or set AGY_GEMINI_CONNECTOR.{extra}')
    br.run("click", conn_ref)
    _paste_prompt(br, _prepare_paste_text(project, qid, question, window, session_id=session_id))
    if (attached_imgs := _extract_attached_images(question)):
        if br.upload_files(attached_imgs):
            ready = _wait_for_upload_ready(br, timeout_s=15.0)
            log(f"{qid}: attached {len(attached_imgs)} image(s) to Gemini composer (preview_ready={ready})")
            br.eval('document.querySelector(".ql-editor,[contenteditable=true]")?.focus()')
            time.sleep(0.2)
        else:
            log(f"{qid}: could not upload attached image(s) via composer file input; continuing with text")
    prev = br.poll_state() if resume_chat else {}
    if resume_chat and chrome.conversation_id(prev["url"]) != chrome.conversation_id(resume_chat):
        raise BridgeError("Gemini navigated away from the saved conversation before the follow-up could be sent.")
    try:
        return _submit_prompt(br, qid=qid, resume_chat=bool(resume_chat), timeout_s=60.0), prev
    except UsageLimitError as exc:
        if model:
            _mark_mode_quota_limited(shown_email or account, model, str(exc))
        raise


def probe_account(account: str | None = None, connector: str | None = None) -> dict:
    try:
        with config.file_lock(config.CACHE_DIR / "browser-probe.lock"):
            return _probe_account(account, connector)
    finally:
        runner.prune_idle_browser()


def _probe_account(account: str | None, connector: str | None) -> dict:
    account = account_default() if account is None else account
    connector = connector or connector_name()
    ensure_browser()
    br = Browser(session="agyg-probe")
    br.run("tab", "new", gemini_chat_url(account))
    try:
        _wait_for_gemini_editor(br)
        wait_page_loaded(br)
        shown_account = check_account(br, account)
        url = br.run("get", "url", check=False)
        m_prefix = re.match(r"(https://[^/]+/u/\d+)", url) or re.match(r"(https://[^/]+)", url)
        catalog = read_picker_modes(br)
        acct_key = shown_account or account
        if catalog:
            _remember_picker_catalog(acct_key, catalog)
        modes = {e["id"]: not e["locked"] or bool(config.mode_quota_message(e)) for e in catalog} or {"auto": True}

        thinking_levels = read_picker_thinking_levels(br)
        if not thinking_levels:
            first_non_auto = next((e for e in catalog if e["id"] != "auto" and not e.get("locked")), None)
            if first_non_auto:
                ok_sel, _, _ = _select_mode(
                    br, str(first_non_auto["label"]),
                    alias=(str(first_non_auto.get("model_name") or "") or None),
                    account=acct_key, model_id=str(first_non_auto["id"]), update_cache=False,
                )
                if ok_sel:
                    thinking_levels = read_picker_thinking_levels(br)
        if thinking_levels:
            _update_account_info(acct_key, thinking_levels=thinking_levels)

        task_btn = find_task_toggle(br, acct_key, wait_s=TASK_TOGGLE_WAIT)
        task_mode = bool(task_btn)
        task_mode_ids: list[str] = []
        if task_btn:
            try:
                _enter_task_mode(br, task_btn)
                task_catalog = read_picker_modes(br)
                task_mode_ids = [str(e["id"]) for e in task_catalog if str(e.get("id") or "") != "auto"]
                if task_catalog:
                    _update_account_info(acct_key, task_mode_ids=task_mode_ids, task_modes_catalog=task_catalog)
            except Exception:
                pass
        has_connector = False
        if (box := br.try_ref(_PROMPT_BOX_RE, tries=3, delay=0.5)):
            conn_ref, _ = _type_connector(br, box, connector, tries=8, delay=0.5)
            has_connector = bool(conn_ref)
            for cmd in (("press", "Escape"), ("click", box), ("press", "Control+a"), ("press", "Backspace")):
                br.run(*cmd, check=False)
        return {
            "account": shown_account, "modes": modes,
            "models": [m for m in catalog if modes[m["id"]]],
            "locked_models": [m for m in catalog if not modes[m["id"]]],
            "task_mode": task_mode, "task_mode_ids": task_mode_ids,
            "thinking_levels": thinking_levels, "connector": has_connector,
            "url_prefix": m_prefix.group(1) if m_prefix else "https://gemini.google.com",
        }
    finally:
        br.run("tab", "close", check=False)


# ---------------------------------------------------------------- turn orchestration
def _new_session_entry(st: dict, qid: str, window: float) -> None:
    _save_turn_session(st, qid, inbox.new_session(window), update_shared=(window > 0 or not st.get("session")))
    if qid not in (delivered := st.setdefault("delivered", [])):
        delivered.append(qid)


def _record_chat_url(project: Path, qid: str, url: str, window: float) -> None:
    with inbox.lock(project):
        st = inbox.read_state(project)
        ts = _turn_session(st, qid)
        ts["chat"] = url
        _save_turn_session(st, qid, ts, update_shared=(window > 0))
        inbox.write_state(project, st)


def _prepare_question(project: Path, question: str, a: argparse.Namespace) -> tuple[str | None, bool, dict]:
    with inbox.lock(project):
        st = inbox.read_state(project)
        try:
            prev_next = int(st.get("next", 1)) - 1
        except (TypeError, ValueError):
            prev_next = 0
        qid = f"q{max(inbox.question_ids(project) + [prev_next]) + 1}"
        st["next"] = int(qid[1:]) + 1
        inbox.write_question(project, qid, question + "\n")
        fresh = bool(a.new) or not inbox.alive(st.get("session"), time.time())
        if fresh and a.queue_only:
            inbox.remove_question(project, qid)
            st["next"] = int(qid[1:])
            inbox.write_state(project, st)
            log("no open session for this project (--queue-only)")
            return None, True, st
        if fresh:
            _new_session_entry(st, qid, a.window)
        inbox.write_state(project, st)
    return qid, fresh, st


def _open_or_reuse_chat(project: Path, qid: str, question: str, a: argparse.Namespace,
                        run_owner: str, sess_key: str | None) -> tuple[Browser, bool, dict]:
    internal_compact = os.environ.get("AGY_GEMINI_INTERNAL_COMPACT") == "1"
    used_warm = reused_open = False
    if a.resume_chat:
        br = Browser(project, run_key=sess_key)
        reused_open = bool((tid := chrome.find_open_chat_target(a.resume_chat)) and br.attach_target(tid))
    elif not internal_compact and claim_warm_tab(a.account, owner=run_owner):
        br = Browser(session=WARM_SESSION)
        warm_tid = chrome.claimed_warm_target_id(run_owner)
        if warm_tid and br.attach_target(warm_tid):
            used_warm = True
        else:
            release_warm_tab(owner=run_owner, discard=True)
            br = Browser(project, run_key=sess_key)
    else:
        br = Browser(project, run_key=sess_key)
    if not a.resume_chat:
        log(f"{qid}: opening a new chat for {project}")
    sid = getattr(a, "session_id", "") or ""
    use_task = (a.mode == "task") if getattr(a, "mode", None) else bool(a.task)
    thought_level = getattr(a, "thought_level", None)
    stop_if_busy = bool(getattr(a, "stop_if_busy", False))
    try:
        url, prev = start_chat(br, project, qid, question, a.window, a.model, use_task, a.account,
                               reuse_tab=(used_warm or reused_open), resume_chat=a.resume_chat,
                               persistent_chat=a.persistent_chat, session_id=sid,
                               thought_level=thought_level, stop_if_busy=stop_if_busy)
    except GoogleVerificationError:
        br.close(close_target=False)
        if used_warm:
            release_warm_tab(owner=run_owner, discard=True)
        raise
    except Exception as exc:
        close_on_err = os.environ.get("AGY_GEMINI_INTERNAL_COMPACT") == "1"
        if isinstance(exc, (PlanError, ConnectorError, UsageLimitError, SignedOutError, OutsideSandboxError, ChatBusyError)):
            br.close(close_target=close_on_err)
            if used_warm:
                release_warm_tab(owner=run_owner, discard=True)
            raise
        if reused_open:
            br.close(close_target=False)
            br = Browser(project, run_key=sess_key)
            url, prev = start_chat(br, project, qid, question, a.window, a.model, use_task, a.account,
                                   resume_chat=a.resume_chat, persistent_chat=a.persistent_chat,
                                   session_id=sid, thought_level=thought_level, stop_if_busy=stop_if_busy)
        elif not used_warm:
            if not close_on_err and not a.resume_chat and _is_transient_setup_error(exc):
                log(f"{qid}: transient setup error ({exc}); retrying once on a fresh tab")
                br.close(close_target=True)
                br = Browser(project, run_key=sess_key)
                url, prev = start_chat(br, project, qid, question, a.window, a.model, use_task, a.account,
                                       persistent_chat=a.persistent_chat, session_id=sid,
                                       thought_level=thought_level)
            else:
                if close_on_err:
                    br.close(close_target=True)
                raise
        else:
            release_warm_tab(owner=run_owner, discard=True)
            used_warm, br = False, Browser(project, run_key=sess_key)
            url, prev = start_chat(br, project, qid, question, a.window, a.model, use_task, a.account,
                                   persistent_chat=a.persistent_chat, session_id=sid, thought_level=thought_level)
    _record_chat_url(project, qid, url, a.window)
    if not internal_compact and a.persistent_chat and config.keep_session_tab_enabled() and br.target_id and chrome.conversation_id(url):
        chrome.record_session_tab(url, br.target_id)
    if used_warm:
        # Detach the consumed warm slot now that this tab is an active chat, then replenish asynchronously.
        release_warm_tab(owner=run_owner, discard=False)
        used_warm = False
        if not internal_compact and config.warm_tab_enabled() and not chrome.verification_active():
            prewarm_tab(account=a.account, sync=False)
    log(f"chat: {url}")
    return br, used_warm, prev


def _recent_mcp_activity(activity_file: Path, now: float, window_s: float = 30.0, *, sid: str = "") -> bool:
    target = config.activity_ts_path(sid, activity_file) if sid else activity_file
    if target is None:
        return False
    try:
        return (now - target.stat().st_mtime) < window_s
    except OSError:
        return False


def _poll_until_done(project: Path, qid: str, question: str, a: argparse.Namespace, br: Browser,
                     used_warm: bool, run_owner: str, sess_key: str | None, t0: float, previous_response: dict) -> int:
    internal_compact = os.environ.get("AGY_GEMINI_INTERNAL_COMPACT") == "1"
    activity_file, turn_sid = config.activity_path(), str(getattr(a, "session_id", "") or "").strip()
    state_file = inbox.state_dir(project) / "bridge.json"
    last_check = last_hb = 0.0
    restarted, idle_checks, off_chat_checks, poll_interval = False, 0, 0, 3.0
    thought_cursor = reply_cursor = last_status = ""
    chat_stall_notified = False
    poll_t0 = time.time()
    use_task = (getattr(a, "mode", None) == "task") if getattr(a, "mode", None) else bool(getattr(a, "task", False))
    cached_st: dict | None = None
    cached_st_mtime = -1
    seen_mcp_activity = False
    last_mcp_ts = 0.0
    lost_tab_since = 0.0
    lost_tab_logged = False
    lost_tab_reattached = False
    last_lost_err = ""
    chrome_exited = False
    lost_tab_grace_s = float(_env_int("AGY_GEMINI_LOST_TAB_GRACE", 300))

    def _read_bridge_state() -> dict:
        nonlocal cached_st, cached_st_mtime
        try:
            mtime = state_file.stat().st_mtime_ns
        except OSError:
            mtime = -1
        if cached_st is not None and mtime != -1 and mtime == cached_st_mtime:
            return cached_st
        with inbox.lock(project):
            cached_st = inbox.read_state(project)
        try:
            cached_st_mtime = state_file.stat().st_mtime_ns
        except OSError:
            cached_st_mtime = -1
        return cached_st

    while time.time() - t0 < a.timeout:
        if (text := inbox.read_answer(project, qid)) is not None and text.strip():
            if not a.queue_only:
                cur_chat = str(_turn_session(_read_bridge_state(), qid).get("chat") or "")
                if not chrome.conversation_id(cur_chat):
                    for attempt in range(3):
                        if chrome.conversation_id(live := br.run("get", "url", check=False)):
                            _record_chat_url(project, qid, live, a.window)
                            log(f"chat: {live}")
                            cur_chat = live
                            break
                        if attempt < 2:
                            time.sleep(0.5)
                if not internal_compact and a.persistent_chat and config.keep_session_tab_enabled() and br.target_id and chrome.conversation_id(cur_chat):
                    chrome.record_session_tab(cur_chat, br.target_id)
            log(f"{qid}: answered after {time.time() - t0:.0f}s")
            if not a.queue_only and not internal_compact:
                dom_fn = getattr(br, "dom_chars", None)
                if callable(dom_fn):
                    try:
                        dom_n = int(dom_fn() or 0)
                    except Exception:
                        dom_n = 0
                    if dom_n > 0:
                        log(f"{qid}: dom_chars={dom_n}")
            if used_warm:
                release_warm_tab(owner=run_owner, discard=internal_compact)
            sys.stdout.write(text if text.endswith("\n") else text + "\n")
            sys.stdout.flush()
            return 0

        now = time.time()
        if a.queue_only and now - last_check > 10:
            last_check = now
            st = _read_bridge_state()
            if qid not in st.get("delivered", []) and not inbox.alive(st.get("session") or {}, now):
                log(f"{qid}: the session stopped waiting before picking this up (--queue-only)")
                return 4
        elif not a.queue_only and now - last_check > poll_interval:
            last_check = now
            st = _read_bridge_state()
            s, delivered = _turn_session(st, qid), qid in st.get("delivered", [])
            state = br.poll_state()
            for f, count_k in (("thought", "thoughtCount"), ("reply", "replyCount"), ("status", "responseCount")):
                prev_cnt, cur_cnt = previous_response.get(count_k), state.get(count_k)
                if (prev_cnt is not None and cur_cnt is not None and cur_cnt <= prev_cnt) or state.get(f) == previous_response.get(f):
                    state[f] = ""
            url = state["url"]
            _check_google_verification(url)
            chat_norm, url_norm = _norm_url(s.get("chat")), _norm_url(url)
            if re.search(r"/app/[0-9a-f]+", url_norm) and chat_norm != url_norm and chat_norm.endswith("/app"):
                s["chat"] = url
                _record_chat_url(project, qid, url, a.window)
                cached_st_mtime = -1
                chat_norm = url_norm
                log(f"chat: {url}")
            active_mcp = _recent_mcp_activity(activity_file, now, window_s=30.0, sid=turn_sid)
            if active_mcp:
                seen_mcp_activity = True
                last_mcp_ts = now
            if chat_norm and url_norm == chat_norm:
                off_chat_checks = 0
                lost_tab_since = 0.0
                lost_tab_reattached = False
                last_lost_err = ""
                chrome_exited = False
                if state["allowed"]:
                    log(f'{qid}: clicked "{state["allowed"]}" on tool permission prompt')
                    idle_checks = 0
                    continue
                generating = state["generating"]
                poll_interval = 3.0 if generating else 10.0
                if generating:
                    thought_cursor, t_chunk = _emit_progress_delta(thought_cursor, state["thought"])
                    if t_chunk:
                        _log_progress(t_chunk)
                    else:
                        reply_cursor, r_chunk = _emit_progress_delta(reply_cursor, state["reply"])
                        if r_chunk:
                            _log_progress(r_chunk)
                        elif not thought_cursor and not reply_cursor and not state["thought"].strip() and not state["reply"].strip():
                            status_txt = (state.get("status") or "").strip()
                            if status_txt and _REPORTABLE_STATUS_RE.search(status_txt) and status_txt != last_status:
                                last_status = status_txt
                                _log_progress(status_txt)
                    if (
                        not use_task and not getattr(a, "resume_chat", None) and not chat_stall_notified
                        and not seen_mcp_activity and not delivered
                        and not chrome.conversation_id(url) and (now - poll_t0) >= 60.0
                    ):
                        chat_stall_notified = True
                        alt_hint = "task/*" if getattr(a, "model", None) == "auto" else "chat/auto or task/*"
                        _log_progress(
                            "Gemini Chat mode is still connecting to AGY-Gemini (60s+, no tool calls yet). "
                            f"Note: {alt_hint} models typically connect much faster."
                        )
                    if now - last_hb > 8:
                        inbox.touch_heartbeat(project, s.get("id"), qid=qid)
                        last_hb = now
                idle_checks = 0 if (generating or active_mcp) else idle_checks + 1
                idle_threshold = 6 if delivered else 3
                ended = False
                if idle_checks >= idle_threshold:
                    if now - float(s.get("started", 0)) > 60:
                        ended = True
                    elif internal_compact and state["reply"].strip():
                        from agy_gemini.runtime import compaction

                        ended = bool(compaction.extract_summary(state["reply"]))
            else:
                poll_interval = 10.0
                off_chat_checks = 0 if active_mcp else off_chat_checks + 1
                if not url:
                    raw_cdp_err = getattr(br, "last_cdp_error", "")
                    cdp_err = raw_cdp_err.strip() if isinstance(raw_cdp_err, str) else ""
                    if cdp_err and cdp_err != last_lost_err:
                        last_lost_err = cdp_err
                        log(f"{qid}: Gemini tab poll error: {cdp_err}")
                    if not lost_tab_reattached and s.get("chat"):
                        lost_tab_reattached = True
                        try:
                            re_tid = chrome.find_open_chat_target(str(s.get("chat") or ""))
                            if re_tid and (re_tid != getattr(br, "target_id", "") or cdp_err) and br.attach_target(re_tid):
                                log(f"{qid}: re-attached to Gemini tab target {re_tid}")
                                poll_interval = 3.0
                                continue
                        except Exception as exc:
                            log(f"{qid}: Gemini tab re-attach failed: {exc}")
                    chrome_exited = _browser_pid_dead()
                if not url and (delivered or seen_mcp_activity):
                    if not lost_tab_since:
                        lost_tab_since = now
                    if not lost_tab_logged and off_chat_checks >= 2:
                        lost_tab_logged = True
                        reason = f" ({last_lost_err})" if last_lost_err else ""
                        log(f"{qid}: lost contact with the Gemini tab{reason}; continuing to wait for submit_answer over MCP")
                    quiet_for = now - max(last_mcp_ts, lost_tab_since)
                    ended = (chrome_exited and (not seen_mcp_activity or quiet_for >= 15.0)) or quiet_for >= lost_tab_grace_s
                else:
                    ended = (chrome_exited and not active_mcp) or (not delivered and not inbox.alive(s, now)) or (off_chat_checks >= 6 and now - float(s.get("started", 0)) > 60)

            if ended and inbox.read_answer(project, qid) is None:
                thought_cursor, t_chunk = _emit_progress_delta(thought_cursor, state["thought"], flush=True)
                if t_chunk:
                    _log_progress(t_chunk)
                reply = state["reply"].strip()
                if (limit_msg := extract_limit_message(*state["banners"], reply=reply)):
                    if a.model:
                        _mark_mode_quota_limited(a.account or "", a.model, limit_msg)
                    raise UsageLimitError(f'Gemini usage limit reached: "{limit_msg}"')
                is_compact_reply = False
                if internal_compact:
                    from agy_gemini.runtime import compaction

                    is_compact_reply = bool(compaction.extract_summary(reply))
                if is_compact_reply:
                    no_tools = False
                else:
                    pat = no_tools_re()
                    no_tools = bool(pat.search(reply[:4000]) or (len(reply) > 4000 and pat.search(reply[-800:])))
                if no_tools:
                    log(f"{qid}: model says it has no tools in that chat: {reply[:160]!r}")
                if reply and not no_tools and not _is_permission_prompt_reply(reply) and (
                    is_compact_reply
                    if internal_compact
                    else (delivered or getattr(a, "resume_chat", None) or getattr(a, "persistent_chat", False))
                ):
                    log(f"{qid}: turn ended without submitting an answer; using its chat reply")
                    inbox.write_answer(project, qid, reply + "\n")
                    continue
                if internal_compact:
                    log(f"{qid}: internal compaction did not return a valid summary")
                    return 1
                if (off_chat_checks >= 6 or chrome_exited) and not url:
                    if a.resume_chat or a.persistent_chat:
                        if chrome_exited:
                            raise BridgeError("Dedicated Chrome exited while waiting for a reply.")
                        detail = f" [{last_lost_err}]" if last_lost_err else ""
                        raise BridgeError(f"Lost contact with the Gemini tab while waiting for a reply (poll failed or tab closed).{detail}")
                    log(f"{qid}: lost contact with the Gemini tab (poll_state returned empty URL)")
                if a.resume_chat:
                    raise BridgeError("Gemini did not submit an answer in the saved conversation. Open that chat to inspect the turn.")
                if a.persistent_chat:
                    raise BridgeError("Gemini stopped without submitting an answer. Open the saved chat to inspect the turn.")
                if restarted and no_tools:
                    log(f"{qid}: Gemini reports it has no tools in this chat even after a retry.")
                    return 3
                if not restarted:
                    restarted = True
                    with inbox.lock(project):
                        st = inbox.read_state(project)
                        if qid in st.get("delivered", []):
                            st["delivered"].remove(qid)
                        _new_session_entry(st, qid, a.window)
                        inbox.write_state(project, st)
                    log(f"{qid}: the session has ended; opening a new chat")
                    if used_warm:
                        br.close(close_target=False)
                        release_warm_tab(owner=run_owner, discard=True)
                        used_warm, br = False, Browser(project, run_key=sess_key)
                    else:
                        br.run("tab", "close", check=False)
                    use_task = (a.mode == "task") if getattr(a, "mode", None) else bool(a.task)
                    url, _ = start_chat(br, project, qid, question, a.window, a.model, use_task, a.account,
                                        session_id=turn_sid, thought_level=getattr(a, "thought_level", None))
                    _record_chat_url(project, qid, url, a.window)
                    log(f"chat: {url}")
                    idle_checks = off_chat_checks = 0
                    last_hb = last_check = 0.0
                    thought_cursor = reply_cursor = last_status = ""
                    chat_stall_notified = False
                    poll_t0 = time.time()
        time.sleep(0.12)

    if used_warm:
        release_warm_tab(owner=run_owner, discard=True)
    log(f"{qid}: no answer within {a.timeout}s; it may still arrive at {inbox.state_dir(project) / 'answers' / f'{qid}.md'}")
    return 1


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("question", nargs="*")
    ap.add_argument("-C", "--project", default=".")
    ap.add_argument("--model", metavar="MODEL", help="model for a new chat (auto, helium, neon, carbon, or any discovered id/name)")
    ap.add_argument("--mode", choices=config.VALID_MODES, default=None, help="conversation mode (chat or task)")
    ap.add_argument("--thought-level", dest="thought_level", default=None, help="thinking level for Chat mode (e.g. low, medium, high)")
    ap.add_argument("--new", action="store_true")
    ap.add_argument("--resume-chat")
    ap.add_argument("--stop-if-busy", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--persistent-chat", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--session-id", default=os.environ.get("AGY_GEMINI_SESSION_ID", ""), help=argparse.SUPPRESS)
    ap.add_argument("--queue-only", "--inbox-only", dest="queue_only", action="store_true")
    ap.add_argument("--task", action="store_true")
    ap.add_argument("--window", type=float, default=10)
    ap.add_argument("--timeout", type=int, default=_env_int("AGY_GEMINI_TIMEOUT", 900))
    ap.add_argument("--account", default=account_default())
    ap.add_argument("--print-prompt", action="store_true")
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--prewarm", action="store_true")
    ap.add_argument("--drain-delete-queue", action="store_true")
    ap.add_argument("--max-items", type=int, default=None)
    a = ap.parse_args(argv)
    if a.resume_chat:
        if not chrome.conversation_id(a.resume_chat) or not a.account or a.window != 0 or a.queue_only:
            ap.error("--resume-chat requires a Gemini conversation URL, --account, and --window 0")
        a.new = a.persistent_chat = True
    if a.drain_delete_queue:
        def _log_delete_item(cid: str, ok: bool, status: str) -> None:
            log(f"delete {cid}: {'ok' if ok else 'failed'} ({status})")

        summary = chats.drain_delete_queue(max_items=a.max_items, on_item=_log_delete_item)
        log(
            f"drain summary: deleted={summary['deleted']} already_gone={summary['already_gone']} "
            f"failed={summary['failed']} dropped={summary['dropped']} "
            f"remaining={summary['remaining']} yielded={summary['yielded']}"
        )
        runner.prune_idle_browser()
        return 0
    if a.prewarm:
        prewarm_tab(account=a.account, sync=True)
        runner.prune_idle_browser()
        return 0
    if a.probe:
        print(json.dumps(probe_account(account=a.account, connector=connector_name())))
        return 0

    question = " ".join(a.question).strip() or sys.stdin.read().strip()
    if not question:
        ap.error("no question given")
    project = Path(a.project).resolve()
    if not project.is_dir():
        ap.error(f"{project} is not a folder")
    _project_arg(project)
    if not a.queue_only and not a.print_prompt:
        check_mcp_server()
    inbox.ensure_state(project)
    _ensure_git_exclude(project)

    t0 = time.time()
    qid, fresh, st = _prepare_question(project, question, a)
    if qid is None:
        return 4
    if a.print_prompt:
        print(prompt_text(project, qid, question, a.window, session_id=a.session_id))
        log(f"{qid}: paste into a Gemini chat with {connector_name()} enabled. Answer path: {project / config.STATE_FOLDER / 'answers' / (qid + '.md')}")
        return 0

    run_owner = os.environ.get("AGY_GEMINI_RUN_KEY") or f"pid-{os.getpid()}"
    sess_key = run_owner if a.window <= 0 else None
    if fresh:
        br, used_warm, prev = _open_or_reuse_chat(project, qid, question, a, run_owner, sess_key)
    else:
        used_warm, prev, br = False, {}, Browser(project, run_key=sess_key)
        open_chat = str((st.get("session") or {}).get("chat") or "")
        if (tid := chrome.find_open_chat_target(open_chat)):
            br.attach_target(tid)
        log(f"{qid}: queued for the open session ({open_chat})")
    try:
        return _poll_until_done(project, qid, question, a, br, used_warm, run_owner, sess_key, t0, prev)
    finally:
        config.unregister_active_tab(run_owner)
        br.close(close_target=(os.environ.get("AGY_GEMINI_INTERNAL_COMPACT") == "1"))


def main(argv: list[str] | None = None) -> int:
    utf8_stdio()
    try:
        return _main(argv)
    except BridgeError as e:
        log(f"error: {e}")
        return e.exit_code
    except (RuntimeError, OSError) as e:
        log(f"error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
