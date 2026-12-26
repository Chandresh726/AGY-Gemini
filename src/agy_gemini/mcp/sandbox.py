"""Run a command inside a Windows AppContainer (optional network, workspace-only file access)."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import threading

from agy_gemini.core import config, winplat

APP_CONTAINER_NAME = "AGY-Gemini.Sandbox"
HRESULT = ctypes.c_long
_VP, _SZ, _DW, _H, _B, _W = ctypes.c_void_p, ctypes.c_size_t, wt.DWORD, wt.HANDLE, wt.BOOL, wt.LPCWSTR

PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
CREATE_SUSPENDED = 0x00000004
STARTF_USESTDHANDLES = 0x00000100
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
WAIT_TIMEOUT = 0x00000102
SE_GROUP_ENABLED = 0x00000004
INTERNET_CLIENT_SID = "S-1-15-3-1"
MAX_STREAM_BYTES = 4 * 1024 * 1024


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", _VP), ("Attributes", _DW)]


class _SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [("AppContainerSid", _VP), ("Capabilities", ctypes.POINTER(_SID_AND_ATTRIBUTES)),
                ("CapabilityCount", _DW), ("Reserved", _DW)]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", _DW), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR), ("lpTitle", wt.LPWSTR),
        ("dwX", _DW), ("dwY", _DW), ("dwXSize", _DW), ("dwYSize", _DW),
        ("dwXCountChars", _DW), ("dwYCountChars", _DW), ("dwFillAttribute", _DW),
        ("dwFlags", _DW), ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
        ("lpReserved2", _VP), ("hStdInput", _H), ("hStdOutput", _H), ("hStdError", _H),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", _VP)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", _H), ("hThread", _H), ("dwProcessId", _DW), ("dwThreadId", _DW)]


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", _DW), ("lpSecurityDescriptor", _VP), ("bInheritHandle", _B)]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", _DW), ("MinimumWorkingSetSize", _SZ), ("MaximumWorkingSetSize", _SZ),
        ("ActiveProcessLimit", _DW), ("Affinity", _SZ), ("PriorityClass", _DW), ("SchedulingClass", _DW),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION), ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", _SZ), ("JobMemoryLimit", _SZ),
        ("PeakProcessMemoryUsed", _SZ), ("PeakJobMemoryUsed", _SZ),
    ]


if winplat.IS_WINDOWS:
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _userenv = ctypes.WinDLL("userenv", use_last_error=True)
    for _dll, _name, _args, _res in (
        (_userenv, "CreateAppContainerProfile", [_W, _W, _W, _VP, _DW, ctypes.POINTER(_VP)], HRESULT),
        (_userenv, "DeriveAppContainerSidFromAppContainerName", [_W, ctypes.POINTER(_VP)], HRESULT),
        (_advapi32, "ConvertSidToStringSidW", [_VP, ctypes.POINTER(wt.LPWSTR)], _B),
        (_advapi32, "ConvertStringSidToSidW", [_W, ctypes.POINTER(_VP)], _B),
        (_advapi32, "FreeSid", [_VP], _VP),
        (_kernel32, "LocalFree", [_VP], _VP),
        (_kernel32, "InitializeProcThreadAttributeList", [_VP, _DW, _DW, ctypes.POINTER(_SZ)], _B),
        (_kernel32, "UpdateProcThreadAttribute", [_VP, _DW, _SZ, _VP, _SZ, _VP, _VP], _B),
        (_kernel32, "DeleteProcThreadAttributeList", [_VP], None),
        (_kernel32, "CreateProcessW", [_W, wt.LPWSTR, _VP, _VP, _B, _DW, _VP, _W, _VP, _VP], _B),
        (_kernel32, "WaitForSingleObject", [_H, _DW], _DW),
        (_kernel32, "GetExitCodeProcess", [_H, ctypes.POINTER(_DW)], _B),
        (_kernel32, "TerminateProcess", [_H, wt.UINT], _B),
        (_kernel32, "CloseHandle", [_H], _B),
        (_kernel32, "CreatePipe", [ctypes.POINTER(_H), ctypes.POINTER(_H), _VP, _DW], _B),
        (_kernel32, "SetHandleInformation", [_H, _DW, _DW], _B),
        (_kernel32, "ReadFile", [_H, _VP, _DW, ctypes.POINTER(_DW), _VP], _B),
        (_kernel32, "CreateJobObjectW", [_VP, _W], _H),
        (_kernel32, "SetInformationJobObject", [_H, ctypes.c_int, _VP, _DW], _B),
        (_kernel32, "AssignProcessToJobObject", [_H, _H], _B),
        (_kernel32, "TerminateJobObject", [_H, wt.UINT], _B),
        (_kernel32, "ResumeThread", [_H], _DW),
    ):
        _fn = getattr(_dll, _name)
        _fn.argtypes, _fn.restype = _args, _res
else:  # pragma: no cover
    _advapi32 = _kernel32 = _userenv = None

_sid_lock, _grant_lock = threading.Lock(), threading.Lock()
_sid: ctypes.c_void_p | None = None
_sid_text: str = ""
_prepared: dict[str, int] = {}
_GRANTS_CACHE = config.CACHE_DIR / "sandbox-grants.json"


class SandboxError(RuntimeError):
    pass


def _load_grants_cache(sid_text: str) -> dict[str, int]:
    data = config.read_json(_GRANTS_CACHE, {})
    if isinstance(data, dict) and data.get("sid") == sid_text and isinstance(data.get("roots"), dict):
        try:
            return {str(k): int(v) for k, v in data["roots"].items()}
        except (ValueError, TypeError):
            pass
    return {}


def ensure_profile() -> tuple[ctypes.c_void_p, str]:
    global _sid, _sid_text
    if not winplat.IS_WINDOWS:
        raise SandboxError("the AppContainer sandbox is only available on Windows")
    with _sid_lock:
        if _sid is not None:
            return _sid, _sid_text
        sid = ctypes.c_void_p()
        hr = _userenv.CreateAppContainerProfile(
            APP_CONTAINER_NAME, APP_CONTAINER_NAME, "AGY-Gemini sandboxed command runner", None, 0, ctypes.byref(sid))
        if hr < 0:
            hr2 = _userenv.DeriveAppContainerSidFromAppContainerName(APP_CONTAINER_NAME, ctypes.byref(sid))
            if hr2 < 0:
                raise SandboxError(f"could not create AppContainer profile (hr=0x{hr & 0xffffffff:08x}, derive=0x{hr2 & 0xffffffff:08x})")
        text = wt.LPWSTR()
        if not _advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise SandboxError("could not convert the AppContainer SID to text")
        _sid, _sid_text = sid, text.value
        _kernel32.LocalFree(text)
        return _sid, _sid_text


def _grant_ace(path: str, perm: str, *, cache_prefix: str = "", create: bool = True) -> None:
    _, sid_text = ensure_profile()
    if create:
        os.makedirs(path, exist_ok=True)
    elif not os.path.isdir(path):
        raise SandboxError(f"sandbox path does not exist: {path}")
    key = cache_prefix + os.path.normcase(os.path.realpath(path))
    try:
        ino = os.stat(path).st_ino
    except OSError:
        ino = 0
    with _grant_lock:
        if not _prepared:
            _prepared.update(_load_grants_cache(sid_text))
        if ino and _prepared.get(key) == ino:
            return
        r = subprocess.run(
            ["icacls", path, "/grant", f"*{sid_text}:(OI)(CI){perm}", "/Q"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=60,
            stdin=subprocess.DEVNULL, creationflags=winplat.CREATE_NO_WINDOW)
        if r.returncode != 0:
            raise SandboxError(f"icacls failed for the sandbox SID on {path}: {(r.stderr or r.stdout).strip()[:300]}")
        if ino:
            _prepared[key] = ino
            try:
                config.write_json(_GRANTS_CACHE, {"sid": sid_text, "roots": _prepared})
            except OSError:
                pass


def grant_modify(path: str) -> None:
    _grant_ace(path, "M", cache_prefix="M:", create=True)


def grant_rx(path: str) -> None:
    _grant_ace(path, "RX", cache_prefix="RX:", create=False)


def sandbox_env(cwd: str, extra_rx: list[str] | None = None) -> dict[str, str]:
    os_env = os.environ
    sysroot = os_env.get("SystemRoot", r"C:\Windows")
    allowed = [os.path.normcase(os.path.abspath(p)) for p in (
        sysroot, os_env.get("ProgramFiles", r"C:\Program Files"),
        os_env.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))]
    path_parts = [os.path.join(sysroot, "System32"), sysroot,
                  os.path.join(sysroot, "System32", "WindowsPowerShell", "v1.0"),
                  os.path.join(sysroot, "System32", "Wbem")]
    for rx_dir in extra_rx or ():
        if rx_dir and os.path.isdir(rx_dir) and rx_dir not in path_parts:
            path_parts.append(rx_dir)
    for entry in os_env.get("PATH", "").split(os.pathsep):
        entry = entry.strip().strip('"')
        if not entry or entry in path_parts:
            continue
        norm = os.path.normcase(os.path.abspath(entry))
        if any(norm == p or norm.startswith(p.rstrip("\\/") + os.sep) for p in allowed):
            path_parts.append(entry)
    drive, rest = os.path.splitdrive(cwd)
    env = {
        "SystemRoot": sysroot, "windir": sysroot, "SystemDrive": os_env.get("SystemDrive", "C:"),
        "COMSPEC": os_env.get("COMSPEC", os.path.join(sysroot, "System32", "cmd.exe")),
        "OS": "Windows_NT", "PATH": os.pathsep.join(path_parts),
        "LOCALAPPDATA": os_env.get("LOCALAPPDATA", ""), "APPDATA": os_env.get("APPDATA", ""),
        "USERPROFILE": cwd, "HOME": cwd, "HOMEDRIVE": drive or "C:", "HOMEPATH": rest or "\\",
        "PATHEXT": os_env.get("PATHEXT", ".COM;.EXE;.BAT;.CMD"),
        "PSModulePath": os.path.join(sysroot, "System32", "WindowsPowerShell", "v1.0", "Modules"),
        "ProgramData": os_env.get("ProgramData", r"C:\ProgramData"),
        "ALLUSERSPROFILE": os_env.get("ALLUSERSPROFILE", r"C:\ProgramData"),
        "PUBLIC": os_env.get("PUBLIC", r"C:\Users\Public"),
        "ProgramFiles": os_env.get("ProgramFiles", r"C:\Program Files"),
        "ProgramFiles(x86)": os_env.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        "CommonProgramFiles": os_env.get("CommonProgramFiles", r"C:\Program Files\Common Files"),
        "NUMBER_OF_PROCESSORS": os_env.get("NUMBER_OF_PROCESSORS", "1"),
        "PROCESSOR_ARCHITECTURE": os_env.get("PROCESSOR_ARCHITECTURE", "AMD64"),
        "NODE_OPTIONS": "--preserve-symlinks --preserve-symlinks-main",
    }
    return {k: v for k, v in env.items() if v != "" or k == "LOCALAPPDATA"}


def _make_env_block(env: dict[str, str]) -> ctypes.Array:
    block = "\0".join(f"{k}={v}" for k, v in sorted(env.items(), key=lambda kv: kv[0].upper())) + "\0\0"
    buf = (ctypes.c_wchar * len(block))()
    ctypes.memmove(buf, block, len(block) * ctypes.sizeof(ctypes.c_wchar))
    return buf


def run(command: str, cwd: str, timeout: float = 120.0, *, allow_network: bool = False,
        grant_root: str | None = None, extra_rx: list[str] | None = None) -> tuple[int, str, str, bool]:
    cwd = os.path.realpath(cwd)
    if grant_root:
        grant_root = os.path.realpath(grant_root)
    sid, _ = ensure_profile()
    grant_modify(grant_root or cwd)
    if grant_root and not config.is_under(cwd, grant_root):
        grant_modify(cwd)
    active_rx = [p for p in (extra_rx or ()) if p and os.path.isdir(p)]
    for rx_dir in active_rx:
        grant_rx(rx_dir)
    sysroot = os.environ.get("SYSTEMROOT", r"C:\Windows")
    comspec = os.environ.get("COMSPEC", os.path.join(sysroot, "System32", "cmd.exe"))
    if not os.path.isfile(comspec):
        comspec = os.path.join(sysroot, "System32", "cmd.exe")
    cmdline = f'"{comspec}" /d /s /c "{command}"'
    env = sandbox_env(cwd, extra_rx=active_rx)

    sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
    pipes: list[wt.HANDLE] = []
    try:
        for _ in range(3):
            r, w = wt.HANDLE(), wt.HANDLE()
            if not _kernel32.CreatePipe(ctypes.byref(r), ctypes.byref(w), ctypes.byref(sa), 0):
                raise ctypes.WinError(ctypes.get_last_error())
            pipes.extend((r, w))
    except Exception:
        for h in pipes:
            _kernel32.CloseHandle(h)
        raise
    in_r, in_w, out_r, out_w, err_r, err_w = pipes
    for h in (out_r, err_r, in_w):
        _kernel32.SetHandleInformation(h, 1, 0)

    size = ctypes.c_size_t()
    _kernel32.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
    attr_buf = ctypes.create_string_buffer(size.value)
    net_sid, attr_init, ok, err, pi = None, False, False, 0, _PROCESS_INFORMATION()
    try:
        if not _kernel32.InitializeProcThreadAttributeList(attr_buf, 2, 0, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        attr_init = True
        caps = _SECURITY_CAPABILITIES(AppContainerSid=sid)
        cap_arr = None
        if allow_network:
            ns = ctypes.c_void_p()
            if _advapi32.ConvertStringSidToSidW(INTERNET_CLIENT_SID, ctypes.byref(ns)):
                net_sid = ns
                cap_arr = (_SID_AND_ATTRIBUTES * 1)(_SID_AND_ATTRIBUTES(Sid=ns, Attributes=SE_GROUP_ENABLED))
                caps.Capabilities = ctypes.cast(cap_arr, ctypes.POINTER(_SID_AND_ATTRIBUTES))
                caps.CapabilityCount = 1
        if not _kernel32.UpdateProcThreadAttribute(
                attr_buf, 0, PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, ctypes.byref(caps), ctypes.sizeof(caps), None, None):
            raise ctypes.WinError(ctypes.get_last_error())
        handles = (wt.HANDLE * 3)(in_r, out_w, err_w)
        if not _kernel32.UpdateProcThreadAttribute(
                attr_buf, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handles, ctypes.sizeof(handles), None, None):
            raise ctypes.WinError(ctypes.get_last_error())

        si = _STARTUPINFOEXW()
        si.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
        si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
        si.StartupInfo.hStdInput, si.StartupInfo.hStdOutput, si.StartupInfo.hStdError = in_r, out_w, err_w
        si.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)
        env_buf = _make_env_block(env)
        cmd_buf = ctypes.create_unicode_buffer(cmdline)
        flags = EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT | winplat.CREATE_NO_WINDOW | CREATE_SUSPENDED
        ok = bool(_kernel32.CreateProcessW(
            comspec, cmd_buf, None, None, True, flags, ctypes.cast(env_buf, ctypes.c_void_p), cwd,
            ctypes.byref(si), ctypes.byref(pi)))
        err = ctypes.get_last_error()
    finally:
        if attr_init:
            _kernel32.DeleteProcThreadAttributeList(attr_buf)
        for h in (in_r, out_w, err_w):
            _kernel32.CloseHandle(h)
        if net_sid is not None:
            _advapi32.FreeSid(net_sid)
        if not ok:
            for h in (in_w, out_r, err_r):
                _kernel32.CloseHandle(h)

    if not ok:
        raise ctypes.WinError(err)

    job = None
    job_ok = False
    exited = False
    out_r_owned, err_r_owned = True, True
    threads: list[threading.Thread] = []
    bufs: dict[str, bytearray] = {"out": bytearray(), "err": bytearray()}
    truncated: dict[str, bool] = {"out": False, "err": False}
    buf_lock = threading.Lock()
    try:
        _kernel32.CloseHandle(in_w)
        in_w = None

        job = _kernel32.CreateJobObjectW(None, None)
        if job:
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if _kernel32.SetInformationJobObject(job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS, ctypes.byref(info), ctypes.sizeof(info)):
                job_ok = bool(_kernel32.AssignProcessToJobObject(job, pi.hProcess))
            if not job_ok:
                _kernel32.CloseHandle(job)
                job = None
        _kernel32.ResumeThread(pi.hThread)

        def reader(handle, key):
            chunk, n = ctypes.create_string_buffer(65536), wt.DWORD()
            try:
                while _kernel32.ReadFile(handle, chunk, 65536, ctypes.byref(n), None) and n.value:
                    with buf_lock:
                        room = MAX_STREAM_BYTES - len(bufs[key])
                        if room > 0:
                            bufs[key] += chunk.raw[:min(n.value, room)]
                        if n.value > room:
                            truncated[key] = True
            finally:
                _kernel32.CloseHandle(handle)

        t_out = threading.Thread(target=reader, args=(out_r, "out"), daemon=True)
        t_err = threading.Thread(target=reader, args=(err_r, "err"), daemon=True)
        out_r_owned = False
        try:
            t_out.start()
        except Exception:
            out_r_owned = True
            raise
        threads.append(t_out)
        err_r_owned = False
        try:
            t_err.start()
        except Exception:
            err_r_owned = True
            raise
        threads.append(t_err)

        timed_out = _kernel32.WaitForSingleObject(pi.hProcess, max(1, int(timeout * 1000))) == WAIT_TIMEOUT
        if timed_out:
            _kernel32.TerminateJobObject(job, 1) if job_ok else _kernel32.TerminateProcess(pi.hProcess, 1)
            _kernel32.WaitForSingleObject(pi.hProcess, 3000)
        exited = True
        code = wt.DWORD()
        if not _kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(code)):
            code.value = 1
    finally:
        if in_w:
            _kernel32.CloseHandle(in_w)
        if not exited and not job_ok:
            _kernel32.TerminateProcess(pi.hProcess, 1)
            _kernel32.WaitForSingleObject(pi.hProcess, 2000)
        if job:
            _kernel32.CloseHandle(job)
        for t in threads:
            t.join(2.0)
        if out_r_owned:
            _kernel32.CloseHandle(out_r)
        if err_r_owned:
            _kernel32.CloseHandle(err_r)
        _kernel32.CloseHandle(pi.hProcess)
        _kernel32.CloseHandle(pi.hThread)

    with buf_lock:
        out_bytes = bytes(bufs["out"])
        err_bytes = bytes(bufs["err"])
        out_trunc = truncated["out"]
        err_trunc = truncated["err"]
    out = out_bytes.decode("utf-8", errors="replace") + ("\n... (output truncated) ..." if out_trunc else "")
    err_txt = err_bytes.decode("utf-8", errors="replace") + ("\n... (output truncated) ..." if err_trunc else "")
    return int(code.value), out, err_txt, timed_out
