"""Stop-generation DOM controller for active Gemini tabs over CDP."""

from __future__ import annotations

import threading
import time

from agy_gemini.browser import cdp, launcher, tab_pool
from agy_gemini.core import config

_FIND_STOP_BTN_JS = """(() => {
  const sel = 'button[aria-label*="Stop"], button[aria-label*="stop"], button[data-test-id*="stop"], button.stop-button';
  const nonGenLabel = /stop\\s+(listening|speaking|reading|recording|dictation|audio|video)/i;
  const nonGenAnc = 'header, nav, model-response, message-content, audio, video';
  const visible = el => {
    if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
    if (el.closest(nonGenAnc)) return false;
    if (nonGenLabel.test(el.getAttribute('aria-label') || '')) return false;
    const st = getComputedStyle(el);
    if (st.visibility === 'hidden' || st.display === 'none' || parseFloat(st.opacity || '1') <= 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const editor = document.querySelector('.ql-editor,[role="textbox"][aria-label*="Gemini"],[contenteditable="true"],textarea');
  const composer = (editor && editor.closest('input-area-v2, .input-area-container, form, .text-input-field, [class*="input-area"]'))
    || document.querySelector('input-area-v2, .input-area-container, .text-input-field');
  if (composer) {
    const inComposer = [...composer.querySelectorAll(sel)].find(visible);
    if (inComposer) return inComposer;
    const iconNames = new Set(['stop', 'stop_circle', 'stop_circle_outline']);
    for (const btn of composer.querySelectorAll('button')) {
      if (!visible(btn)) continue;
      const icon = btn.querySelector('mat-icon, [fonticon]');
      if (!icon) continue;
      const name = (icon.getAttribute('fonticon') || icon.textContent || '').trim().toLowerCase();
      if (iconNames.has(name)) return btn;
    }
  }
  return [...document.querySelectorAll(sel)].find(visible) || null;
})"""

_IS_GENERATING_JS = f"(() => !!{_FIND_STOP_BTN_JS}())()"

_STOP_GENERATION_JS = f"""(() => {{
  const btn = {_FIND_STOP_BTN_JS}();
  if (!btn) return false;
  btn.click();
  return true;
}})()"""


def stop_generation_on_target(
    target_id: str,
    *,
    timeout: float = 4.0,
    settle_timeout: float = 5.0,
    abort: threading.Event | None = None,
) -> bool:
    """Click Gemini's Stop button on a live tab over CDP and wait for generation to settle."""
    tid = (target_id or "").strip()
    if not tid or (abort is not None and abort.is_set()) or not launcher.cdp_up():
        return False
    port = config.cdp_port()
    ws_url = cdp.find_target_ws(port, tid, timeout=min(timeout, 2.0))
    if not ws_url or (abort is not None and abort.is_set()):
        return False
    sess = None
    try:
        sess = cdp.CDPSession(port, tid, ws_url, timeout=timeout)
        if abort is not None and abort.is_set():
            return False
        clicked = bool(sess.eval(_STOP_GENERATION_JS, timeout=timeout))
        if not clicked:
            return False
        deadline = time.monotonic() + max(0.25, float(settle_timeout))
        reclicked = False
        reclick_at = time.monotonic() + max(0.5, float(settle_timeout) / 2.0)
        while time.monotonic() < deadline:
            if abort is not None and abort.is_set():
                return False
            time.sleep(0.25)
            if abort is not None and abort.is_set():
                return False
            if sess.eval(_IS_GENERATING_JS, timeout=min(timeout, 2.0)) is False:
                return True
            if not reclicked and time.monotonic() >= reclick_at:
                reclicked = True
                if abort is not None and abort.is_set():
                    return False
                sess.eval(_STOP_GENERATION_JS, timeout=min(timeout, 2.0))
        if abort is not None and abort.is_set():
            return False
        return sess.eval(_IS_GENERATING_JS, timeout=min(timeout, 2.0)) is False
    except (cdp.CDPError, OSError):
        return False
    finally:
        if sess is not None:
            sess.close(close_target=False)


def stop_chat_tabs(
    chat_url: str | None = None,
    *,
    target_id: str = "",
    abort: threading.Event | None = None,
) -> int:
    """Click Stop on any open Gemini tab matching ``target_id`` or ``chat_url``."""
    if abort is not None and abort.is_set():
        return 0
    tids: list[str] = []
    if (tid := (target_id or "").strip()):
        tids.append(tid)
    cid = tab_pool.conversation_id(chat_url or "")
    if cid and launcher.cdp_up():
        for p in launcher.cdp_pages():
            ptid = str(p.get("id") or "")
            if ptid and ptid not in tids and tab_pool.conversation_id(str(p.get("url") or "")) == cid:
                tids.append(ptid)
    stopped = 0
    for tid in tids:
        if abort is not None and abort.is_set():
            break
        ok = (
            stop_generation_on_target(tid, abort=abort)
            if abort is not None
            else stop_generation_on_target(tid)
        )
        if ok:
            stopped += 1
    return stopped
