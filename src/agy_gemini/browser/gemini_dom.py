"""Gemini web UI DOM selectors, self-contained JS snippets, mode-picker/dialog queries, and parsers."""

from __future__ import annotations

import json
import re
import time

from agy_gemini.core.config import mode_quota_message

COMPOSER_SELECTOR = (
    '.ql-editor,[role="textbox"][aria-label="Ask Gemini"],'
    '[role="textbox"][aria-label="Enter a prompt for Gemini"],'
    '[role="textbox"][aria-label*="Describe"]'
)
_COMPOSER_SELECTOR = COMPOSER_SELECTOR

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

SIGNED_OUT_JS = (
    'location.hostname === "accounts.google.com" || '
    '[...document.querySelectorAll("a,button")].some(e => /^sign in$/i.test((e.innerText || "").trim()))'
)
EDITOR_READY_JS = (
    f'!!document.querySelector({json.dumps(COMPOSER_SELECTOR)})'
    ' || location.hostname === "accounts.google.com"'
)
FOCUS_COMPOSER_JS = f"document.querySelector({json.dumps(COMPOSER_SELECTOR)})?.focus()"

VISIBLE_DIALOG_JS = (
    'const ds=[...document.querySelectorAll(\'[role="dialog"],[aria-modal="true"]\')].filter(el=>{'
    'const r=el.getBoundingClientRect(),s=getComputedStyle(el);'
    'return r.width>0&&r.height>0&&s.visibility!=="hidden"&&s.display!=="none"&&s.opacity!=="0";});'
    'const d=ds.length?ds[ds.length-1]:null;'
    'const h=d?.querySelector(\'h1,h2,h3,[role="heading"]\');'
    'const dialog=d?{heading:(h?.innerText||"").trim(),text:(d.innerText||"").trim().slice(0,240)}:null;'
)
BANNERS_JS = (
    'const banners=(typeof generating!=="undefined"&&generating)?[]:[...document.querySelectorAll(\'[role="alert"],[role="status"],'
    '.mat-mdc-snack-bar-container,.mdc-snackbar,[class*="toast"],[class*="banner"],[class*="limit"]\')]'
    '.filter(el=>{if(el.closest("header,nav"))return false;'
    'const r=el.getBoundingClientRect(),s=getComputedStyle(el);'
    'return r.width>0&&r.height>0&&s.visibility!=="hidden"&&s.display!=="none";})'
    '.map(el=>(el.innerText||"").trim()).filter(Boolean);'
)
DOM_CHARS_JS = (
    '(()=>{'
    'let n=0;'
    'for(const e of document.querySelectorAll("user-query,model-response"))n+=(e.textContent||"").length;'
    'return n;})()'
)

QUERY_PICKER_AND_DIALOG_JS = (
    '(()=>{'
    'const picker=[...document.querySelectorAll("button")].find(b=>{'
    'const a=(b.getAttribute("aria-label")||"").trim();'
    'if(!/^(?:Open mode picker|Selected model:)/i.test(a))return false;'
    'const r=b.getBoundingClientRect(),s=getComputedStyle(b);'
    'return r.width>0&&r.height>0&&s.visibility!=="hidden"&&s.display!=="none";});'
    'const pickerLabel=picker?(picker.getAttribute("aria-label")||"").trim():"";'
    'const menuOpen=!!document.querySelector(\'[role="menuitemradio"]\');'
    + VISIBLE_DIALOG_JS
    + 'return {pickerLabel,menuOpen,dialog};})()'
)

_READ_PICKER_MODES_JS = r'''(() => {
    const scoped = [...document.querySelectorAll('[role="menuitemradio"][data-mode-id]')];
    const els = scoped.length ? scoped : [...document.querySelectorAll('[role="menuitemradio"]')];
    return els.map(el => {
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
    });
})()'''

_READ_THINKING_LEVELS_JS = r'''(() => [...document.querySelectorAll('[role="menuitemradio"]:not([data-mode-id])')].map(el => {
    const labelEl = el.querySelector('.label-container .label, .label');
    const subEl = el.querySelector('.label-container .sublabel, .sublabel');
    const textLines = (el.innerText || '').split(/\n+/).map(s => s.trim()).filter(Boolean);
    return {
        label: (labelEl?.innerText || '').trim(),
        sublabel: (subEl?.innerText || '').trim(),
        text_lines: textLines,
        disabled: el.getAttribute('aria-disabled') === 'true' || el.hasAttribute('disabled'),
        checked: el.getAttribute('aria-checked') === 'true',
    };
}))()'''

_THINKING_LEVEL_MENU_RE = r'menuitem "[^"]*Thinking level[^"]*"'

_MODE_ID_RULES = (
    ("auto", lambda n: n == "auto"),
    ("neon", lambda n: "deeper analysis" in n),
    ("helium", lambda n: "everyday help" in n),
    ("carbon", lambda n: "code and complex" in n),
)

_TASK_SELECTED_JS = (
    '[...document.querySelectorAll("button[aria-pressed=true],[role=tab][aria-selected=true]")]'
    '.some(b => b.innerText.trim() === "Task") || /describe (a )?task/i.test('
    '(document.querySelector(".ql-editor,[role=\\"textbox\\"]")?.dataset?.placeholder || "")'
    ' || (document.querySelector(".ql-editor,[role=\\"textbox\\"]")?.getAttribute("aria-label") || ""))'
)

_CLICK_SEND_JS = (
    '(()=>{const b=document.querySelector(\'button[aria-label*="Send message"],button[aria-label="Send"]\');'
    'if(b&&!b.disabled&&b.getAttribute("aria-disabled")!=="true"){b.click();return true;}return false;})()'
)

_SUBMIT_STATE_JS_HEAD = (
    f'(()=>{{const ed=document.querySelector({json.dumps(COMPOSER_SELECTOR)});'
    'const composer=(ed?.innerText||"").trim();'
    'const generating=!!document.querySelector("button[aria-label*=\\"Stop\\"]");'
    'const sendBtn=document.querySelector(\'button[aria-label*="Send message"],button[aria-label="Send"]\');'
    'const canSend=!!(sendBtn&&!sendBtn.disabled&&sendBtn.getAttribute("aria-disabled")!=="true");'
)
_SUBMIT_STATE_JS_TAIL = (
    'const userQueryCount=document.querySelectorAll("user-query").length;'
    'return {url:location.href,composer,generating,canSend,userQueryCount,dialog,banners};})()'
)

_UPLOAD_READY_JS = (
    "(()=>{const hasPreview=!!document.querySelector('uploader-file-preview img,.file-preview img,"
    "[data-test-id*=\"image\"] img,img[src^=\"blob:\"],img[src^=\"data:image/\"],"
    "button[aria-label*=\"Remove file\"],button[aria-label*=\"Remove image\"],button[aria-label*=\"Remove attachment\"]');"
    "const busy=[...document.querySelectorAll('uploader-file-preview mat-progress-spinner,uploader-file-preview mat-progress-bar,.file-preview mat-progress-spinner')]"
    ".some(el=>{const r=el.getBoundingClientRect(),s=getComputedStyle(el);return r.width>0&&r.height>0&&s.visibility!=='hidden'&&s.display!=='none';});"
    "const sendBtn=[...document.querySelectorAll('button[aria-label=\"Send message\"],button.send-button')].find(b=>{const r=b.getBoundingClientRect();return r.width>0&&r.height>0;});"
    "return {hasPreview,busy,canSend:!!(sendBtn&&!sendBtn.disabled&&sendBtn.getAttribute('aria-disabled')!=='true')};})()"
)


def allow_click_js_body(prefer_all: bool) -> str:
    if prefer_all:
        return (
            'const btns=[...document.querySelectorAll("button")]'
            '.filter(b=>!b.disabled&&b.getAttribute("aria-disabled")!=="true");'
            'const txt=b=>(b.innerText||"").replace(/\\s+/g," ").trim();'
            'const allow=btns.filter(b=>/^(always allow|allow all|allow for this chat)$/i.test(txt(b))).pop()||'
            'btns.filter(b=>/^allow once$/i.test(txt(b))).pop()||'
            'btns.filter(b=>{'
            'if(!/^allow$/i.test(txt(b)))return false;'
            'let p=b.parentElement;'
            'for(let i=0;i<5&&p&&p!==document.body&&p!==document.documentElement;i++,p=p.parentElement){'
            'if([...p.querySelectorAll("button")].some(x=>x!==b&&/^don[\x27\u2019]t allow$/i.test(txt(x))))return true;'
            '}return false;}).pop();'
            'let allowed="";if(allow){allowed=txt(allow);allow.click();}'
        )
    return (
        'const allow=[...document.querySelectorAll("button")]'
        '.filter(b=>/^allow once$/i.test((b.innerText||"").trim())&&!b.disabled&&b.getAttribute("aria-disabled")!=="true").pop();'
        'let allowed="";if(allow){allowed=(allow.innerText||"").trim();allow.click();}'
    )


def poll_state_js(prefer_all: bool) -> str:
    return (
        '(()=>{' + allow_click_js_body(prefer_all)
        + 'const stopBtn=!!document.querySelector("button[aria-label*=\\"Stop\\"]");'
        'const busyEl=[...document.querySelectorAll("[aria-busy=\\"true\\"],mat-progress-bar")].some(el=>{'
        'if(el.closest("header,nav"))return false;'
        'const r=el.getBoundingClientRect(),s=getComputedStyle(el);'
        'return r.width>0&&r.height>0&&s.visibility!=="hidden"&&s.display!=="none";});'
        'const generating=stopBtn||busyEl;'
        'const thoughtEls=[...document.querySelectorAll("model-thoughts,.thought-content,.thinking-content")];'
        'const thought=(thoughtEls[thoughtEls.length-1]?.innerText||"").trim();'
        'const replyEls=[...document.querySelectorAll("message-content")];'
        'const reply=(replyEls[replyEls.length-1]?.innerText||"");'
        'const mrEls=[...document.querySelectorAll("model-response")];'
        'const status=(mrEls[mrEls.length-1]?.innerText||"").trim().split(/\\n+/)[0].slice(0,120);'
        + BANNERS_JS
        + 'return {url:location.href,allowed,generating,thought,reply,status,'
        'thoughtCount:thoughtEls.length,replyCount:replyEls.length,responseCount:mrEls.length,banners};})()'
    )


def query_picker_and_dialog(br) -> dict:
    """Lightweight DOM query returning the active picker label, menu-open flag, and visible dialog."""
    res = br.eval(QUERY_PICKER_AND_DIALOG_JS)
    if not isinstance(res, dict):
        return {"pickerLabel": "", "menuOpen": False, "dialog": None}
    return {
        "pickerLabel": str(res.get("pickerLabel") or ""),
        "menuOpen": bool(res.get("menuOpen")),
        "dialog": res.get("dialog") if isinstance(res.get("dialog"), dict) else None,
    }


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip())


def _norm_label(text: str) -> str:
    return _clean(str(text or "").replace("&", " and ")).lower()


def _read_picker_mode(snap: str) -> str:
    m = re.search(r'button "(?:Open mode picker, currently |Selected model: )([^"]+)"', snap)
    return m.group(1).strip() if m else ""


def _canonical_mode_id(label: str, model_name: str) -> str:
    norm = _norm_label(label)
    if norm == "auto":
        return "auto"
    if model_name:
        slug = re.sub(r"[^a-z0-9]+", "-", model_name.strip().lower()).strip("-")[:32]
        if slug:
            return slug
    for mid, pred in _MODE_ID_RULES:
        if pred(norm):
            return mid
    return re.sub(r"[^a-z0-9]+", "-", norm).strip("-")[:32] or "mode"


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
            "display_name": label if (is_auto or not model_name) else model_name,
            "locked": locked,
            **({"disabled": True} if disabled else {}),
            **({"has_lock": True} if has_lock else {}),
            **({"quota_message": quota} if quota else {}),
        })
    return catalog


def parse_thinking_levels(raw_items: list[dict]) -> list[dict[str, str]]:
    """Normalize raw Gemini Thinking level radio entries into ACP-ready dicts."""
    levels: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in raw_items or []:
        if not isinstance(raw, dict) or raw.get("disabled"):
            continue
        label, sublabel = _clean(raw.get("label")), _clean(raw.get("sublabel"))
        if not label:
            lines = [_clean(x) for x in (raw.get("text_lines") or []) if _clean(x)]
            if not lines:
                continue
            label = lines[0]
            sublabel = lines[1] if len(lines) > 1 and not sublabel else sublabel
        value = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")[:32]
        if not value or value in seen:
            continue
        seen.add(value)
        entry: dict[str, str] = {"value": value, "name": label}
        if sublabel:
            entry["description"] = sublabel
        levels.append(entry)
    return levels


def read_picker_modes(br, *, close_after: bool = True) -> list[dict]:
    """Open the Gemini mode picker and parse every model ``menuitemradio`` entry (read-only)."""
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


def read_picker_thinking_levels(br, *, close_after: bool = True) -> list[dict[str, str]]:
    """Open the Gemini mode picker, expand Thinking level if present, and parse its options."""
    btn = br.try_ref(_PICKER_BTN_RE, tries=10, delay=1.0)
    if not btn:
        return []
    br.run("click", btn)
    try:
        br.wait_fn("!!document.querySelector('[role=\"menuitemradio\"]')", 2500)
    except Exception:
        time.sleep(0.25)
    try:
        snap = br.run("snapshot", "-i")
        m_tl = re.search(_THINKING_LEVEL_MENU_RE + r'[^\n]*?\bref=(e\d+)', snap, re.I)
        if not m_tl:
            return []
        br.run("click", "@" + m_tl.group(1))
        try:
            br.wait_fn("!!document.querySelector('[role=\"menuitemradio\"]:not([data-mode-id])')", 2000)
        except Exception:
            time.sleep(0.3)
        raw = br.eval(_READ_THINKING_LEVELS_JS)
        return parse_thinking_levels(raw if isinstance(raw, list) else [])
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
    res = br.eval("(()=>{" + VISIBLE_DIALOG_JS + "return dialog;})()")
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


def _submit_state_js() -> str:
    return _SUBMIT_STATE_JS_HEAD + VISIBLE_DIALOG_JS + BANNERS_JS + _SUBMIT_STATE_JS_TAIL


def _is_google_verification_url(url: str) -> bool:
    return isinstance(url, str) and bool(re.match(_GOOGLE_VERIFICATION_URL, url))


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
    last_seen: list[str] = []
    activate = getattr(br, "activate_composer", None)
    for attempt in range(3):
        if callable(activate):
            activate()
        br.run("click", box)
        br.run("press", "Control+a")
        br.run("press", "Backspace")
        br.run("type", box, typed)
        conn_ref, seen = _find_connector_item(br, connector, tries=tries, delay=delay)
        if conn_ref:
            return conn_ref, seen
        if seen:
            last_seen = seen
        if seen and attempt >= 1:
            return None, seen
        if attempt < 2:
            br.run("press", "Escape", check=False)
            time.sleep(1.2 if not seen else 0.8)
    return None, last_seen


def _composer_has_connector(br, connector: str) -> bool | None:
    """Return True if composer contains a selected connector chip, False if missing, None if indeterminate."""
    eval_fn = getattr(br, "eval", None)
    if not callable(eval_fn):
        return None
    try:
        res = eval_fn(
            '(()=>{const e=document.querySelector(".ql-editor,[role=\\"textbox\\"],[contenteditable=\\"true\\"]");'
            'if(!e)return null;'
            'const chip=e.querySelector("[contenteditable=\\"false\\"],[data-mention],[class*=\\"mention\\"],[class*=\\"chip\\"]");'
            'return {hasChip:!!chip,chipText:chip?(chip.innerText||chip.textContent||"").trim():""};})()'
        )
    except Exception:
        return None
    if not isinstance(res, dict):
        return None
    if not bool(res.get("hasChip")):
        return False
    chip_text = str(res.get("chipText") or "").strip()
    return not chip_text or connector.casefold() in chip_text.casefold()


def _submit_state(br) -> dict:
    res = br.eval(_submit_state_js())
    if not isinstance(res, dict):
        return {"url": "", "composer": "", "generating": False, "canSend": False,
                "userQueryCount": None, "dialog": None, "banners": []}
    raw_uq = res.get("userQueryCount")
    uq_count = raw_uq if isinstance(raw_uq, int) and not isinstance(raw_uq, bool) else None
    return {
        "url": str(res.get("url") or ""), "composer": str(res.get("composer") or ""),
        "generating": bool(res.get("generating")), "canSend": bool(res.get("canSend")),
        "userQueryCount": uq_count,
        "dialog": res.get("dialog") if isinstance(res.get("dialog"), dict) else None,
        "banners": [str(x) for x in res["banners"]] if isinstance(res.get("banners"), list) else [],
    }


def _accepted(
    state: dict,
    *,
    resume_chat: bool,
    before_composer: str,
    before_user_queries: int | None = None,
) -> bool:
    if state.get("generating") or (not resume_chat and re.search(r"/app/[0-9a-f]+", state.get("url") or "")):
        return True
    if not resume_chat:
        return False
    cur_uq = state.get("userQueryCount")
    if before_user_queries is not None:
        return isinstance(cur_uq, int) and not isinstance(cur_uq, bool) and cur_uq > before_user_queries
    return bool(before_composer and state.get("url") and not state.get("composer"))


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
        f"(()=>{{const el=document.querySelector({json.dumps(COMPOSER_SELECTOR)})||document.activeElement;"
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
    has_end = br.eval(
        f"(()=>{{const el=document.querySelector({json.dumps(COMPOSER_SELECTOR)})||document.activeElement;"
        f"return !!(el&&(el.innerText||'').includes({json.dumps(marker)}));}})()"
    ) if marker else True
    if has_end is not True:
        br.activate_composer()
        br.run("keyboard", "inserttext", re.sub(r"\s*\n+\s*", " ", text))
        time.sleep(0.15)
