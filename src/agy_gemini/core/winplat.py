"""Windows platform helpers: UTF-8 stdio, process control, detached launches, argument splitting."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import shlex
import subprocess
import sys
import time

IS_WINDOWS = os.name == "nt"
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
SW_SHOWMINNOACTIVE = 7

if IS_WINDOWS:
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    for _fn, _args, _res in (
        ("OpenProcess", [wt.DWORD, wt.BOOL, wt.DWORD], wt.HANDLE),
        ("GetExitCodeProcess", [wt.HANDLE, ctypes.POINTER(wt.DWORD)], wt.BOOL),
        ("GetFinalPathNameByHandleW", [wt.HANDLE, wt.LPWSTR, wt.DWORD, wt.DWORD], wt.DWORD),
        ("CloseHandle", [wt.HANDLE], wt.BOOL),
    ):
        getattr(_kernel32, _fn).argtypes = _args
        getattr(_kernel32, _fn).restype = _res
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    for _fn, _args, _res in (
        ("EnumWindows", [_WNDENUMPROC, wt.LPARAM], wt.BOOL),
        ("GetWindowThreadProcessId", [wt.HWND, ctypes.POINTER(wt.DWORD)], wt.DWORD),
        ("IsWindowVisible", [wt.HWND], wt.BOOL),
        ("IsIconic", [wt.HWND], wt.BOOL),
        ("ShowWindow", [wt.HWND, ctypes.c_int], wt.BOOL),
        ("SystemParametersInfoW", [wt.UINT, wt.UINT, ctypes.c_void_p, wt.UINT], wt.BOOL),
    ):
        getattr(_user32, _fn).argtypes = _args
        getattr(_user32, _fn).restype = _res
else:  # pragma: no cover - Windows-first target
    _kernel32 = None
    _user32 = None
    _WNDENUMPROC = None


def utf8_stdio() -> None:
    """Configure stdio streams to UTF-8 with replacement on undecodable bytes."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def no_window_flags() -> int:
    return CREATE_NO_WINDOW if IS_WINDOWS else 0


def split_args(text: str) -> list[str]:
    """Split a command line preserving literal Windows backslashes."""
    text = (text or "").strip()
    if not text:
        return []
    if not IS_WINDOWS:
        return shlex.split(text)
    try:
        parts = shlex.split(text, posix=False)
    except ValueError:
        parts = text.split()
    out: list[str] = []
    for part in parts:
        if len(part) >= 2 and part[0] == part[-1] and part[0] in "'\"":
            part = part[1:-1]
        out.append(os.path.expandvars(os.path.expanduser(part)))
    return out


def pid_alive(pid: int) -> bool:
    """Return True if a process with ``pid`` is currently running."""
    if not pid or pid <= 0:
        return False
    if not IS_WINDOWS:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    h = _kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = wt.DWORD()
        return bool(_kernel32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259
    finally:
        _kernel32.CloseHandle(h)


def run_hidden(argv: list[str], timeout: float = 15, **kwargs) -> subprocess.CompletedProcess:
    """Run a helper command without flashing a console window."""
    return subprocess.run(
        argv,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        creationflags=no_window_flags(),
        **kwargs,
    )


def kill_pid(pid: int, timeout: float = 10) -> bool:
    """Terminate only ``pid`` without killing its child processes."""
    if not pid or pid <= 0:
        return False
    if not IS_WINDOWS:
        import signal

        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except OSError:
            return False
    try:
        return run_hidden(["taskkill", "/PID", str(int(pid)), "/F"], timeout=timeout).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def kill_tree(pid: int, timeout: float = 10) -> bool:
    """Terminate ``pid`` and its children (taskkill /T /F on Windows)."""
    if not pid or pid <= 0:
        return False
    if not IS_WINDOWS:
        import signal

        try:
            os.killpg(pid, signal.SIGTERM)
            return True
        except OSError:
            return False
    try:
        return run_hidden(["taskkill", "/PID", str(int(pid)), "/T", "/F"], timeout=timeout).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def wait_pid_gone(pid: int, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not pid_alive(pid):
            return True
        time.sleep(0.1)
    return not pid_alive(pid)


def pythonw_executable(exe: str | None = None) -> str:
    """Return sibling ``pythonw.exe`` on Windows when ``exe`` is ``python.exe``, else ``exe``."""
    target = str(exe or sys.executable)
    if not IS_WINDOWS or not target:
        return target
    head, tail = os.path.split(target)
    if tail.lower() == "python.exe":
        cand = os.path.join(head, "pythonw.exe")
        if os.path.isfile(cand):
            return cand
    return target


def popen_detached(argv: list[str] | str, *, stdout=None, stderr=None, stdin=None, cwd: str | None = None,
                   env: dict | None = None, hide_window: bool = True,
                   show_window: int | None = None, breakaway: bool = False) -> subprocess.Popen:
    """Start a background process in its own process group without a console window."""
    flags = (CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP) if IS_WINDOWS else 0
    startupinfo = None
    if IS_WINDOWS and (show_window is not None or hide_window) and hasattr(subprocess, "STARTUPINFO"):
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
        startupinfo.wShowWindow = (
            int(show_window) if show_window is not None else getattr(subprocess, "SW_HIDE", SW_HIDE)
        )
    kwargs = dict(
        stdin=stdin if stdin is not None else subprocess.DEVNULL,
        stdout=stdout if stdout is not None else subprocess.DEVNULL,
        stderr=stderr if stderr is not None else subprocess.DEVNULL,
        cwd=cwd,
        env=env,
        close_fds=True,
        startupinfo=startupinfo,
    )
    if IS_WINDOWS and breakaway:
        try:
            return subprocess.Popen(argv, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **kwargs)
        except OSError as exc:
            if not isinstance(exc, PermissionError) and getattr(exc, "winerror", None) != 5:
                raise
    return subprocess.Popen(argv, creationflags=flags, **kwargs)


def work_area() -> tuple[int, int, int, int] | None:
    """Return the primary monitor work area ``(left, top, right, bottom)`` excluding the taskbar."""
    if not IS_WINDOWS or _user32 is None:
        return None
    rect = wt.RECT()
    try:
        if not _user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):  # SPI_GETWORKAREA
            return None
    except OSError:
        return None
    return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)


def bottom_left_window_position(width: int = 800, height: int = 600,
                                area: tuple[int, int, int, int] | None = None) -> tuple[int, int] | None:
    """Compute ``(left, top)`` placing a ``width x height`` window at the bottom-left of the work area."""
    del width
    wa = area if area is not None else work_area()
    if not wa:
        return None
    left, top, _right, bottom = wa
    return int(left), max(int(top), int(bottom) - max(1, int(height)))


def bottom_right_window_position(width: int = 800, height: int = 600,
                                 area: tuple[int, int, int, int] | None = None) -> tuple[int, int] | None:
    """Compute ``(left, top)`` placing a ``width x height`` window at the bottom-right of the work area."""
    wa = area if area is not None else work_area()
    if not wa:
        return None
    left, top, right, bottom = wa
    return max(int(left), int(right) - max(1, int(width))), max(int(top), int(bottom) - max(1, int(height)))


def minimize_pid_windows(pid: int) -> int:
    """Minimize visible, non-minimized top-level windows owned by ``pid`` without stealing focus."""
    if not IS_WINDOWS or not pid or pid <= 0 or _user32 is None or _WNDENUMPROC is None:
        return 0
    target_pid = int(pid)
    minimized = 0

    def _cb(hwnd, _lparam):
        nonlocal minimized
        if _user32.IsWindowVisible(hwnd) and not _user32.IsIconic(hwnd):
            owner = wt.DWORD()
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == target_pid:
                _user32.ShowWindow(hwnd, SW_SHOWMINNOACTIVE)
                minimized += 1
        return True

    try:
        _user32.EnumWindows(_WNDENUMPROC(_cb), 0)
    except OSError:
        return minimized
    return minimized


def final_path_by_handle(fd: int) -> str | None:
    """Resolve the canonical path of an open file descriptor on Windows (strips \\\\?\\ prefix)."""
    if not IS_WINDOWS:
        try:
            return os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            return None
    import msvcrt

    try:
        handle = msvcrt.get_osfhandle(fd)
    except OSError:
        return None
    size = 512
    for _ in range(4):
        buf = ctypes.create_unicode_buffer(size)
        n = _kernel32.GetFinalPathNameByHandleW(handle, buf, size, 0)
        if n == 0:
            return None
        if n < size:
            path = buf.value
            if path.startswith("\\\\?\\UNC\\"):
                return "\\\\" + path[8:]
            return path[4:] if path.startswith("\\\\?\\") else path
        size = n + 1
    return None
