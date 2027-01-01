"""Pure file-editing, ripgrep-streaming, search, and glob helpers for the MCP server."""

from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable, Iterable
from pathlib import Path

from agy_gemini.core import config, winplat

SKIP_DIRS = {
    ".git", "node_modules", ".venv", "__pycache__", ".next", ".turbo",
    "dist", "build", "out", "coverage", config.STATE_FOLDER,
}
SKIP_FILE_GLOBS = ("*.tsbuildinfo", "*.map", "*.min.js", "*.min.css")


def format_read_chunk(fd: int, offset: int = 1, limit: int = 2000) -> str:
    start, lim = max(int(offset or 1), 1), max(1, min(int(limit or 2000), 20000))
    chunk, total = [], 0
    with open(fd, encoding="utf-8", errors="replace") as f:
        for idx, line in enumerate(f, 1):
            total = idx
            if start <= idx < start + lim:
                chunk.append((idx, line))
    if total == 0:
        return "(empty file)"
    end = chunk[-1][0] if chunk else start - 1
    header = f"[lines {start}-{end} of {total}]" if chunk else f"[offset {start} past end of {total} lines]"
    body = "".join(f"{i}|{line}" for i, line in chunk)
    if body and not body.endswith("\n"):
        body += "\n"
    return header + "\n" + body + (f"... ({total - end} more lines)" if chunk and end < total else "")


def best_line_hints(text: str, old_string: str, limit: int = 3) -> str:
    needle = next((ln.strip() for ln in old_string.splitlines() if ln.strip()), "")
    if not needle:
        return ""
    tokens = re.findall(r"[A-Za-z0-9_]{3,}", needle)[:5]
    hits = [
        idx for idx, line in enumerate(text.splitlines(), 1)
        if (s := line.strip()) and (needle in s or (tokens and sum(t in s for t in tokens) >= max(1, len(tokens) // 2 + 1)))
    ][:limit]
    return f" (closest line(s): {', '.join(map(str, hits))})" if hits else ""


def apply_edit_text(text: str, old_string: str, new_string: str, replace_all: bool = False) -> tuple[str, int]:
    if not old_string:
        raise ValueError("old_string must not be empty")
    target_old, target_new = old_string, new_string
    count = text.count(target_old)
    if count == 0 and "\r\n" in text and "\r\n" not in target_old and "\n" in target_old:
        crlf_old = target_old.replace("\n", "\r\n")
        if (count := text.count(crlf_old)):
            target_old, target_new = crlf_old, target_new.replace("\r\n", "\n").replace("\n", "\r\n")
    if count > 0:
        if count > 1 and not replace_all:
            raise ValueError(f"old_string matches {count} times; add context or set replace_all")
        return (text.replace(target_old, target_new) if replace_all else text.replace(target_old, target_new, 1)), (count if replace_all else 1)

    eol = "\r\n" if "\r\n" in text else "\n"
    file_lines = text.splitlines(keepends=True)
    old_lines = [ln.strip() for ln in old_string.splitlines()]
    while old_lines and not old_lines[0]:
        old_lines.pop(0)
    while old_lines and not old_lines[-1]:
        old_lines.pop()
    if old_lines and len(old_lines) <= len(file_lines):
        span = len(old_lines)
        matches = [
            i for i in range(len(file_lines) - span + 1)
            if all(file_lines[i + j].strip() == old_lines[j] for j in range(span))
        ]
        if len(matches) == 1:
            idx = matches[0]
            file_indent = file_lines[idx][:len(file_lines[idx]) - len(file_lines[idx].lstrip())]
            old_first = next((ln for ln in old_string.splitlines() if ln.strip()), "")
            old_indent = old_first[:len(old_first) - len(old_first.lstrip())]
            rebuilt = [
                eol if not ln.strip() else
                (file_indent + ln[len(old_indent):] + eol) if (old_indent and ln.startswith(old_indent)) else
                ((file_indent if not old_indent and not ln.startswith((" ", "\t")) else "") + ln + eol)
                for ln in new_string.splitlines()
            ]
            if not file_lines[idx + span - 1].endswith(("\n", "\r\n")) and rebuilt:
                rebuilt[-1] = rebuilt[-1].rstrip("\r\n")
            return "".join(file_lines[:idx]) + "".join(rebuilt) + "".join(file_lines[idx + span:]), 1
        if len(matches) > 1:
            raise ValueError(f"old_string matches {len(matches)}+ spans (ignoring indentation); add context")
    raise ValueError("old_string not found in file" + best_line_hints(text, old_string))


@functools.lru_cache(maxsize=1)
def find_rg() -> str | None:
    if (rg := shutil.which("rg")):
        return rg
    if os.name == "nt" and (lad := os.environ.get("LOCALAPPDATA", "")):
        for cand in (Path(lad) / "Microsoft" / "WinGet" / "Packages").glob("BurntSushi.ripgrep*/**/rg.exe"):
            if cand.is_file():
                return str(cand)
    return None


def expand_brace_globs(glob_pattern: str) -> list[str]:
    pat = (glob_pattern or "*").strip()
    if not (m := re.search(r"\{([^{}]+)\}", pat)):
        return [pat]
    return [x for part in m.group(1).split(",") for x in expand_brace_globs(pat[:m.start()] + part.strip() + pat[m.end():])] or [pat]


def run_rg_stream(args: list[str], *, timeout_s: float, max_results: int,
                  on_line: Callable[[str], str | None]) -> str | None:
    """Stream rg stdout line-by-line, terminating early at ``max_results``."""
    flags = winplat.CREATE_NO_WINDOW if winplat.IS_WINDOWS else 0
    try:
        proc = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    timed_out = False

    def _kill_on_timeout():
        nonlocal timed_out
        timed_out = True
        try:
            proc.kill()
        except OSError:
            pass

    timer = threading.Timer(timeout_s, _kill_on_timeout)
    timer.daemon = True
    timer.start()
    hits: list[str] = []
    capped = False
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            item = on_line(raw.rstrip("\r\n"))
            if item is None:
                continue
            hits.append(item)
            if len(hits) >= max_results:
                hits.append(f"... (max_results {max_results} reached)")
                capped = True
                try:
                    proc.terminate()
                except OSError:
                    pass
                break
    finally:
        timer.cancel()
        try:
            if proc.stdout:
                proc.stdout.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass
    if timed_out and not hits:
        return None
    if capped or hits:
        return "\n".join(hits)
    return "No matches" if proc.returncode in (0, 1) else None


def search_with_rg(
    rg_exe: str, base: str, rel_base: str, pattern: str, file_glob: str,
    mode: str, context: int, max_results: int, *, full: bool,
    allowed_fn: Callable[[str], bool],
) -> str | None:
    args = [rg_exe, "--no-heading", "--color=never", "--line-number", "--with-filename", "--max-filesize", "2M"]
    if not os.path.isfile(base):
        if file_glob and file_glob != "*":
            args.extend(["--glob", file_glob])
        args.extend(x for s in sorted(SKIP_DIRS) for x in ("--glob", f"!{s}/**"))
        args.extend(x for g in SKIP_FILE_GLOBS for x in ("--glob", f"!{g}"))
    if mode == "files":
        args.append("--files-with-matches")
    elif mode == "count":
        args.append("--count")
    elif context > 0:
        args.extend(["-C", str(context), "--field-context-separator", "\t"])
    args.extend(["-e", pattern, base])
    file_cache: dict[str, tuple[bool, str]] = {}

    def _parse(raw: str) -> str | None:
        if raw == "--":
            return "--" if (mode == "content" and context > 0) else None
        if mode == "files":
            fp, tail = raw, ""
        elif context > 0 and (m := re.match(r"^([^\t]+)\t(\d+)\t(.*)$", raw)):
            fp, tail = m.group(1), f"-{m.group(2)}-{m.group(3)[:300]}"
        elif (m := re.match(r"^((?:[A-Za-z]:)?[^:]+):(\d+):(.*)$", raw)):
            fp, tail = m.group(1), f":{m.group(2)}: {m.group(3).rstrip()[:300]}"
        elif (m := re.match(r"^((?:[A-Za-z]:)?[^:]+):(\d+)$", raw)):
            fp, tail = m.group(1), f":{m.group(2)}"
        else:
            return None
        if fp not in file_cache:
            real = "" if config.is_junction_or_symlink(fp) else os.path.realpath(fp)
            ok = bool(real) and config.is_under(real, base) and allowed_fn(real)
            file_cache[fp] = (ok, (fp if full else os.path.relpath(real, rel_base).replace(os.sep, "/")) if ok else "")
        return (file_cache[fp][1] + tail) if file_cache[fp][0] else None

    return run_rg_stream(args, timeout_s=20.0, max_results=max_results, on_line=_parse)


def search_python(
    base: str, rel_base: str, rx: re.Pattern, file_glob: str,
    mode: str, ctx: int, cap: int, *, full: bool,
    allowed_fn: Callable[[str], bool],
    walker_fn: Callable[[str], Iterable[tuple[str, list[str], list[str]]]],
) -> str:
    include_globs = expand_brace_globs(file_glob)
    real_base = os.path.realpath(base)
    is_file = os.path.isfile(base)
    walker = [(os.path.dirname(base), [], [os.path.basename(base)])] if is_file else walker_fn(base)
    hits: list[str] = []
    for dirpath, _, filenames in walker:
        for name in filenames:
            if not is_file and (any(Path(name).match(g) for g in SKIP_FILE_GLOBS) or not any(Path(name).match(g) for g in include_globs)):
                continue
            fp = os.path.join(dirpath, name)
            try:
                if config.is_junction_or_symlink(fp) or os.path.getsize(fp) > 2_000_000:
                    continue
                real = os.path.realpath(fp)
                if not config.is_under(real, real_base) or not allowed_fn(real):
                    continue
                with open(fp, encoding="utf-8", errors="strict") as f:
                    lines = f.read().splitlines()
                sp = fp if full else os.path.relpath(fp, rel_base).replace(os.sep, "/")
                if mode == "files":
                    if any(rx.search(ln) for ln in lines):
                        hits.append(sp)
                elif mode == "count":
                    if (c := sum(1 for ln in lines if rx.search(ln))):
                        hits.append(f"{sp}:{c}")
                else:
                    matched = [i for i, ln in enumerate(lines) if rx.search(ln)]
                    emitted: set[int] = set()
                    for idx in matched:
                        lo, hi = (idx, idx + 1) if ctx == 0 else (max(0, idx - ctx), min(len(lines), idx + ctx + 1))
                        if ctx > 0 and hits and (lo - 1) not in emitted:
                            hits.append("--")
                        for j in range(lo, hi):
                            if j not in emitted:
                                emitted.add(j)
                                sep = ":" if j == idx else "-"
                                hits.append(f"{sp}{sep}{j + 1}{sep} {lines[j].rstrip()[:300]}")
                                if len(hits) >= cap:
                                    return "\n".join(hits) + f"\n... (max_results {cap} reached)"
                if len(hits) >= cap:
                    return "\n".join(hits) + f"\n... (max_results {cap} reached)"
            except (UnicodeDecodeError, OSError):
                continue
    return "\n".join(hits) or "No matches"


def glob_with_rg(
    rg_exe: str, base: str, rel_base: str, globs: list[str], cap: int,
    *, full: bool, allowed_fn: Callable[[str], bool],
) -> str | None:
    args = [rg_exe, "--files", "--no-ignore", "--color=never"]
    for g in globs:
        if g and g != "*":
            args.extend(["--glob", g])
    args.extend(x for s in sorted(SKIP_DIRS) for x in ("--glob", f"!{s}/**"))
    args.append(base)

    def _parse(fp: str) -> str | None:
        if not fp or config.is_junction_or_symlink(fp):
            return None
        real = os.path.realpath(fp)
        if config.is_under(real, base) and allowed_fn(real):
            return fp if full else os.path.relpath(real, rel_base).replace(os.sep, "/")
        return None

    return run_rg_stream(args, timeout_s=15.0, max_results=cap, on_line=_parse)


def glob_python(
    base: str, rel_base: str, globs: list[str], cap: int, *, full: bool,
    allowed_fn: Callable[[str], bool],
    walker_fn: Callable[[str], Iterable[tuple[str, list[str], list[str]]]],
) -> str:
    real_base = os.path.realpath(base)
    real_rel_base = os.path.realpath(rel_base)
    hits: list[str] = []
    for dirpath, _, filenames in walker_fn(base):
        for name in filenames:
            fp = os.path.join(dirpath, name)
            if config.is_junction_or_symlink(fp):
                continue
            rel = os.path.relpath(fp, base).replace(os.sep, "/")
            if not any(Path(rel).match(g) or (g.startswith("**/") and Path(rel).match(g[3:])) or ("/" not in g and Path(name).match(g)) for g in globs):
                continue
            real = os.path.realpath(fp)
            if config.is_under(real, real_base) and allowed_fn(real):
                hits.append(fp if full else os.path.relpath(real, real_rel_base).replace(os.sep, "/"))
                if len(hits) >= cap:
                    return "\n".join([*hits, f"... (max_results {cap} reached)"])
    return "\n".join(hits) or "No matches"
