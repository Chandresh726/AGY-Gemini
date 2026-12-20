"""Gemini web UI DOM selectors, mode-picker catalog parsing, dialog detection, and limit parsers."""

from __future__ import annotations

import re
import time

from agy_gemini.core.config import mode_quota_message

_GOOGLE_VERIFICATION_URL = r"^https://(?:www\.)?google\.[^/]+/sorry(?:[/?#]|$)"
_PICKER_BTN_RE = r'button "(?:Open mode picker|Selected model:)'
_PROMPT_BOX_RE = r'textbox "(?:Enter a prompt for Gemini|Ask Gemini|Describe (?:a )?task)"'
_TASK_BTN_RE = r'(?:button|tab) "Task"'
_MAX_PASTE_BYTES = 60_000

USAGE_LIMIT = re.compile(
    r"reached (?:your|the) (?:[\w\s-]{0,30})?limit|usage limit|limit for\b"
    r"|try again (?:later|tomorrow|at\b|after\b|in\b)|switched to\b|upgrade to\b",
    re.I,
)
REPLY_LIMIT = re.compile(
    r"reached (?:your|the) (?:[\w\s-]{0,30})?limit|usage limit|try again (?:later|tomorrow)",
    re.I,
)

_READ_PICKER_MODES_JS = r'''(() => [...document.querySelectorAll('[role="menuitemradio"]')].map(el => {
    const labelEl = el.querySelector('.label-container .label, .label');
    const subEl = el.querySelector('.label-container .sublabel, .sublabel');
    const textLines = (el.innerText || '').split(/\n+/).map(s => s.trim()).filter(Boolean);
    const disabled = el.getAttribute('aria-disabled') === 'true' || el.hasAttribute('disabled');
    const hasLock = [...el.querySelectorAll('mat-icon')].some(ic =>
        ['lock', 'lock_outline', 'upgrade'].includes((ic.getAttribute('fonticon') || ic.getAttribute('data-mat-icon-name') || '').toLowerCase())
    );
    return {
        label: (labelEl?.innerText || '').trim(),
        sublabel: (subEl?.innerText || '').trim(),
        text_lines: textLines,
        disabled,
        has_lock: hasLock,
        locked: disabled || hasLock,
        checked: el.getAttribute('aria-checked') === 'true',
    };
}))()'''

_MODE_ID_RULES = (
    ("auto", lambda n: n == "auto"),
    ("deep", lambda n: "deeper analysis" in n),
    ("fast", lambda n: "everyday help" in n),
    ("code", lambda n: "code and complex" in n),
)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip())


def _norm_label(text: str) -> str:
    return _clean(str(text or "").replace("&", " and ")).lower()


def _read_picker_mode(snap: str) -> str:
    m = re.search(r'button "(?:Open mode picker, currently |Selected model: )([^"]+)"', snap)
    return m.group(1).strip() if m else ""


def _canonical_mode_id(label: str, model_name: str) -> str:
    norm = _norm_label(label)
    for mid, pred in _MODE_ID_RULES:
        if pred(norm):
            return mid
    return re.sub(r"[^a-z0-9]+", "-", (model_name or label).strip().lower()).strip("-")[:32] or "mode"


def parse_picker_modes(raw_items: list[dict]) -> list[dict]:
    """Normalize raw Gemini ``[role="menuitemradio"]`` entries into catalog dicts."""
    catalog: list[dict] = []
    seen: set[str] = set()
    for raw in raw_items or []:
        if not isinstance(raw, dict):
            continue
        label, sublabel = _clean(raw.get("label")), _clean(raw.get("sublabel"))
        if not label:
            lines = [_clean(x) for x in (raw.get("text_lines") or []) if _clean(x)]
            if not lines:
                continue
            label = lines[0]
            sublabel = lines[1] if len(lines) > 1 and not sublabel else sublabel
        is_auto = _norm_label(label) == "auto"
        locked = bool(raw.get("locked"))
        disabled = bool(raw.get("disabled"))
        has_lock = bool(raw.get("has_lock"))
        quota = mode_quota_message({"locked": locked, "disabled": disabled, "has_lock": has_lock, "sublabel": sublabel})
        model_name = sublabel if (sublabel and not is_auto and not quota and len(sublabel.split()) <= 2 and len(sublabel) <= 24) else ""
        mid = _canonical_mode_id(label, model_name)
        if mid in seen:
            continue
        seen.add(mid)
        catalog.append({
            "id": mid,
            "label": label,
            "sublabel": sublabel,
            "model_name": model_name,
            "display_name": label if (is_auto or not model_name) else f"{model_name} ({label})",
            "locked": locked,
            **({"disabled": True} if disabled else {}),
            **({"has_lock": True} if has_lock else {}),
            **({"quota_message": quota} if quota else {}),
        })
    return catalog


def read_picker_modes(br, *, close_after: bool = True) -> list[dict]:
    """Open the Gemini mode picker and parse every ``menuitemradio`` entry (read-only)."""
    btn = br.try_ref(_PICKER_BTN_RE, tries=10, delay=1.0)
    if not btn:
        return []
    br.run("click", btn)
    try:
        br.wait_fn("!!document.querySelector('[role=\"menuitemradio\"]')", 2500)
    except Exception:
        time.sleep(0.25)
    try:
        raw = br.eval(_READ_PICKER_MODES_JS)
        return parse_picker_modes(raw if isinstance(raw, list) else [])
    finally:
        if close_after:
            br.run("press", "Escape", check=False)


def _mode_matches(current: str, want: str, alias: str | None = None) -> bool:
    if not current:
        return False
    cur = _norm_label(current)
    if cur == _norm_label(want):
        return True
    if alias:
        al = _norm_label(alias)
        return cur == al or cur.endswith(" " + al)
    return False


def _visible_dialog(br) -> dict | None:
    from agy_gemini.browser import chrome

    res = br.eval("(()=>{" + chrome.VISIBLE_DIALOG_JS + "return dialog;})()")
    return res if isinstance(res, dict) else None


def _detect_upgrade_modal(snap: str, dialog: dict | None = None) -> tuple[bool, str | None]:
    not_now = re.search(r'button "Not now"[^\n]*?\bref=(e\d+)', snap, re.I)
    not_now_ref = "@" + not_now.group(1) if not_now else None
    found = bool(re.search(r'heading "Unlock\b[^"]*"', snap, re.I)) or (
        bool(re.search(r'button "Upgrade\b[^"]*"', snap, re.I)) and bool(not_now)
    )
    if not found and dialog:
        h, t = (dialog.get("heading") or "").strip(), (dialog.get("text") or "").strip()
        found = bool(re.match(r"^Unlock\b", h, re.I)) or (
            bool(re.search(r"\bUpgrade\b", t, re.I)) and bool(re.search(r"\bNot now\b", t, re.I))
        )
    return found, not_now_ref


def _dismiss_upgrade_modal(br, not_now_ref: str | None = None) -> None:
    if not_now_ref:
        br.run("click", not_now_ref, check=False)
        return
    clicked = br.eval(
        '(()=>{const b=[...document.querySelectorAll("button")]'
        '.find(b=>/^not now$/i.test((b.innerText||"").trim())&&!b.disabled);'
        'if(b){b.click();return true;}return false;})()'
    )
    if not clicked:
        br.run("press", "Escape", check=False)


def extract_limit_message(*texts: str, reply: str = "") -> str | None:
    """Return Gemini's limit sentence(s) from banners/toasts or a short reply, or None."""
    if reply and len(reply) < 400 and REPLY_LIMIT.search(reply):
        texts = (*texts, reply)
    for raw in texts:
        if not raw:
            continue
        matches = [
            part.strip()
            for line in raw.splitlines()
            if line.strip()
            for part in re.split(r"(?<=[.!?])\s+", line.strip())
            if part.strip() and USAGE_LIMIT.search(part.strip())
        ]
        if matches:
            return " ".join(matches[:2])[:240]
    return None
