"""MCP workspace tools: file I/O, search/glob, shell execution, inbox, ACP, and external MCP search/call."""

from __future__ import annotations

import asyncio
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from mcp.types import ToolAnnotations

from agy_gemini.core import config, winplat
from agy_gemini.mcp import activity as act
from agy_gemini.mcp import client_proxy, confinement, fs_tools, proxy_server, sandbox
from agy_gemini.runtime import inbox

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

SKIP_DIRS = fs_tools.SKIP_DIRS
SKIP_FILE_GLOBS = fs_tools.SKIP_FILE_GLOBS
_MAX_STREAM_BYTES = 4 * 1024 * 1024


def _srv():
    return sys.modules.get("agy_gemini.mcp.server")


def _cfg(name: str, default: Any = None) -> Any:
    srv = _srv()
    return getattr(srv, name, default) if srv is not None else default


# ---------------------------------------------------------------- file tools
def _iter_visible_tree(base: str, *, max_depth: int | None = None, sort: bool = True):
    base_depth = base.rstrip(os.sep).count(os.sep)
    for dirpath, dirnames, filenames in os.walk(base):
        filtered = [
            d
            for d in dirnames
            if d not in SKIP_DIRS
            and not config.is_junction_or_symlink(os.path.join(dirpath, d))
            and not confinement._is_hidden(os.path.join(dirpath, d))
        ]
        dirnames[:] = sorted(filtered) if sort else filtered
        if max_depth is not None and (dirpath.rstrip(os.sep).count(os.sep) - base_depth) >= max_depth:
            dirnames[:] = []
        yield dirpath, dirnames, (sorted(filenames) if sort else filenames)


@act.safe
def list_files(path: str = ".", depth: int = 3, cwd: str | None = None) -> str:
    """List files and folders under a workspace path (default the root), up to `depth` levels."""
    resolve_fn = _cfg("resolve", confinement.resolve)
    base = resolve_fn(path, cwd=cwd)
    if not os.path.isdir(base):
        raise ValueError(f"{confinement.shown(base)} is not a directory")
    out, truncated, max_entries = [], 0, 1000
    for dirpath, dirnames, filenames in _iter_visible_tree(base, max_depth=depth):
        out.extend(os.path.relpath(os.path.join(dirpath, d), base).replace(os.sep, "/") + "/" for d in dirnames)
        out.extend(os.path.relpath(os.path.join(dirpath, fn), base).replace(os.sep, "/") for fn in filenames)
        if len(out) >= max_entries:
            truncated, out = len(out) - max_entries, out[:max_entries]
            break
    out.sort()
    if truncated or len(out) == max_entries:
        out.append(f"... (truncated at {max_entries} entries{f'; {truncated}+ more omitted' if truncated else ''})")
    return "\n".join(out) or "(empty)"


@act.safe
def read_file(path: str, offset: int = 1, limit: int = 2000, cwd: str | None = None, use_client_fs: bool = False) -> str:
    """Read a text file with line numbers (`N|text`). `offset` is 1-based, `limit` max lines.
    Set use_client_fs=True to read editor buffers via ACP fs/read_text_file when supported."""
    resolve_fn = _cfg("resolve", confinement.resolve)
    full = resolve_fn(path, cwd=cwd)
    if use_client_fs or config.setting("AGY_GEMINI_CLIENT_FS").strip().lower() in ("1", "true", "yes"):
        br = client_proxy.resolve_bridge(full, sid=act._current_turn_sid.get(), allow_ambiguous=False)
        if br and br.get("rpc_url") and ((br.get("client_capabilities") or {}).get("fs") or {}).get("readTextFile"):
            try:
                start = max(int(offset or 1), 1)
                res = client_proxy.call_acp_client(
                    br,
                    "fs/read_text_file",
                    {"sessionId": br["sid"], "path": full, "line": start, "limit": max(1, min(int(limit or 2000), 20000))},
                    timeout=15.0,
                )
                if isinstance((content := (res or {}).get("content") if isinstance(res, dict) else None), str):
                    lines = content.splitlines(keepends=True)
                    if not lines:
                        return "(empty file)"
                    body = "".join(f"{start + i}|{ln}" for i, ln in enumerate(lines))
                    return f"[lines {start}-{start + len(lines) - 1} (editor buffer)]\n{body}{'' if body.endswith(chr(10)) else chr(10)}"
            except RuntimeError:
                pass
    return fs_tools.format_read_chunk(confinement.open_checked(full, os.O_RDONLY, cwd=cwd), offset=offset, limit=limit)


@act.safe
def write_file(path: str, content: str, cwd: str | None = None) -> str:
    """Create a file, or overwrite it completely. Parent folders are created as needed."""
    resolve_fn = _cfg("resolve", confinement.resolve)
    perm_fn = _cfg("_request_acp_permission", act._request_acp_permission)
    full = resolve_fn(path, write=True, cwd=cwd)
    perm_fn("write_file", f"write_file {confinement.shown(full)}", path=full, cwd=os.path.dirname(full))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    existed = os.path.exists(full)
    with open(confinement.open_checked(full, os.O_WRONLY | os.O_CREAT, write=True), "w", encoding="utf-8", newline="") as f:
        f.truncate(0)
        f.write(content)
    return f"{'Overwrote' if existed else 'Created'} {confinement.shown(full)} ({len(content)} chars)"


@act.safe
def edit_file(path: str, old_string: str, new_string: str, replace_all: bool = False, cwd: str | None = None) -> str:
    """Replace text in a file (exact, CRLF/LF-tolerant, or single-match indent-tolerant)."""
    resolve_fn = _cfg("resolve", confinement.resolve)
    perm_fn = _cfg("_request_acp_permission", act._request_acp_permission)
    full = resolve_fn(path, write=True, cwd=cwd)
    perm_fn("edit_file", f"edit_file {confinement.shown(full)}", path=full, cwd=os.path.dirname(full))
    with open(confinement.open_checked(full, os.O_RDWR, write=True), "r+", encoding="utf-8", newline="") as f:
        updated, count = fs_tools.apply_edit_text(f.read(), old_string, new_string, replace_all=replace_all)
        f.seek(0)
        f.truncate()
        f.write(updated)
    return f"Edited {confinement.shown(full)} ({count} replacement{'s' if count != 1 else ''})"


@act.safe
def search(
    pattern: str,
    path: str = ".",
    file_glob: str = "*",
    mode: str = "content",
    context: int = 0,
    max_results: int = 200,
    cwd: str | None = None,
) -> str:
    """Search files (or a single file) with regex. mode: 'content' (default), 'files', or 'count'. Uses rg when available."""
    full_mode = bool(_cfg("FULL", False))
    root = str(_cfg("ROOT", ""))
    resolve_fn = _cfg("resolve", confinement.resolve)
    allowed_fn = _cfg("allowed", confinement.allowed)
    find_rg_fn = _cfg("_find_rg", fs_tools.find_rg)

    base = resolve_fn(path, cwd=cwd)
    rx = re.compile(pattern)
    mode = (mode or "content").strip().lower()
    if mode not in ("content", "files", "count"):
        raise ValueError("mode must be 'content', 'files', or 'count'")
    ctx, cap = max(0, min(int(context or 0), 5)), max(1, min(int(max_results or 200), 2000))
    match = (confinement._matching_root(base) or confinement._matching_skill_root(base, cwd=cwd)) if not full_mode else None
    rel_base = match[1] if match else root
    allow_fn = (lambda p: allowed_fn(p, cwd=cwd)) if cwd else allowed_fn

    if (rg_exe := find_rg_fn()) and (
        rg_out := fs_tools.search_with_rg(
            rg_exe, base, rel_base, pattern, file_glob, mode, ctx, cap, full=full_mode, allowed_fn=allow_fn,
        )
    ) is not None:
        return rg_out

    return fs_tools.search_python(
        base,
        rel_base,
        rx,
        file_glob,
        mode,
        ctx,
        cap,
        full=full_mode,
        allowed_fn=allow_fn,
        walker_fn=lambda b: _iter_visible_tree(b, sort=False),
    )


@act.safe
def glob(pattern: str, path: str = ".", max_results: int = 500, cwd: str | None = None) -> str:
    """Find files matching a glob pattern (supports ** and {a,b} braces), skipping ignored/hidden folders."""
    full_mode = bool(_cfg("FULL", False))
    resolve_fn = _cfg("resolve", confinement.resolve)
    allowed_fn = _cfg("allowed", confinement.allowed)
    find_rg_fn = _cfg("_find_rg", fs_tools.find_rg)

    base = resolve_fn(path, cwd=cwd)
    if not os.path.isdir(base):
        raise ValueError(f"{confinement.shown(base, cwd=cwd)} is not a directory")
    globs = fs_tools.expand_brace_globs((pattern or "*").strip().replace("\\", "/"))
    cap = max(1, min(int(max_results or 500), 2000))
    match = (confinement._matching_root(base) or confinement._matching_skill_root(base, cwd=cwd)) if not full_mode else None
    rel_base = match[1] if match else base
    allow_fn = (lambda p: allowed_fn(p, cwd=cwd)) if cwd else allowed_fn
    if (rg_exe := find_rg_fn()) and (
        rg_out := fs_tools.glob_with_rg(rg_exe, base, rel_base, globs, cap, full=full_mode, allowed_fn=allow_fn)
    ) is not None:
        return rg_out
    return fs_tools.glob_python(base, rel_base, globs, cap, full=full_mode, allowed_fn=allow_fn, walker_fn=_iter_visible_tree)


@act.safe
def delete_file(path: str, cwd: str | None = None) -> str:
    """Delete a single regular file (refuses directories and symlinks/junctions)."""
    perm_fn = _cfg("_request_acp_permission", act._request_acp_permission)
    full, unresolved, parent_real = confinement.resolve_delete_target(path, cwd=cwd)
    perm_fn("delete_file", f"delete_file {confinement.shown(full, cwd=cwd)}", path=full, cwd=parent_real)
    if config.is_junction_or_symlink(unresolved) or config.is_junction_or_symlink(full):
        raise ValueError(f"refusing to delete symlink/junction: {confinement.shown(unresolved, cwd=cwd)}")
    os.unlink(full)
    return f"Deleted {confinement.shown(full, cwd=cwd)}"


# ---------------------------------------------------------------- shell tools
def _command_env(workdir: str) -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    extra = [str(c) for c in (Path(workdir) / ".venv" / "Scripts", Path(workdir) / "venv" / "Scripts") if c.is_dir()]
    if extra:
        env["PATH"] = os.pathsep.join(extra) + os.pathsep + env.get("PATH", "")
    return env


def _shell_argv(shell: str, command: str, *, utf8_ps: bool = False) -> tuple[str, list[str]]:
    sh = (shell or "cmd").strip().lower()
    if sh in ("powershell", "pwsh", "ps"):
        exe = (
            shutil.which("pwsh")
            if sh == "pwsh"
            else (shutil.which("powershell.exe") or shutil.which("powershell") or "powershell.exe")
        )
        body = ("[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false); " + command) if utf8_ps else command
        return exe or "powershell.exe", ["-NoProfile", "-NonInteractive", "-Command", body]
    return "cmd.exe", ["/d", "/s", "/c", command]


def _run_popen_streaming(proc: subprocess.Popen, *, timeout: int, call_id: str) -> tuple[bytes, str]:
    """Read combined stdout/stderr from ``proc`` while emitting throttled live progress."""
    head = bytearray()
    tail = bytearray()
    total_bytes = 0
    buf_lock = threading.Lock()
    eof = threading.Event()
    max_bytes = int(_cfg("_MAX_STREAM_BYTES", _MAX_STREAM_BYTES))
    progress_interval = float(_cfg("_RUN_PROGRESS_INTERVAL_S", act._RUN_PROGRESS_INTERVAL_S))
    head_cap = max(1, max_bytes // 2)
    tail_cap = max(1, max_bytes - head_cap)

    def _reader() -> None:
        nonlocal total_bytes
        try:
            assert proc.stdout is not None
            read_fn = getattr(proc.stdout, "read1", proc.stdout.read)
            while chunk := read_fn(4096):
                with buf_lock:
                    total_bytes += len(chunk)
                    if len(head) < head_cap:
                        take = head_cap - len(head)
                        head.extend(chunk[:take])
                        rem_chunk = chunk[take:]
                    else:
                        rem_chunk = chunk
                    if rem_chunk:
                        if len(rem_chunk) >= tail_cap:
                            tail[:] = rem_chunk[-tail_cap:]
                        else:
                            tail.extend(rem_chunk)
                            if len(tail) > tail_cap * 2:
                                del tail[:-tail_cap]
        except (OSError, ValueError):
            pass
        finally:
            eof.set()

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    deadline = time.monotonic() + float(timeout)
    last_emit = time.monotonic()
    last_total = 0
    timed_out = False
    while not eof.is_set():
        rem = deadline - time.monotonic()
        if rem <= 0:
            timed_out = True
            break
        eof.wait(timeout=min(0.25, max(0.05, progress_interval), rem))
        now = time.monotonic()
        if call_id and not eof.is_set() and (now - last_emit) >= progress_interval:
            with buf_lock:
                cur_total = total_bytes
                if cur_total > last_total:
                    src = tail if tail else head
                    tail_bytes = bytes(src[-8192:])
                else:
                    tail_bytes = b""
            if tail_bytes:
                last_total = cur_total
                last_emit = now
                skip = 0
                while skip < 3 and skip < len(tail_bytes) and (tail_bytes[skip] & 0xC0) == 0x80:
                    skip += 1
                preview = tail_bytes[skip:].decode("utf-8", errors="replace")[-2000:]
                act._emit_activity(id=call_id, tool="run_command", phase="progress", preview=preview)
    if not timed_out:
        rem = deadline - time.monotonic()
        if rem <= 0:
            timed_out = True
        else:
            try:
                proc.wait(timeout=rem)
            except subprocess.TimeoutExpired:
                timed_out = True
    if timed_out:
        winplat.kill_tree(proc.pid)
        eof.wait(timeout=3.0)
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        status = f"killed after {timeout}s timeout"
    else:
        status = f"exit code {proc.returncode}"
    t.join(timeout=1.0)
    if proc.stdout is not None and not t.is_alive():
        try:
            proc.stdout.close()
        except (OSError, ValueError):
            pass
    with buf_lock:
        if len(tail) > tail_cap:
            del tail[:-tail_cap]
        omitted = total_bytes - len(head) - len(tail)
        if omitted > 0:
            marker = f"\n... ({omitted} bytes omitted from {total_bytes} bytes total) ...\n".encode("ascii")
            return bytes(head) + marker + bytes(tail), status
        return bytes(head) + bytes(tail), status


@act.safe
def run_command(
    command: str,
    timeout_seconds: int = 120,
    cwd: str = ".",
    shell: str = "cmd",
    use_client_terminal: bool = False,
) -> str:
    """Run a command with cmd.exe (default) or powershell (shell='powershell'). Returns exit code and combined output (max timeout 600s).
    Set use_client_terminal=True to run inside the connected ACP client's terminal when supported."""
    full_mode = bool(_cfg("FULL", False))
    root = str(_cfg("ROOT", ""))
    sandbox_path = str(_cfg("SANDBOX_PATH", config.SANDBOX_PATH))
    allow_network = bool(_cfg("ALLOW_NETWORK", False))
    extra_rx = _cfg("EXTRA_RX", ())
    resolve_fn = _cfg("resolve", confinement.resolve)
    perm_fn = _cfg("_request_acp_permission", act._request_acp_permission)

    timeout = max(1, min(int(timeout_seconds or 120), 600))
    call_id = act._current_call_id.get()
    if full_mode:
        workdir = resolve_fn(cwd)
        if not os.path.isdir(workdir):
            raise ValueError(f"{confinement.shown(workdir)} is not a directory")
        perm_fn("run_command", f"$ {command[:180]}", cwd=workdir)
        if use_client_terminal or config.setting("AGY_GEMINI_CLIENT_TERMINAL").strip().lower() in ("1", "true", "yes"):
            br = client_proxy.resolve_bridge(workdir, sid=act._current_turn_sid.get(), allow_ambiguous=False)
            if br and br.get("rpc_url") and (br.get("client_capabilities") or {}).get("terminal"):
                tid = ""
                needs_kill = False
                try:
                    t_cmd, t_args = _shell_argv(shell, command)
                    created = client_proxy.call_acp_client(
                        br, "terminal/create", {"sessionId": br["sid"], "command": t_cmd, "args": t_args, "cwd": workdir}, timeout=15.0
                    )
                    if (tid := str((created or {}).get("terminalId") or "")):
                        needs_kill = True
                        if call_id:
                            act._emit_activity(id=call_id, tool="run_command", phase="progress", terminal_id=tid)
                        exit_info = client_proxy.call_acp_client(
                            br, "terminal/wait_for_exit", {"sessionId": br["sid"], "terminalId": tid}, timeout=float(timeout)
                        )
                        needs_kill = False
                        out_info = client_proxy.call_acp_client(
                            br, "terminal/output", {"sessionId": br["sid"], "terminalId": tid}, timeout=15.0
                        )
                        code = (exit_info or {}).get("exitCode")
                        return f"[{f'exit code {code}' if code is not None else 'exited'}]\n{act._truncate(str((out_info or {}).get('output') or ''))}"
                except client_proxy.SessionCancelledError:
                    raise
                except RuntimeError:
                    pass
                finally:
                    if tid:
                        if needs_kill:
                            try:
                                client_proxy.call_acp_client(
                                    br, "terminal/kill", {"sessionId": br["sid"], "terminalId": tid}, timeout=5.0
                                )
                            except (client_proxy.SessionCancelledError, RuntimeError):
                                pass
                        try:
                            client_proxy.call_acp_client(
                                br, "terminal/release", {"sessionId": br["sid"], "terminalId": tid}, timeout=5.0
                            )
                        except (client_proxy.SessionCancelledError, RuntimeError):
                            pass
        exe, argv = _shell_argv(shell, command, utf8_ps=True)
        cmd_arg: str | list[str] = f'cmd.exe /d /s /c "{command}"' if exe == "cmd.exe" else [exe, *argv]
        proc = subprocess.Popen(
            cmd_arg,
            cwd=workdir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=_command_env(workdir),
            creationflags=winplat.CREATE_NO_WINDOW | winplat.CREATE_NEW_PROCESS_GROUP,
        )
        out, status = _run_popen_streaming(proc, timeout=timeout, call_id=call_id)
        return f"[{status}]\n{act._truncate(out.decode('utf-8', errors='replace'))}"

    workdir = root
    if cwd and cwd.strip() not in (".", sandbox_path, sandbox_path + "/"):
        workdir = resolve_fn(cwd, write=True)
        if confinement._matching_root(workdir) is None:
            raise ValueError(f"'{cwd}' is protected and read-only")
        if not os.path.isdir(workdir):
            raise ValueError(f"{confinement.shown(workdir)} is not a directory")
    perm_fn("run_command", f"$ {command[:180]}", cwd=workdir)
    code, out, err, timed_out = sandbox.run(
        command,
        workdir,
        timeout=timeout,
        allow_network=allow_network,
        grant_root=workdir,
        extra_rx=extra_rx,
    )
    text = (out.rstrip("\n") + "\n" + err) if (out and err.strip()) else (err if err.strip() else out)
    return f"[{f'killed after {timeout}s timeout' if timed_out else f'exit code {code}'}]\n{act._truncate(text)}"


# ---------------------------------------------------------------- inbox & ACP client tools
@act.safe
def report_progress(message: str, project: str = ".") -> str:
    """Send an intermediate progress message to the connected ACP client."""
    if not (message or "").strip():
        raise ValueError("message is required")
    return "Progress update sent."


@act.safe
def submit_answer(project: str, question_id: str, answer: str) -> str:
    """Submit the final Markdown answer for a bridged `[qN | ...]` prompt.
    project: project folder from the prompt header. question_id: e.g. q1. answer: final Markdown answer."""
    if not isinstance(project, str) or not project.strip():
        raise ValueError("project is required (the workspace-relative folder the question is about)")
    resolve_fn = _cfg("resolve", confinement.resolve)
    full = resolve_fn(project)
    if not os.path.isdir(full):
        raise ValueError(f"{confinement.shown(full)} is not a directory")
    return inbox.submit_answer(full, question_id, answer)


@act.safe
def update_plan(entries: list[dict], project: str = ".") -> str:
    """Publish a structured execution plan to the connected ACP client (renders as a native plan card when supported).
    entries: list of {"content": str, "status": "pending"|"in_progress"|"completed", "priority"?: "high"|"medium"|"low"}."""
    if not isinstance(entries, list) or not entries:
        raise ValueError("entries must be a non-empty list of plan step dicts with 'content' and 'status'")
    valid = sum(1 for e in entries if isinstance(e, dict) and str(e.get("content") or "").strip())
    if not valid:
        raise ValueError("entries must contain at least one step with non-empty 'content'")
    return f"Published plan ({valid} step{'s' if valid != 1 else ''})."


@act.safe
def ask_user(message: str, options: list[str] | None = None, project: str = ".") -> str:
    """Ask the user a structured question mid-turn via ACP elicitation/create (when supported by the connected client).
    Pass `options` for a multiple-choice prompt, or omit for free-text input."""
    if not isinstance(message, str) or not message.strip():
        raise ValueError("message is required")
    br = proxy_server._require_bridge(project, tool_label="ask_user")
    elicit = ((br or {}).get("client_capabilities") or {}).get("elicitation")
    if not br or not br.get("rpc_url") or not (isinstance(elicit, dict) and elicit.get("form") is not None):
        return "The connected client does not advertise ACP elicitation form support."
    clean_opts = [str(o).strip() for o in (options or ()) if str(o).strip()]
    prop = {"type": "string", **({"enum": clean_opts} if clean_opts else {})}
    res = client_proxy.call_acp_client(
        br,
        "elicitation/create",
        {
            "sessionId": br["sid"],
            "mode": "form",
            "message": message.strip(),
            "requestedSchema": {"type": "object", "properties": {"answer": prop}, "required": ["answer"]},
        },
        timeout=300.0,
    )
    return json.dumps(res, ensure_ascii=False)


@act.safe
def mcp_search(query: str = "", server: str = "", refresh: bool = False, limit: int = 10) -> str:
    """Find tools from attached client MCP servers and inspect their schemas before invoking them with mcp_call.
    Call with no arguments to list all attached MCP servers, tool counts, and status/errors.
    Pass `query` (keywords, purpose, or exact tool name) and/or `server` (server name) to search tool schemas."""
    br = proxy_server._require_bridge("", tool_label="mcp_search", missing_detail="with attached MCP servers", require_mcp=False)
    servers_info, all_tools = client_proxy.discover_client_inventory(bridge=br, refresh=bool(refresh))
    client_kinds = {str(br.get("client_kind") or "").strip()} if isinstance(br, dict) and br.get("client_kind") else set()
    direct_servers = {
        str(s.get("name") or "")
        for s in servers_info
        if proxy_server._should_expose_direct({"server": s.get("name"), "native": s.get("native")}, client_kinds=client_kinds)
    }

    q = (query or "").strip()
    srv_q = (server or "").strip()
    deferred_servers = [s for s in servers_info if str(s.get("name") or "") not in direct_servers]
    deferred_tools = [t for t in all_tools if str(t.get("server") or "") not in direct_servers]

    if not q and not srv_q:
        sample_by_srv: dict[str, list[str]] = {}
        for t in deferred_tools:
            sname = str(t.get("server") or "")
            bucket = sample_by_srv.setdefault(sname, [])
            if len(bucket) < 5:
                bucket.append(str(t.get("name") or ""))
        overview = [
            {**s, **({"sample_tools": sample_by_srv[s["name"]]} if sample_by_srv.get(s["name"]) else {})}
            for s in deferred_servers
        ]
        payload: dict[str, object] = {
            "servers": overview,
            "total_tools": len(deferred_tools),
        }
        if direct_servers:
            payload["direct_servers"] = sorted(direct_servers)
        if not overview:
            payload["notice"] = "No external client MCP servers are attached to this session."
        else:
            payload["notice"] = "Pass query and/or server to inspect tool schemas, then call mcp_call(server=..., name=..., arguments={...})."
        return json.dumps(payload, ensure_ascii=False)

    pool = deferred_tools
    if srv_q:
        srv_norm = client_proxy._norm_id(srv_q)
        if any(client_proxy._norm_id(ds) == srv_norm or ds.lower() == srv_q.lower() for ds in direct_servers):
            pool = all_tools
    matched, total = client_proxy.search_client_tools(pool, query=q, server=srv_q, limit=limit)
    out_tools = [
        {
            "server": str(t.get("server") or ""),
            "name": str(t.get("name") or ""),
            "description": str(t.get("description") or ""),
            "inputSchema": t.get("inputSchema") or {"type": "object", "properties": {}},
        }
        for t in matched
    ]
    res_payload: dict[str, object] = {"tools": out_tools}
    if total > len(out_tools):
        res_payload["notice"] = f"More tools matched than shown ({total - len(out_tools)} omitted). Search a more specific query or pass server=..."
    elif not out_tools:
        res_payload["servers"] = [
            {
                "name": s["name"],
                "status": s["status"],
                "tool_count": s["tool_count"],
                **({"error": s["error"]} if s.get("error") else {}),
            }
            for s in deferred_servers
        ]
        res_payload["notice"] = "No matching tools found. Check the available server names above or retry with refresh=True."
    return json.dumps(res_payload, ensure_ascii=False)


@act.safe
def mcp_call(name: str, arguments: dict | None = None, server: str = "") -> str:
    """Invoke any tool from an attached client MCP server by exact name (find servers and schemas with mcp_search first).
    name: exact MCP tool name. arguments: JSON object of arguments for that tool. server: MCP server name from mcp_search (required if multiple servers define the same tool name)."""
    # Handled in ProxyMCPServer.call_tool to preserve native ImageContent/AudioContent and structured output;
    # fallback below supports direct Python invocation in tests.
    orig_name = str(name or "").strip()
    if not orig_name:
        raise ValueError("name is required")
    br = proxy_server._require_bridge("", tool_label="mcp_call", missing_detail=f"providing {orig_name!r}", require_mcp=True)
    res = client_proxy.call_tool(br, orig_name, arguments if isinstance(arguments, dict) else {}, server=str(server or "").strip())
    return proxy_server._build_client_tool_result(res)[1]


def _async_offload(fn):
    """Wrap a synchronous tool function so MCP invocations offload blocking I/O to a worker thread."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    return wrapper


def register_tools(mcp_server: proxy_server.ProxyMCPServer, *, full: bool, allow_network: bool) -> None:
    """Register native AGY-Gemini tools on ``mcp_server`` with thread-offloaded async handlers."""
    if not full:
        mcp_server.tool(annotations=READ)(_async_offload(list_files))
    mcp_server.tool(annotations=READ)(_async_offload(read_file))
    mcp_server.tool(annotations=WRITE)(_async_offload(write_file))
    mcp_server.tool(annotations=WRITE)(_async_offload(edit_file))
    mcp_server.tool(annotations=READ)(_async_offload(search))
    mcp_server.tool(annotations=READ)(_async_offload(glob))
    if not full:
        mcp_server.tool(annotations=WRITE)(_async_offload(delete_file))
    mcp_server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=allow_network))(
        _async_offload(run_command)
    )
    mcp_server.tool(annotations=READ)(_async_offload(report_progress))
    mcp_server.tool(annotations=WRITE)(_async_offload(submit_answer))
    mcp_server.tool(annotations=READ)(_async_offload(update_plan))
    mcp_server.tool(annotations=READ)(_async_offload(ask_user))
    mcp_server.tool(annotations=READ)(_async_offload(mcp_search))
    mcp_server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))(
        _async_offload(mcp_call)
    )
