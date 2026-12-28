"""Private file I/O, env-file parsing, JSON helpers, log rotation, and HTTP health checks."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_ENV_FILE_CACHE: dict[str, tuple[int, int, dict[str, str]]] = {}
_ENV_FILE_CACHE_LOCK = threading.Lock()
_CONFIG_KEY_RE = re.compile(r"AGY_GEMINI_[A-Z][A-Z0-9_]*")

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_DEFAULT_OPENER = urllib.request.build_opener()


# ---------------------------------------------------------------- env files
def valid_config_key(key: str) -> bool:
    return bool(_CONFIG_KEY_RE.fullmatch(key or ""))


def read_env_file(path: Path | str) -> dict[str, str]:
    """Read KEY=VALUE lines ('#' comments, optional 'export ', optional quotes, ~ and $VARS)."""
    p = Path(path).expanduser()
    key_str = str(p)
    try:
        st = p.stat()
    except OSError:
        with _ENV_FILE_CACHE_LOCK:
            _ENV_FILE_CACHE.pop(key_str, None)
        return {}
    with _ENV_FILE_CACHE_LOCK:
        cached = _ENV_FILE_CACHE.get(key_str)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return dict(cached[2])
    out: dict[str, str] = {}
    try:
        text = p.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        with _ENV_FILE_CACHE_LOCK:
            _ENV_FILE_CACHE.pop(key_str, None)
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = (x.strip() for x in line.split("=", 1))
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
            out[k] = os.path.expandvars(os.path.expanduser(v))
    with _ENV_FILE_CACHE_LOCK:
        _ENV_FILE_CACHE[key_str] = (st.st_mtime_ns, st.st_size, out)
    return dict(out)


def update_env_file(path: Path | str, updates: dict[str, str | None]) -> Path:
    """Atomically set (str) or remove (None) KEY=VALUE entries in an env file."""
    target = Path(path).expanduser()
    try:
        existing = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        existing = ""
    pending = dict(updates)
    replaced: set[str] = set()
    new_lines: list[str] = []
    for line in existing.splitlines():
        matched = next((k for k in pending if re.match(rf"^\s*(?:export\s+)?{re.escape(k)}\s*=", line)), None)
        if matched is not None:
            if matched not in replaced and pending[matched] is not None:
                new_lines.append(f"{matched}={pending[matched]}")
            replaced.add(matched)
        else:
            new_lines.append(line)
    for k, v in pending.items():
        if k not in replaced and v is not None:
            new_lines.append(f"{k}={v}")
    write_private(target, ("\n".join(new_lines) + "\n") if new_lines else "")
    with _ENV_FILE_CACHE_LOCK:
        _ENV_FILE_CACHE.pop(str(target), None)
    return target


# ---------------------------------------------------------------- HTTP & URI helpers
def is_loopback_url(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def opener_for_url(url: str, *, bypass_proxy: bool | None = None) -> urllib.request.OpenerDirector:
    if bypass_proxy is None:
        bypass_proxy = is_loopback_url(url)
    return _NO_PROXY_OPENER if bypass_proxy else _DEFAULT_OPENER


def file_uri_to_path(uri: str) -> str:
    raw = urllib.parse.unquote(urllib.parse.urlsplit(uri).path or "")
    if re.match(r"^/[A-Za-z]:[\\/]", raw):
        raw = raw[1:]
    return os.path.normpath(raw) if raw else ""


def http_get(url: str, timeout: float = 3.0, *, bypass_proxy: bool = True) -> tuple[int, str]:
    """GET a URL; returns (status_code, body) or (0, error message)."""
    opener = opener_for_url(url, bypass_proxy=bypass_proxy)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "agy-gemini"})
        with opener.open(req, timeout=timeout) as r:
            return int(r.status), r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return int(e.code), body
    except (OSError, ValueError) as e:
        return 0, str(e)


def http_health_payload(
    url: str,
    timeout: float = 2.0,
    *,
    use_proxy: bool = False,
    expect_app: str | None = None,
) -> dict | None:
    """GET a /health endpoint and return its parsed JSON dict if healthy, else None."""
    code, body = http_get(url, timeout=timeout, bypass_proxy=not use_proxy)
    if not (200 <= code < 400):
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if expect_app and (data.get("ok") is not True or data.get("app") != expect_app):
        return None
    return data


def http_health_ok(url: str, timeout: float = 2.0, *, use_proxy: bool = False, expect_app: str | None = None) -> bool:
    if expect_app:
        return http_health_payload(url, timeout=timeout, use_proxy=use_proxy, expect_app=expect_app) is not None
    code, _ = http_get(url, timeout=timeout, bypass_proxy=not use_proxy)
    return 200 <= code < 400


# ---------------------------------------------------------------- JSON, logs, PID, and atomic private files
def read_json(path: Path | str, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path | str, data, *, indent: int | None = None, fsync: bool = True) -> None:
    write_private(path, json.dumps(data, indent=indent), fsync=fsync)


def tail_lines(path: Path | str, n: int, max_bytes: int = 512 * 1024) -> list[str]:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - max_bytes))
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    lines = data.splitlines()
    return lines[-n:] if n > 0 else []


def rotate_log(path: Path | str, limit: int) -> None:
    p = Path(path)
    try:
        if p.exists() and p.stat().st_size > limit:
            bak = p.with_name(p.name + ".1")
            bak.unlink(missing_ok=True)
            os.replace(p, bak)
    except OSError:
        pass


def open_log_file(path: Path | str, limit: int) -> int:
    p = Path(path)
    private_dir(p.parent)
    rotate_log(p, limit)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
    try:
        # On Windows, CRT O_APPEND does not set FILE_APPEND_DATA on the underlying
        # Win32 handle, so child processes inheriting fd would overwrite from offset 0.
        os.lseek(fd, 0, os.SEEK_END)
    except OSError:
        pass
    return fd


def read_pid(path: Path | str) -> int:
    try:
        return int(Path(path).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def is_junction_or_symlink(path: Path | str) -> bool:
    p = Path(path)
    try:
        return p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction())
    except OSError:
        return False


def private_dir(path: Path | str) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    if is_junction_or_symlink(p) or not p.is_dir():
        raise OSError(f"{p} is not a plain folder")
    if os.name != "nt":
        try:
            if p.stat().st_mode & 0o077:
                os.chmod(p, 0o700)
        except OSError:
            pass
    return p


def _replace(src: Path, dst: Path) -> None:
    last: OSError | None = None
    for attempt in range(8):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last = exc
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            last = exc
        time.sleep(0.02 * (attempt + 1))
    if last is not None:
        raise last


def write_private(path: Path | str, text: str, *, fsync: bool = True) -> None:
    """Atomically replace a file (never follows symlinks)."""
    p = Path(path)
    private_dir(p.parent)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        if fsync:
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
    _replace(tmp, p)


def append_private(path: Path | str, text: str) -> None:
    p = Path(path)
    private_dir(p.parent)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
