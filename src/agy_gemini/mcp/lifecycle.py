"""MCP server process lifecycle: health probes, start, stop, ensure running, and foreground run."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from agy_gemini.core import config, winplat
from agy_gemini.core import io as _io
from agy_gemini.core import paths as _paths

AUTOLOAD_TASK_NAME = "AGY-Gemini MCP Server"


def passphrase_file() -> Path:
    return Path(_paths.server_settings()["STATE_DIR"]).expanduser() / "passphrase"


def server_health(port: int | None = None, timeout: float = 2.0) -> dict | None:
    """Running AGY-Gemini server's /health payload, or None if absent or another app owns the port."""
    p = int(port or _paths.server_settings()["PORT"])
    return _io.http_health_payload(
        f"http://127.0.0.1:{p}/health",
        timeout=timeout,
        use_proxy=False,
        expect_app="agy-gemini",
    )


def server_env_for_child() -> dict[str, str]:
    settings = _paths.server_settings()
    env = {**config.child_env(), **{k: str(v) for k, v in settings["env"].items()}}
    env.update({
        "PORT": str(settings["PORT"]),
        "PUBLIC_URL": settings["PUBLIC_URL"],
        "ACCESS": settings["ACCESS"],
        "WORKSPACE": settings["WORKSPACE"],
        "ALLOW_NETWORK": settings["ALLOW_NETWORK"],
        "STATE_DIR": settings["STATE_DIR"],
        "PYTHONUTF8": "1",
        "PYTHONUNBUFFERED": "1",
    })
    return env


def server_info() -> dict[str, Any]:
    settings = _paths.server_settings()
    pid = _io.read_pid(_paths.SERVER_PID)
    alive = winplat.pid_alive(pid)
    return {
        "pid": pid if alive else None,
        "pid_alive": alive,
        "health": server_health(settings["PORT"]),
        "port": settings["PORT"],
        "public_url": settings["PUBLIC_URL"],
        "access": settings["ACCESS"],
        "workspace": settings["WORKSPACE"],
        "allow_network": settings["ALLOW_NETWORK"] == "1",
        "state_dir": settings["STATE_DIR"],
        "log": str(_paths.SERVER_LOG),
    }


def ensure_server_running(wait: float = 15.0) -> bool:
    if server_health(timeout=1.5):
        return True
    if winplat.IS_WINDOWS:
        try:
            if winplat.run_hidden(["schtasks", "/run", "/tn", AUTOLOAD_TASK_NAME], timeout=10).returncode == 0:
                deadline = time.monotonic() + wait
                while time.monotonic() < deadline:
                    if server_health(timeout=1.0):
                        return True
                    time.sleep(0.25)
                return False
        except (OSError, subprocess.SubprocessError):
            pass
    return start_server(wait=wait, quiet=True) == 0


def start_server(wait: float = 45.0, *, quiet: bool = False) -> int:
    info = server_info()
    if info["health"]:
        if not quiet:
            print(f"Server already running (pid {info['pid']}, http://127.0.0.1:{info['port']}).")
        return 0
    if info["pid_alive"]:
        print(
            f"Server process {info['pid']} is running but not answering on 127.0.0.1:{info['port']} yet. "
            f"Try `agy-gemini server restart`, or check the log: {_paths.SERVER_LOG}",
            file=sys.stderr,
        )
        return 1

    log_fd = _io.open_log_file(_paths.SERVER_LOG, 5 * 1024 * 1024)
    try:
        proc = winplat.popen_detached(
            [winplat.pythonw_executable(sys.executable), "-m", "agy_gemini.mcp.server"],
            stdout=log_fd,
            stderr=log_fd,
            stdin=subprocess.DEVNULL,
            cwd=str(_paths.HOME),
            env=server_env_for_child(),
        )
    finally:
        os.close(log_fd)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        health = server_health(timeout=1.0)
        if health:
            if not quiet:
                print(
                    f"AGY-Gemini server started (pid {proc.pid}, http://127.0.0.1:{info['port']}, "
                    f"mode={health.get('mode')}, workspace={health.get('workspace')})."
                )
            return 0
        time.sleep(0.25)

    print(f"agy-gemini server: failed to start (see {_paths.SERVER_LOG})", file=sys.stderr)
    for line in _io.tail_lines(_paths.SERVER_LOG, 25):
        print(f"  {line}", file=sys.stderr)
    return 1


def stop_server(*, quiet: bool = False) -> int:
    info = server_info()
    pid = _io.read_pid(_paths.SERVER_PID)
    if not pid or not winplat.pid_alive(pid):
        _paths.SERVER_PID.unlink(missing_ok=True)
        if not quiet:
            print("AGY-Gemini server is not running.")
        return 0
    # Kill only the server PID (not /T) so dedicated Chrome browsers launched via /browser/ensure survive restarts.
    winplat.kill_pid(pid)
    winplat.wait_pid_gone(pid, 8)
    _paths.SERVER_PID.unlink(missing_ok=True)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and server_health(info["port"], timeout=0.5):
        time.sleep(0.2)
    if not quiet:
        print(f"Stopped AGY-Gemini server (pid {pid}).")
    return 0


def run_server_foreground() -> int:
    os.environ.update(server_env_for_child())
    from agy_gemini.mcp import server

    try:
        server.main()
        return 0
    except KeyboardInterrupt:
        return 130
