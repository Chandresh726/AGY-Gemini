"""Gemini web UI DOM selectors, mode-picker catalog parsing, dialog detection, and limit parsers."""

from __future__ import annotations

import json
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

_READ_PICKER_MODES_JS = r'''(() => [...document.querySelectorAll('[role="menuitemradio"][data-mode-id]')].map(el => {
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


_READ_THINKING_LEVELS_JS = r'''(() => [...document.querySelectorAll('[role="menuitemradio"]:not([data-mode-id])')]
    .filter(el => el.getBoundingClientRect().width > 0)
    .map(el => {
        const lines = (el.innerText || '').split(/\n+/).map(s => s.trim()).filter(Boolean);
        const labelEl = el.querySelector('.label-container .label, .label');
        const subEl = el.querySelector('.label-container .sublabel, .sublabel');
        return {
            label: (labelEl?.innerText || lines[0] || '').trim(),
            sublabel: (subEl?.innerText || lines[1] || '').trim(),
            disabled: el.getAttribute('aria-disabled') === 'true' || el.hasAttribute('disabled'),
        };
    }))()'''


def parse_thinking_levels(raw_items: list[dict]) -> list[dict[str, str]]:
    """Normalize raw expanded Thinking level menu items into dynamic ACP select options."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in raw_items or []:
        if not isinstance(raw, dict) or raw.get("disabled"):
            continue
        label = _clean(raw.get("label"))
        if not label:
            continue
        val = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")
        if not val or val in seen:
            continue
        seen.add(val)
        out.append({"value": val, "name": label, "description": _clean(raw.get("sublabel"))})
    return out


def read_picker_thinking_levels(br, *, close_after: bool = True) -> list[dict[str, str]]:
    """Open mode picker, expand Thinking level if present, and parse options read-only."""
    btn = br.try_ref(_PICKER_BTN_RE, tries=5, delay=0.5)
    if not btn:
        return []
    br.run("click", btn)
    try:
        br.wait_fn("!!document.querySelector('[role=\"menuitemradio\"][data-mode-id]')", 2500)
    except Exception:
        time.sleep(0.25)
    try:
        status = br.eval(
            """(() => {
                const menu = [...document.querySelectorAll('gem-menu, [role="menu"]')].find(el => el.getBoundingClientRect().width > 0);
                if (!menu) return 'no-menu';
                const trig = [...menu.querySelectorAll('gem-menu-item[role="menuitem"], [role="menuitem"]')].find(el =>
                    !el.getAttribute('data-mode-id') && el.getBoundingClientRect().width > 0 && /^\\s*thinking level\\b/i.test(el.innerText || '')
                );
                if (!trig) return 'missing';
                if (trig.disabled || trig.hasAttribute('disabled') || trig.getAttribute('aria-disabled') === 'true') return 'disabled';
                if (trig.getAttribute('aria-expanded') !== 'true') trig.click();
                return 'ready';
            })()"""
        )
        if status != "ready":
            return []
        try:
            br.wait_fn(
                "!![...document.querySelectorAll('[role=\"menuitemradio\"]:not([data-mode-id])')].find(el => el.getBoundingClientRect().width > 0)",
                2000,
            )
        except Exception:
            time.sleep(0.25)
        raw = br.eval(_READ_THINKING_LEVELS_JS)
        return parse_thinking_levels(raw if isinstance(raw, list) else [])
    finally:
        if close_after:
            br.run("press", "Escape", check=False)


def _read_picker_thought_level(current: str, level_values: tuple[str, ...] = ("low", "medium", "high")) -> str:
    """Parse thinking level from picker button label; '' for Auto/unknown."""
    cur = _norm_label(current)
    if not cur or cur in ("auto", "gemini auto"):
        return ""
    alts = "|".join(re.escape(v.replace("_", " ")) for v in level_values if v)
    if alts and (m := re.search(rf"\b({alts})$", cur)):
        return m.group(1).replace(" ", "_")
    return "low" if "low" in level_values else (level_values[0] if level_values else "")


def _mode_matches(current: str, want: str, alias: str | None = None,
                  *, level_values: tuple[str, ...] = ("low", "medium", "high")) -> bool:
    if not current:
        return False
    cur = _norm_label(current)
    alts = "|".join(re.escape(v.replace("_", " ")) for v in level_values if v)
    base = re.sub(rf"\s+(?:{alts})$", "", cur) if alts else cur
    w = _norm_label(want)
    if cur == w or base == w:
        return True
    if alias:
        al = _norm_label(alias)
        return cur == al or cur.endswith(" " + al) or base == al or base.endswith(" " + al)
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


_TASK_SELECTED_JS = (
    '[...document.querySelectorAll("button[aria-pressed=true],[role=tab][aria-selected=true]")]'
    '.some(b => b.innerText.trim() === "Task") || /describe (a )?task/i.test('
    '(document.querySelector(".ql-editor,[role=\\"textbox\\"]")?.dataset?.placeholder || "")'
    ' || (document.querySelector(".ql-editor,[role=\\"textbox\\"]")?.getAttribute("aria-label") || ""))'
)

_COMPOSER_SELECTOR = (
    '.ql-editor,[role="textbox"][aria-label="Ask Gemini"],'
    '[role="textbox"][aria-label="Enter a prompt for Gemini"],'
    '[role="textbox"][aria-label*="Describe"]'
)

_CLICK_SEND_JS = (
    '(()=>{const b=document.querySelector(\'button[aria-label*="Send message"],button[aria-label="Send"]\');'
    'if(b&&!b.disabled&&b.getAttribute("aria-disabled")!=="true"){b.click();return true;}return false;})()'
)

_SUBMIT_STATE_JS_HEAD = (
    f'(()=>{{const ed=document.querySelector({json.dumps(_COMPOSER_SELECTOR)});'
    'const composer=(ed?.innerText||"").trim();'
    'const generating=!!document.querySelector("button[aria-label*=\\"Stop\\"]");'
    'const sendBtn=document.querySelector(\'button[aria-label*="Send message"],button[aria-label="Send"]\');'
    'const canSend=!!(sendBtn&&!sendBtn.disabled&&sendBtn.getAttribute("aria-disabled")!=="true");'
)
_SUBMIT_STATE_JS_TAIL = 'return {url:location.href,composer,generating,canSend,dialog,banners};})()'


def _submit_state_js() -> str:
    from agy_gemini.browser import chrome

    return _SUBMIT_STATE_JS_HEAD + chrome.VISIBLE_DIALOG_JS + chrome.BANNERS_JS + _SUBMIT_STATE_JS_TAIL

_UPLOAD_READY_JS = (
    "(()=>{const hasPreview=!!document.querySelector('uploader-file-preview img,.file-preview img,"
    "[data-test-id*=\"image\"] img,img[src^=\"blob:\"],img[src^=\"data:image/\"],"
    "button[aria-label*=\"Remove file\"],button[aria-label*=\"Remove image\"],button[aria-label*=\"Remove attachment\"]');"
    "const busy=[...document.querySelectorAll('uploader-file-preview mat-progress-spinner,uploader-file-preview mat-progress-bar,.file-preview mat-progress-spinner')]"
    ".some(el=>{const r=el.getBoundingClientRect(),s=getComputedStyle(el);return r.width>0&&r.height>0&&s.visibility!=='hidden'&&s.display!=='none';});"
    "const sendBtn=[...document.querySelectorAll('button[aria-label=\"Send message\"],button.send-button')].find(b=>{const r=b.getBoundingClientRect();return r.width>0&&r.height>0;});"
    "return {hasPreview,busy,canSend:!!(sendBtn&&!sendBtn.disabled&&sendBtn.getAttribute('aria-disabled')!=='true')};})()"
)


def _is_google_verification_url(url: str) -> bool:
    return bool(re.match(_GOOGLE_VERIFICATION_URL, url or ""))


def _find_connector_item(br, connector: str, tries: int = 12, delay: float = 0.25) -> tuple[str | None, list[str]]:
    pat = re.compile(rf'(?:menuitem|option) "{re.escape(connector)}"[^\n]*?\bref=(e\d+)', re.I)
    if tries > 1 and hasattr(br, "wait_fn"):
        try:
            br.wait_fn("!!document.querySelector('[role=\"menuitem\"],[role=\"option\"]')", 2500)
        except Exception:
            pass
    items: list[str] = []
    for i in range(tries):
        snap = br.run("snapshot", "-i")
        if (m := pat.search(snap)):
            return "@" + m.group(1), items
        items = list(dict.fromkeys(re.findall(r'(?:menuitem|option) "([^"]+)"', snap)))
        if i + 1 < tries:
            time.sleep(delay)
    return None, items


def _type_connector(br, box: str, connector: str, *, tries: int = 12, delay: float = 0.25) -> tuple[str | None, list[str]]:
    typed = "@" + (connector.split()[0] if connector.split() else connector)
    for attempt in range(2):
        br.run("click", box)
        br.run("press", "Control+a")
        br.run("press", "Backspace")
        br.run("type", box, typed)
        conn_ref, seen = _find_connector_item(br, connector, tries=tries, delay=delay)
        if conn_ref or seen or attempt == 1:
            return conn_ref, seen
        time.sleep(0.8)
    return None, []


def _submit_state(br) -> dict:
    res = br.eval(_submit_state_js())
    if not isinstance(res, dict):
        return {"url": "", "composer": "", "generating": False, "canSend": False, "dialog": None, "banners": []}
    return {
        "url": str(res.get("url") or ""), "composer": str(res.get("composer") or ""),
        "generating": bool(res.get("generating")), "canSend": bool(res.get("canSend")),
        "dialog": res.get("dialog") if isinstance(res.get("dialog"), dict) else None,
        "banners": [str(x) for x in res["banners"]] if isinstance(res.get("banners"), list) else [],
    }


def _accepted(state: dict, *, resume_chat: bool, before_composer: str) -> bool:
    return bool(state.get("generating") or (not resume_chat and re.search(r"/app/[0-9a-f]+", state.get("url") or ""))
                or (resume_chat and before_composer and not state.get("composer")))


def _prompt_still_in_composer(state: dict, marker: str) -> bool:
    comp = (state.get("composer") or "").strip()
    return bool(comp) and (not marker or marker in comp)


def _wait_for_upload_ready(br, timeout_s: float = 15.0) -> bool:
    deadline, seen = time.monotonic() + timeout_s, False
    while time.monotonic() < deadline:
        if isinstance(st := br.eval(_UPLOAD_READY_JS), dict):
            seen = seen or bool(st.get("hasPreview"))
            if seen and not st.get("busy") and st.get("canSend"):
                return True
        time.sleep(0.4)
    return seen


def _paste_prompt(br, text: str) -> None:
    paste_js = (
        f"(()=>{{const el=document.querySelector({json.dumps(_COMPOSER_SELECTOR)})||document.activeElement;"
        "if(!el||(!el.isContentEditable&&el.tagName!=='TEXTAREA'))return false;el.focus();"
        f"const dt=new DataTransfer();dt.setData('text/plain',{json.dumps(text)});"
        "el.dispatchEvent(new ClipboardEvent('paste',{clipboardData:dt,bubbles:true,cancelable:true}));return true;})()"
    )
    if br.eval(paste_js) is not True:
        br.activate_composer()
        br.run("keyboard", "inserttext", re.sub(r"\s*\n+\s*", " ", text))
    tail = next((ln.strip() for ln in reversed((text or "").splitlines()) if ln.strip()), "")
    marker = tail[-24:] if tail else ""
    time.sleep(0.05)
    has_end = br.eval(f"(()=>{{const el=document.querySelector({json.dumps(_COMPOSER_SELECTOR)})||document.activeElement;"
                      f"return !!(el&&(el.innerText||'').includes({json.dumps(marker)}));}})()") if marker else True
    if has_end is not True:
        br.activate_composer()
        br.run("keyboard", "inserttext", re.sub(r"\s*\n+\s*", " ", text))
        time.sleep(0.15)
