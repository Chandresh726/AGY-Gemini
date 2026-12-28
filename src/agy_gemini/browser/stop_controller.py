"""Stop-generation DOM controller for active Gemini tabs over CDP."""

from __future__ import annotations

import threading
import time

from agy_gemini.browser import cdp, launcher, tab_pool
from agy_gemini.core import accounts, config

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

_FIND_CONFIRM_CANCEL_BTN_JS = """(() => {
  const vis = el => {
    if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
    const st = getComputedStyle(el);
    if (st.visibility === 'hidden' || st.display === 'none' || parseFloat(st.opacity || '1') <= 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const direct = [...document.querySelectorAll(
    'response-generation-cancel-dialog button[data-test-id="confirm-cancel-button"], ' +
    '[role="dialog"] button[data-test-id="confirm-cancel-button"], ' +
    'mat-dialog-container button[data-test-id="confirm-cancel-button"]'
  )].find(vis);
  if (direct) return direct;
  const dialogs = [...document.querySelectorAll(
    'response-generation-cancel-dialog, [role="dialog"], [role="alertdialog"], [aria-modal="true"], mat-dialog-container'
  )].filter(vis);
  for (const dlg of dialogs) {
    const isCancelDlg = dlg.tagName.toLowerCase() === 'response-generation-cancel-dialog'
      || /cancel response generation/i.test(dlg.innerText || '');
    if (!isCancelDlg) continue;
    const btn = [...dlg.querySelectorAll('button')].find(b => {
      if (!vis(b)) return false;
      if ((b.getAttribute('data-test-id') || '').toLowerCase() === 'close-button') return false;
      const txt = (b.innerText || '').replace(/\\s+/g, ' ').trim();
      return /^(?:yes,?\\s*cancel|cancel(?:\\s+response)?|stop(?:\\s+generating)?|confirm)$/i.test(txt);
    });
    if (btn) return btn;
  }
  return null;
})"""

_CONFIRM_CANCEL_DIALOG_JS = f"""(() => {{
  const btn = {_FIND_CONFIRM_CANCEL_BTN_JS}();
  if (!btn) return false;
  btn.click();
  return true;
}})()"""

_IS_GENERATING_JS = f"(() => !!({_FIND_STOP_BTN_JS}() || {_FIND_CONFIRM_CANCEL_BTN_JS}()))()"

_STOP_GENERATION_JS = f"""(() => {{
  const confirmBtn = {_FIND_CONFIRM_CANCEL_BTN_JS}();
  if (confirmBtn) {{
    confirmBtn.click();
    return true;
  }}
  const btn = {_FIND_STOP_BTN_JS}();
  if (!btn) return false;
  btn.click();
  return true;
}})()"""

_POLL_OR_CONFIRM_STOP_JS = f"""(() => {{
  const confirmBtn = {_FIND_CONFIRM_CANCEL_BTN_JS}();
  if (confirmBtn) {{
    confirmBtn.click();
    return 'confirmed';
  }}
  return {_FIND_STOP_BTN_JS}() ? 'generating' : 'stopped';
}})()"""


def stop_generation_on_target(
    target_id: str,
    *,
    timeout: float = 4.0,
    settle_timeout: float = 8.0,
    abort: threading.Event | None = None,
    port: int | None = None,
    acct: accounts.AccountContext | str | None = None,
) -> bool:
    """Click Gemini's Stop button on a live tab over CDP, confirm any cancel dialog, and wait for generation to settle."""
    tid = (target_id or "").strip()
    if not tid or (abort is not None and abort.is_set()):
        return False
    ctx = accounts.resolve_account(acct) if acct is not None else None
    is_up = launcher.cdp_up(port=port, acct=ctx) if (port is not None or ctx is not None) else launcher.cdp_up()
    if not is_up:
        return False
    eff_port = port if port is not None else (ctx.cdp_port if ctx is not None else config.cdp_port())
    ws_url = cdp.find_target_ws(eff_port, tid, timeout=min(timeout, 2.0))
    if not ws_url or (abort is not None and abort.is_set()):
        return False
    sess = None
    try:
        sess = cdp.CDPSession(eff_port, tid, ws_url, timeout=timeout)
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
            state = sess.eval(_POLL_OR_CONFIRM_STOP_JS, timeout=min(timeout, 2.0))
            if state in ("stopped", False):
                return True
            if state == "confirmed":
                reclicked = False
                reclick_at = time.monotonic() + max(1.5, float(settle_timeout) / 2.0)
                continue
            if not reclicked and time.monotonic() >= reclick_at:
                reclicked = True
                if abort is not None and abort.is_set():
                    return False
                sess.eval(_STOP_GENERATION_JS, timeout=min(timeout, 2.0))
        if abort is not None and abort.is_set():
            return False
        return sess.eval(_POLL_OR_CONFIRM_STOP_JS, timeout=min(timeout, 2.0)) in ("stopped", False)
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
    port: int | None = None,
    acct: accounts.AccountContext | str | None = None,
) -> int:
    """Click Stop on any open Gemini tab matching ``target_id`` or ``chat_url``."""
    if abort is not None and abort.is_set():
        return 0
    ctx = accounts.resolve_account(acct) if acct is not None else None
    tids: list[str] = []
    if (tid := (target_id or "").strip()):
        tids.append(tid)
    cid = tab_pool.conversation_id(chat_url or "")
    if cid and (launcher.cdp_up(port=port, acct=ctx) if (port is not None or ctx is not None) else launcher.cdp_up()):
        pages = launcher.cdp_pages(port, acct=ctx) if (port is not None or ctx is not None) else launcher.cdp_pages()
        for p in pages:
            ptid = str(p.get("id") or "")
            if ptid and ptid not in tids and tab_pool.conversation_id(str(p.get("url") or "")) == cid:
                tids.append(ptid)
    stopped = 0
    for tid in tids:
        if abort is not None and abort.is_set():
            break
        kwargs: dict = {}
        if abort is not None:
            kwargs["abort"] = abort
        if port is not None:
            kwargs["port"] = port
        if ctx is not None:
            kwargs["acct"] = ctx
        ok = stop_generation_on_target(tid, **kwargs)
        if ok:
            stopped += 1
    return stopped
