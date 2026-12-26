"""Pure-stdlib Chrome DevTools Protocol (CDP) WebSocket client for local Chromium."""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import socket
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from agy_gemini.core import config

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MOD_BITS = {"alt": 1, "control": 2, "ctrl": 2, "meta": 4, "cmd": 4, "command": 4, "shift": 8}
_KEY_MAP: dict[str, tuple[str, str, int, str]] = {
    "enter": ("Enter", "Enter", 13, "\r"),
    "escape": ("Escape", "Escape", 27, ""),
    "backspace": ("Backspace", "Backspace", 8, ""),
    "tab": ("Tab", "Tab", 9, ""),
    "arrowdown": ("ArrowDown", "ArrowDown", 40, ""),
    "arrowup": ("ArrowUp", "ArrowUp", 38, ""),
    "space": (" ", "Space", 32, " "),
}

_SNAPSHOT_JS = r"""(() => {
    const refs = {}, lines = [], seen = new Set(); let idx = 0;
    const sel = 'button,[role="button"],[role="tab"],[role="menuitem"],[role="menuitemradio"],[role="option"],[role="textbox"],.ql-editor,textarea,input:not([type="hidden"]),a[href]';
    const isVis = (el) => { const r = el.getBoundingClientRect(); if (r.width <= 0 || r.height <= 0) return false; const s = getComputedStyle(el); return s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0'; };
    const roleOf = (el) => {
        const r = (el.getAttribute('role') || '').trim().toLowerCase(); if (r) return r;
        const tag = el.tagName.toLowerCase();
        if (tag === 'button') return 'button';
        if (tag === 'a') return 'link';
        if (tag === 'textarea' || el.classList.contains('ql-editor') || el.isContentEditable) return 'textbox';
        if (tag === 'input') { const t = (el.type || 'text').toLowerCase(); return t === 'checkbox' || t === 'radio' ? t : (t === 'submit' || t === 'button' ? 'button' : 'textbox'); }
        return 'generic';
    };
    const nameOf = (el) => {
        const aria = (el.getAttribute('aria-label') || '').trim(); if (aria) return aria;
        const lby = (el.getAttribute('aria-labelledby') || '').trim();
        if (lby) { const txt = lby.split(/\s+/).map(id => (document.getElementById(id)?.innerText || '').trim()).filter(Boolean).join(' '); if (txt) return txt; }
        const ph = (el.getAttribute('placeholder') || el.getAttribute('data-placeholder') || '').trim(); if (ph) return ph;
        return (el.innerText || el.textContent || el.value || '').replace(/\s+/g, ' ').trim() || (el.getAttribute('title') || '').trim();
    };
    for (const el of document.querySelectorAll(sel)) {
        if (seen.has(el) || !isVis(el)) continue;
        seen.add(el);
        const ref = 'e' + (++idx);
        refs[ref] = el;
        lines.push(`${roleOf(el)} "${nameOf(el).replace(/"/g, "'").slice(0, 180)}" [ref=${ref}]`);
    }
    window.__agygRefs = refs;
    return lines.join('\n');
})()"""


class CDPError(RuntimeError):
    """Raised when a CDP command fails or the WebSocket disconnects."""


def cdp_http(port: int, path: str, *, method: str = "GET", timeout: float = 5.0):
    """Send a local no-proxy HTTP request to Chromium's CDP JSON endpoint."""
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    with config.opener_for_url(req.full_url, bypass_proxy=True).open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw) if raw.strip().startswith(("{", "[")) else raw


def _create_background_tab(port: int, url: str, timeout: float) -> tuple[str, str] | None:
    """Create a new Chromium tab in the background via browser-level CDP ``Target.createTarget``."""
    try:
        ver = cdp_http(port, "/json/version", timeout=min(timeout, 5.0))
        browser_ws = str(ver.get("webSocketDebuggerUrl") or "") if isinstance(ver, dict) else ""
        if not browser_ws:
            return None
        ws = _WebSocket(browser_ws, timeout=min(timeout, 10.0))
        try:
            ws.send_text(json.dumps({
                "id": 1,
                "method": "Target.createTarget",
                "params": {"url": url, "background": True},
            }))
            deadline = time.monotonic() + min(timeout, 10.0)
            target_id = ""
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                raw = ws.recv_text(timeout=remaining)
                try:
                    data = json.loads(raw)
                except ValueError:
                    continue
                if data.get("id") != 1:
                    continue
                if "error" in data:
                    return None
                res = data.get("result")
                target_id = str(res.get("targetId") or "") if isinstance(res, dict) else ""
                break
        finally:
            ws.close()
        if not target_id:
            return None
        for _ in range(10):
            if (ws_url := find_target_ws(port, target_id, timeout=min(timeout, 5.0))):
                return target_id, ws_url
            time.sleep(0.1)
    except (CDPError, OSError, ValueError):
        return None
    return None


def create_tab(port: int, url: str, timeout: float = 15.0, *, background: bool = False) -> tuple[str, str]:
    """Open a new Chromium tab via CDP and return ``(target_id, ws_url)``."""
    if background and (hit := _create_background_tab(port, url, timeout)):
        return hit
    quoted = urllib.parse.quote(url, safe=":/?&=%#+-,._~")
    last_err: Exception | None = None
    for method in ("PUT", "GET"):
        try:
            data = cdp_http(port, f"/json/new?{quoted}", method=method, timeout=timeout)
            if isinstance(data, dict) and data.get("id") and data.get("webSocketDebuggerUrl"):
                return str(data["id"]), str(data["webSocketDebuggerUrl"])
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code != 405:
                break
        except (OSError, ValueError) as exc:
            last_err = exc
            break
    safe_url = urllib.parse.urlsplit(url)._replace(query="", fragment="").geturl()
    raise CDPError(f"CDP create_tab failed for {safe_url}: {last_err}")


def find_target_ws(port: int, target_id: str, timeout: float = 5.0) -> str | None:
    if not target_id:
        return None
    try:
        pages = cdp_http(port, "/json/list", timeout=timeout)
    except (OSError, ValueError):
        return None
    if isinstance(pages, list):
        for page in pages:
            if isinstance(page, dict) and str(page.get("id") or "") == target_id:
                return str(page.get("webSocketDebuggerUrl") or "") or None
    return None


def close_tab(port: int, target_id: str, timeout: float = 3.0) -> bool:
    if not target_id:
        return False
    try:
        cdp_http(port, f"/json/close/{target_id}", timeout=timeout)
        return True
    except (OSError, ValueError):
        return False


def _xor_mask(payload: bytes, mask: bytes) -> bytes:
    n = len(payload)
    if not n:
        return b""
    rep = (mask * ((n + 3) // 4))[:n]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(rep, "big")).to_bytes(n, "big")


class _WebSocket:
    """Minimal synchronous RFC 6455 client for local ws:// CDP sockets."""

    def __init__(self, ws_url: str, timeout: float = 15.0) -> None:
        parsed = urllib.parse.urlsplit(ws_url)
        if parsed.scheme != "ws":
            raise CDPError(f"unsupported WebSocket scheme: {ws_url}")
        host, port = parsed.hostname or "127.0.0.1", parsed.port or 80
        path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        self._sock.sendall((
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii"))
        end = -1
        while end < 0:
            chunk = self._sock.recv(4096)
            if not chunk or len(self._buf) > 65536:
                self.close()
                raise CDPError("WebSocket handshake failed")
            self._buf.extend(chunk)
            end = self._buf.find(b"\r\n\r\n")
        raw_headers = bytes(self._buf[:end]).decode("latin-1")
        del self._buf[:end + 4]
        expected = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
        if " 101 " not in raw_headers.splitlines()[0] or expected not in raw_headers:
            self.close()
            raise CDPError(f"WebSocket handshake rejected: {raw_headers.splitlines()[0]}")

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise CDPError("WebSocket closed unexpectedly")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        self._sock.sendall(bytes(header) + _xor_mask(payload, mask))

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self, timeout: float = 30.0) -> str:
        deadline = time.monotonic() + max(0.05, float(timeout))
        fragments: list[bytes] = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"WebSocket recv timed out after {timeout:.1f}s")
            self._sock.settimeout(remaining)
            b1, b2 = self._read_exact(2)
            fin, opcode, masked, length = bool(b1 & 0x80), b1 & 0x0F, bool(b2 & 0x80), b2 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", self._read_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", self._read_exact(8))
            mask = self._read_exact(4) if masked else b""
            payload = self._read_exact(length) if length else b""
            if masked:
                payload = _xor_mask(payload, mask)
            if opcode == 0x8:
                raise CDPError("WebSocket closed by Chromium")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            fragments.append(payload)
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self) -> None:
        for fn in (lambda: self._send_frame(0x8, b""), self._sock.close):
            try:
                fn()
            except OSError:
                pass


class CDPSession:
    """Persistent CDP WebSocket session attached to a single Chromium tab."""

    def __init__(self, port: int, target_id: str, ws_url: str, timeout: float = 15.0) -> None:
        self.port, self.target_id, self.ws_url = port, target_id, ws_url
        self._ws = _WebSocket(ws_url, timeout=timeout)
        self._seq = 0
        self._closed = False

    def close(self, *, close_target: bool = False) -> None:
        if not self._closed:
            self._closed = True
            self._ws.close()
        if close_target and self.target_id:
            close_tab(self.port, self.target_id)

    def reconnect(self, timeout: float = 10.0) -> bool:
        ws_url = find_target_ws(self.port, self.target_id, timeout=min(timeout, 5.0))
        if not ws_url:
            return False
        if not self._closed:
            self.close(close_target=False)
        try:
            self._ws = _WebSocket(ws_url, timeout=timeout)
        except (CDPError, OSError):
            return False
        self.ws_url, self._closed = ws_url, False
        return True

    def _send_once(self, method: str, params: dict | None, timeout: float) -> dict:
        if self._closed:
            raise CDPError("CDP session is closed")
        self._seq += 1
        req_id = self._seq
        msg: dict = {"id": req_id, "method": method, **({"params": params} if params else {})}
        try:
            self._ws.send_text(json.dumps(msg))
        except OSError as exc:
            self.close()
            raise CDPError(f"CDP send {method} failed: {exc}") from exc
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.close()
                raise CDPError(f"CDP {method}: timed out after {timeout:.0f}s")
            try:
                raw = self._ws.recv_text(timeout=remaining)
            except (TimeoutError, socket.timeout):
                self.close()
                raise CDPError(f"CDP {method}: timed out after {timeout:.0f}s") from None
            except (CDPError, OSError) as exc:
                self.close()
                raise exc if isinstance(exc, CDPError) else CDPError(f"CDP recv {method} failed: {exc}") from exc
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            if data.get("id") != req_id:
                continue
            if "error" in data:
                err = data["error"]
                raise CDPError(f"CDP {method}: {err.get('message') if isinstance(err, dict) else err}")
            res = data.get("result")
            return res if isinstance(res, dict) else {}

    def send(self, method: str, params: dict | None = None, timeout: float = 30.0, *, retry: bool = False) -> dict:
        for attempt in range(2 if retry else 1):
            if self._closed and not (retry and self.reconnect(timeout=min(timeout, 10.0))):
                raise CDPError("CDP session is closed")
            try:
                return self._send_once(method, params, timeout)
            except CDPError:
                if attempt == 0 and retry and self._closed and self.reconnect(timeout=min(timeout, 10.0)):
                    continue
                raise
        raise CDPError("CDP session is closed")

    def eval(self, js: str, *, timeout: float = 30.0, await_promise: bool = True, retry: bool = False):
        res = self.send(
            "Runtime.evaluate",
            {"expression": js, "returnByValue": True, "awaitPromise": await_promise},
            timeout=timeout,
            retry=retry,
        )
        if "exceptionDetails" in res:
            exc = res["exceptionDetails"]
            raise CDPError(f"JS exception: {exc.get('text') or exc}")
        obj = res.get("result")
        return obj.get("value") if isinstance(obj, dict) else None

    def wait_fn(self, js: str, timeout_ms: int, interval_s: float = 0.15, *, label: str = "") -> None:
        end = time.monotonic() + timeout_ms / 1000.0
        last_err = ""
        while True:
            try:
                if self.eval(js, timeout=min(max(0.5, end - time.monotonic()), 10.0), await_promise=False, retry=True):
                    return
            except CDPError as exc:
                last_err = str(exc)
            if time.monotonic() >= end:
                detail = ": ".join(p for p in (label, last_err) if p)
                raise RuntimeError(f"CDP wait_fn timed out after {timeout_ms / 1000:.0f}s" + (f" ({detail})" if detail else ""))
            time.sleep(interval_s)

    def get_url(self) -> str:
        return str(self.eval("location.href", timeout=10.0, await_promise=False, retry=True) or "")

    def bring_to_front(self) -> None:
        try:
            self.send("Page.bringToFront", timeout=5.0, retry=True)
        except CDPError:
            pass

    def set_focus_emulation(self, enabled: bool = True) -> bool:
        try:
            self.send("Emulation.setFocusEmulationEnabled", {"enabled": bool(enabled)}, timeout=5.0, retry=False)
            return True
        except CDPError:
            return False

    def _move_to_bottom_left_if_top_left(self, wid: int, bounds: dict, work_area: tuple[int, int, int, int] | None) -> None:
        if not work_area or bounds.get("windowState") not in (None, "normal"):
            return
        wa_left, wa_top, _wa_right, wa_bottom = work_area
        cur_left, cur_top = bounds.get("left"), bounds.get("top")
        if cur_left is None or cur_top is None or cur_left > wa_left + 16 or cur_top > wa_top + 16:
            return
        height = int(bounds.get("height") or 600)
        new_top = max(int(wa_top), int(wa_bottom) - max(1, height))
        if int(cur_left) == int(wa_left) and int(cur_top) == new_top:
            return
        self.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"left": int(wa_left), "top": new_top}}, timeout=5.0, retry=False)

    def minimize_window(self, *, work_area: tuple[int, int, int, int] | None = None) -> bool:
        try:
            info = self.send("Browser.getWindowForTarget", timeout=5.0, retry=False)
            wid = info.get("windowId") if isinstance(info, dict) else None
            bounds = info.get("bounds") if isinstance(info, dict) else None
            if wid is not None and isinstance(bounds, dict):
                self._move_to_bottom_left_if_top_left(wid, bounds, work_area)
                if bounds.get("windowState") != "minimized":
                    self.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "minimized"}}, timeout=5.0, retry=False)
            return True
        except CDPError:
            return False

    def position_window_bottom_left(self, *, work_area: tuple[int, int, int, int] | None = None) -> bool:
        """Ensure the window is in ``normal`` state at bottom-left without bringing it to the foreground."""
        try:
            info = self.send("Browser.getWindowForTarget", timeout=5.0, retry=False)
            wid = info.get("windowId") if isinstance(info, dict) else None
            bounds = info.get("bounds") if isinstance(info, dict) else None
            if wid is not None and isinstance(bounds, dict):
                if bounds.get("windowState") == "minimized":
                    self.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "normal"}}, timeout=5.0, retry=False)
                    bounds = {**bounds, "windowState": "normal"}
                self._move_to_bottom_left_if_top_left(wid, bounds, work_area)
            return True
        except CDPError:
            return False

    def restore_window(self, *, work_area: tuple[int, int, int, int] | None = None) -> bool:
        try:
            info = self.send("Browser.getWindowForTarget", timeout=5.0, retry=False)
            wid = info.get("windowId") if isinstance(info, dict) else None
            bounds = info.get("bounds") if isinstance(info, dict) else None
            if wid is not None and isinstance(bounds, dict):
                if bounds.get("windowState") == "minimized":
                    self.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "normal"}}, timeout=5.0, retry=False)
                    bounds = {**bounds, "windowState": "normal"}
                self._move_to_bottom_left_if_top_left(wid, bounds, work_area)
            self.bring_to_front()
            return True
        except CDPError:
            self.bring_to_front()
            return False

    def snapshot(self) -> str:
        return str(self.eval(_SNAPSHOT_JS, timeout=15.0, await_promise=False, retry=True) or "")

    def _click_element_center(self, js: str, err_msg: str) -> None:
        pt = self.eval(js, timeout=10.0, await_promise=False, retry=True)
        if not isinstance(pt, dict):
            raise RuntimeError(err_msg)
        x, y = float(pt["x"]), float(pt["y"])
        self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        for ev in ("mousePressed", "mouseReleased"):
            self.send("Input.dispatchMouseEvent", {"type": ev, "x": x, "y": y, "button": "left", "clickCount": 1})

    def click(self, ref: str) -> None:
        key = ref.lstrip("@")
        js = (
            f"(()=>{{const el=window.__agygRefs&&window.__agygRefs[{json.dumps(key)}];"
            "if(!el||!el.isConnected)return null;el.scrollIntoView({block:'center',inline:'center'});"
            "const r=el.getBoundingClientRect();return r.width>0&&r.height>0?{x:r.left+r.width/2,y:r.top+r.height/2}:null;})()"
        )
        self._click_element_center(js, f"CDP click: ref {ref!r} not found or not visible")

    def click_text(self, text: str) -> None:
        js = (
            f"(()=>{{const want={json.dumps(text.strip().lower())};let hit=null;"
            r"for(const el of document.querySelectorAll('button,[role=menuitemradio],[role=menuitem],[role=option],[role=button],a,span,div')){"
            r"const t=(el.innerText||'').replace(/\s+/g,' ').trim().toLowerCase();if(!t||!t.includes(want))continue;"
            "const r=el.getBoundingClientRect();if(r.width<=0||r.height<=0)continue;"
            "const s=getComputedStyle(el);if(s.visibility==='hidden'||s.display==='none')continue;"
            "if(!hit||t.length<hit.t.length)hit={el,t};}"
            "if(!hit)return null;hit.el.scrollIntoView({block:'center',inline:'center'});"
            "const r=hit.el.getBoundingClientRect();return {x:r.left+r.width/2,y:r.top+r.height/2};})()"
        )
        self._click_element_center(js, f"CDP click_text: text {text!r} not found")

    def press(self, key_spec: str) -> None:
        parts = [p.strip() for p in key_spec.split("+") if p.strip()]
        key_part = parts[-1] if parts else key_spec
        modifiers = 0
        for mod in parts[:-1]:
            modifiers |= _MOD_BITS.get(mod.lower(), 0)
        low = key_part.lower()
        if low in _KEY_MAP:
            key, code, vk, text = _KEY_MAP[low]
        elif len(key_part) == 1:
            key, code, vk, text = key_part, (f"Key{key_part.upper()}" if key_part.isalpha() else ""), ord(key_part.upper()), ("" if modifiers else key_part)
        else:
            key, code, vk, text = key_part, key_part, 0, ""
        down: dict = {"type": "rawKeyDown" if modifiers else "keyDown", "key": key, "modifiers": modifiers}
        if code:
            down["code"] = code
        if vk:
            down["windowsVirtualKeyCode"] = down["nativeVirtualKeyCode"] = vk
        if text and not modifiers:
            down["text"] = down["unmodifiedText"] = text
        self.send("Input.dispatchKeyEvent", down)
        if key.lower() == "a" and modifiers == 2:
            self.eval("document.execCommand('selectAll')", timeout=5.0, await_promise=False)
        up = {k: v for k, v in down.items() if k not in ("text", "unmodifiedText")}
        up["type"] = "keyUp"
        self.send("Input.dispatchKeyEvent", up)

    def insert_text(self, text: str) -> None:
        self.send("Input.insertText", {"text": text})

    def type_into(self, ref: str, text: str) -> None:
        self.click(ref)
        if len(text) <= 64:
            for ch in text:
                self.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": ch, "text": ch, "unmodifiedText": ch})
                self.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": ch})
        else:
            self.insert_text(text)

    def _paste_files_fallback(self, valid: list[str]) -> bool:
        items: list[dict] = []
        for fp in valid:
            try:
                raw = Path(fp).read_bytes()
            except OSError:
                continue
            if len(raw) <= 20 * 1024 * 1024:
                items.append({
                    "name": os.path.basename(fp),
                    "mime": mimetypes.guess_type(fp)[0] or "application/octet-stream",
                    "b64": base64.b64encode(raw).decode("ascii"),
                })
        if not items:
            return False
        js = (
            f"(()=>{{const items={json.dumps(items)};"
            "const el=document.querySelector('.ql-editor,[contenteditable=true],textarea')||document.activeElement;"
            "if(!el)return false;el.focus();const dt=new DataTransfer();"
            "for(const it of items){const bin=atob(it.b64),arr=new Uint8Array(bin.length);"
            "for(let i=0;i<bin.length;i++)arr[i]=bin.charCodeAt(i);dt.items.add(new File([arr],it.name,{type:it.mime}));}"
            "el.dispatchEvent(new ClipboardEvent('paste',{clipboardData:dt,bubbles:true,cancelable:true}));return true;})()"
        )
        return self.eval(js, timeout=20.0, await_promise=False, retry=True) is True

    def set_file_input(self, paths: list[str]) -> bool:
        valid = [os.path.abspath(str(p)) for p in (paths or []) if p and os.path.isfile(str(p))]
        if not valid:
            return False
        img_exts = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
        media_exts = img_exts | {".mp4", ".webm", ".mov"}
        prefer_media = all(os.path.splitext(fp)[1].lower() in media_exts for fp in valid)
        prefer_image = all(os.path.splitext(fp)[1].lower() in img_exts for fp in valid)
        self.send("DOM.enable", timeout=10.0, retry=True)
        sels = ["input[type=file][accept*=image]", "input[type=file]"] if prefer_media else ["input[type=file]:not([accept*=image])", "input[type=file]"]
        find_js = (
            f"(()=>{{const sels={json.dumps(sels)};const findIn=(r,s)=>{{const h=r.querySelector(s);if(h)return h;"
            "for(const e of r.querySelectorAll('*'))if(e.shadowRoot){const x=findIn(e.shadowRoot,s);if(x)return x;}return null;};"
            "for(const s of sels){const h=findIn(document,s);if(h)return h;}return null;})()"
        )
        obj_id = (self.send("Runtime.evaluate", {"expression": find_js, "returnByValue": False}, timeout=10.0, retry=True).get("result") or {}).get("objectId")
        if obj_id:
            try:
                node_id = int((self.send("DOM.requestNode", {"objectId": obj_id}, timeout=10.0)).get("nodeId") or 0)
                if node_id:
                    self.send("DOM.setFileInputFiles", {"nodeId": node_id, "files": valid}, timeout=15.0)
                    return True
            except CDPError:
                if not prefer_image:
                    raise
            finally:
                try:
                    self.send("Runtime.releaseObject", {"objectId": obj_id}, timeout=5.0)
                except CDPError:
                    pass
        return self._paste_files_fallback(valid) if prefer_image else False
