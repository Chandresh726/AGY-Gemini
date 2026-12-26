"""Agent Skills (`SKILL.md`) discovery, frontmatter parsing, and prompt formatting."""

from __future__ import annotations

import dataclasses
import html
import os
import re
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agy_gemini.core import config

SKILL_FILENAME = "SKILL.md"
SKILLS_VIRTUAL_PREFIX = "/skills"

PROJECT_SKILL_REL_DIRS: tuple[str, ...] = (
    ".agents/skills",
    ".claude/skills",
    ".codex/skills",
    ".gemini/skills",
)
USER_SKILL_REL_DIRS: tuple[str, ...] = (
    ".agents/skills",
    ".claude/skills",
    ".codex/skills",
    ".gemini/skills",
)

MAX_SKILLS = 64
MAX_DESC_CHARS = 240
MAX_SKILL_BODY_CHARS = 65_536

_VALID_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_FRONTMATTER_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$")
_LEADING_SLASH_SKILL_RE = re.compile(r"^(?P<ws>\s*)/(?P<name>[A-Za-z0-9][A-Za-z0-9._-]{0,63})(?P<rest>(?:\s+.*)?)$", re.S)
_INLINE_DOLLAR_SKILL_RE = re.compile(r"(?<![A-Za-z0-9_./\\-])\$(?P<name>[A-Za-z0-9][A-Za-z0-9._-]{0,63})(?![A-Za-z0-9_.-])")


@dataclasses.dataclass(frozen=True)
class Skill:
    """A discovered Agent Skill backed by a `SKILL.md` file."""

    name: str
    description: str
    skill_file: Path
    root_dir: Path
    scope: str  # "project" | "extra" | "user"
    source_root: Path
    user_invocable: bool = True
    disable_model_invocation: bool = False
    argument_hint: str = ""


def _split_env_dirs(raw: str | None) -> list[str]:
    if not raw:
        return []
    sep = ";" if os.name == "nt" else ":"
    parts = re.split(rf"[{re.escape(sep)}\n]", raw)
    return [p.strip().strip('"') for p in parts if p.strip().strip('"')]


_DOUBLE_QUOTE_ESC_RE = re.compile(r'\\(["\\nt])')
_DOUBLE_QUOTE_ESC_MAP = {'"': '"', "\\": "\\", "n": "\n", "t": "\t"}
_DISCOVER_CACHE_TTL_S = 3.0
_DISCOVER_CACHE_LOCK = threading.Lock()
_DISCOVER_CACHE: dict[tuple[Any, ...], tuple[float, list[Skill]]] = {}


def clear_cache() -> None:
    """Clear the short-TTL skill discovery cache."""
    with _DISCOVER_CACHE_LOCK:
        _DISCOVER_CACHE.clear()


def _unquote_scalar(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        inner = s[1:-1]
        if s[0] == '"':
            inner = _DOUBLE_QUOTE_ESC_RE.sub(lambda m: _DOUBLE_QUOTE_ESC_MAP[m.group(1)], inner)
        else:
            inner = inner.replace("''", "'")
        return inner
    return s


def _parse_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "yes", "1", "on"):
            return True
        if low in ("false", "no", "0", "off"):
            return False
    return default


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse leading YAML frontmatter from `SKILL.md` without external dependencies.

    Returns `(metadata_dict, body_markdown)`. Supports quoted/unquoted scalars,
    booleans, and YAML block scalars (`|`, `|-`, `>`, `>-`).
    """
    cleaned = (text or "").lstrip("\ufeff")
    lines = cleaned.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, cleaned

    end_idx = -1
    for i in range(1, len(lines)):
        if lines[i].strip() in ("---", "..."):
            end_idx = i
            break
    if end_idx == -1:
        return {}, cleaned

    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1 :]).lstrip("\r\n")
    meta: dict[str, Any] = {}

    i = 0
    while i < len(fm_lines):
        raw_line = fm_lines[i]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        # Only parse top-level keys (column 0). Nested blocks are skipped cleanly.
        if raw_line[0].isspace():
            i += 1
            continue
        m = _FRONTMATTER_KEY_RE.match(raw_line)
        if not m:
            i += 1
            continue
        key = m.group(1).strip().lower()
        rest = m.group(2).strip()

        if rest in ("|", "|-", "|+", ">", ">-", ">+"):
            folded = rest.startswith(">")
            block: list[str] = []
            i += 1
            indent: int | None = None
            while i < len(fm_lines):
                ln = fm_lines[i]
                if ln.strip() == "":
                    block.append("")
                    i += 1
                    continue
                lead_ws = len(ln) - len(ln.lstrip(" "))
                if lead_ws == 0:
                    break
                if indent is None:
                    indent = lead_ws
                block.append(ln[min(indent, lead_ws) :])
                i += 1
            while block and block[-1] == "":
                block.pop()
            if folded:
                meta[key] = " ".join(part.strip() for part in block if part.strip())
            else:
                meta[key] = "\n".join(block)
            continue

        if rest == "":
            # Nested mapping or list — collect simple scalar lines only if needed, otherwise skip.
            i += 1
            while i < len(fm_lines) and (fm_lines[i].strip() == "" or fm_lines[i][0].isspace()):
                i += 1
            continue

        # Strip inline comment on unquoted scalars (including leading `# comment`)
        if rest.startswith("#"):
            rest = ""
        elif rest[0] not in ("'", '"') and " #" in rest:
            rest = rest.split(" #", 1)[0].rstrip()
        if not rest:
            meta[key] = ""
            i += 1
            continue
        unquoted = _unquote_scalar(rest)
        low = unquoted.lower()
        if rest[0] not in ("'", '"') and low in ("true", "false"):
            meta[key] = low == "true"
        else:
            meta[key] = unquoted
        i += 1

    return meta, body


def _truncate_description(raw: str) -> str:
    flat = re.sub(r"\s+", " ", (raw or "")).strip()
    if len(flat) <= MAX_DESC_CHARS:
        return flat
    return flat[: MAX_DESC_CHARS - 1].rstrip() + "…"


def _fallback_description(body: str) -> str:
    for line in (body or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("```"):
            continue
        return _truncate_description(s)
    return ""


def _load_skill_file(skill_file: Path, *, scope: str, source_root: Path) -> Skill | None:
    try:
        expected_root = skill_file.parent.resolve(strict=True)
        real_source = source_root.resolve(strict=True)
        if scope == "project" and not config.is_under(str(expected_root), str(real_source)):
            return None
        real_file = skill_file.resolve(strict=True)
        if not real_file.is_file():
            return None
        if not config.is_under(str(real_file), str(expected_root)):
            return None
        root_dir = expected_root
        raw = real_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    meta, body = parse_frontmatter(raw)
    raw_name = str(meta.get("name") or root_dir.name).strip()
    if not raw_name or not _VALID_NAME_RE.match(raw_name):
        return None
    desc = _truncate_description(str(meta.get("description") or "")) or _fallback_description(body)
    if not desc:
        desc = f"Use the {raw_name} skill."

    user_invocable = _parse_bool(meta.get("user-invocable", meta.get("user_invocable")), True)
    disable_model = _parse_bool(
        meta.get("disable-model-invocation", meta.get("disable_model_invocation")),
        False,
    )
    arg_hint = str(meta.get("argument-hint") or meta.get("argument_hint") or "").strip()[:120]

    return Skill(
        name=raw_name,
        description=desc,
        skill_file=real_file,
        root_dir=root_dir,
        scope=scope,
        source_root=source_root,
        user_invocable=user_invocable,
        disable_model_invocation=disable_model,
        argument_hint=arg_hint,
    )


def skill_search_roots(
    cwd: str | None = None,
    *,
    extra_dirs: Sequence[str | Path] | None = None,
    include_user: bool = True,
) -> list[tuple[str, Path]]:
    """Return ordered `(scope, path)` candidate roots (highest precedence first)."""
    roots: list[tuple[str, Path]] = []
    seen: set[str] = set()

    def _add(scope: str, path: Path) -> None:
        try:
            expanded = path.expanduser()
            key = os.path.normcase(os.path.realpath(str(expanded)))
        except OSError:
            return
        if key in seen:
            return
        seen.add(key)
        roots.append((scope, expanded))

    if cwd:
        base = Path(cwd)
        if base.is_dir():
            for rel in PROJECT_SKILL_REL_DIRS:
                _add("project", base / rel)

    raw_extras: list[str | Path] = list(extra_dirs) if extra_dirs is not None else _split_env_dirs(os.environ.get("AGY_GEMINI_SKILLS_DIRS"))
    for item in raw_extras:
        _add("extra", Path(item))

    if include_user:
        home = Path.home()
        for rel in USER_SKILL_REL_DIRS:
            _add("user", home / rel)
        _add("user", config.HOME / "skills")

    return roots


def discover_skills(
    cwd: str | None = None,
    *,
    extra_dirs: Sequence[str | Path] | None = None,
    include_user: bool = True,
) -> list[Skill]:
    """Discover `SKILL.md` skills across project, extra, and user roots.

    Precedence: project-local > extra dirs (`AGY_GEMINI_SKILLS_DIRS`) > user-global.
    Duplicate names (case-insensitive) keep the highest-precedence definition.
    """
    cache_key = (
        os.path.normcase(os.path.abspath(cwd)) if cwd else "",
        tuple(str(d) for d in (extra_dirs or ())),
        bool(include_user),
        os.environ.get("AGY_GEMINI_SKILLS_DIRS", ""),
        str(config.HOME),
        str(Path.home()) if include_user else "",
    )
    now = time.monotonic()
    with _DISCOVER_CACHE_LOCK:
        cached = _DISCOVER_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) < _DISCOVER_CACHE_TTL_S:
            return list(cached[1])

    by_name: dict[str, Skill] = {}
    for scope, root in skill_search_roots(cwd=cwd, extra_dirs=extra_dirs, include_user=include_user):
        if not root.is_dir():
            continue
        try:
            real_root = root.resolve(strict=True)
        except OSError:
            continue

        # Support an extra dir pointing directly to a single skill directory.
        direct_file = real_root / SKILL_FILENAME
        if direct_file.is_file():
            sk = _load_skill_file(direct_file, scope=scope, source_root=real_root)
            if sk and sk.name.lower() not in by_name:
                by_name[sk.name.lower()] = sk
            continue

        try:
            entries = sorted(real_root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue

        for child in entries:
            if child.name.startswith("."):
                continue
            try:
                if not child.is_dir():
                    continue
            except OSError:
                continue
            cand = child / SKILL_FILENAME
            if not cand.is_file():
                continue
            sk = _load_skill_file(cand, scope=scope, source_root=real_root)
            if sk and sk.name.lower() not in by_name:
                by_name[sk.name.lower()] = sk

    result = sorted(by_name.values(), key=lambda s: s.name.lower())
    with _DISCOVER_CACHE_LOCK:
        if len(_DISCOVER_CACHE) > 64:
            _DISCOVER_CACHE.clear()
        _DISCOVER_CACHE[cache_key] = (time.monotonic(), result)
    return list(result)


def find_skill(
    name: str,
    cwd: str | None = None,
    *,
    extra_dirs: Sequence[str | Path] | None = None,
    include_user: bool = True,
) -> Skill | None:
    """Find a discovered skill by exact name (case-insensitive)."""
    target = (name or "").strip().lower()
    if not target:
        return None
    for sk in discover_skills(cwd=cwd, extra_dirs=extra_dirs, include_user=include_user):
        if sk.name.lower() == target:
            return sk
    return None


def sandbox_virtual_root(skill: Skill) -> str:
    return f"{SKILLS_VIRTUAL_PREFIX}/{skill.name}"


def display_path(skill: Skill, *, sandbox: bool = False) -> str:
    if sandbox:
        return f"{sandbox_virtual_root(skill)}/{SKILL_FILENAME}"
    return skill.skill_file.as_posix()


def display_root(skill: Skill, *, sandbox: bool = False) -> str:
    if sandbox:
        return sandbox_virtual_root(skill)
    return skill.root_dir.as_posix()


def read_skill_body(skill: Skill) -> str:
    """Read the markdown body of a skill's `SKILL.md` with root confinement."""
    real_file = os.path.realpath(str(skill.skill_file))
    real_root = os.path.realpath(str(skill.root_dir))
    if not config.is_under(real_file, real_root):
        raise ValueError(f"skill file escapes its root directory: {skill.name}")
    raw = Path(real_file).read_text(encoding="utf-8", errors="replace")
    _, body = parse_frontmatter(raw)
    text = body.strip()
    if len(text) > MAX_SKILL_BODY_CHARS:
        text = text[:MAX_SKILL_BODY_CHARS].rstrip() + "\n\n... [truncated]"
    return text


def format_catalog_section(skills: Sequence[Skill], *, sandbox: bool = False) -> str:
    """Format the compact `[Available Skills]` preamble section for Gemini."""
    eligible = [s for s in skills if not s.disable_model_invocation]
    if not eligible:
        return ""
    shown = eligible[:MAX_SKILLS]
    lines = [
        "[Available Skills]",
        "Read a skill's SKILL.md with read_file when a task matches:",
    ]
    for sk in shown:
        lines.append(f"- {sk.name}: {sk.description} ({display_path(sk, sandbox=sandbox)})")
    if len(eligible) > MAX_SKILLS:
        lines.append(f"... ({len(eligible) - MAX_SKILLS} more skills omitted)")
    return "\n".join(lines)


def format_invoked_skill(skill: Skill, *, sandbox: bool = False) -> str:
    """Format an explicitly invoked skill's full instructions for turn injection."""
    body = read_skill_body(skill)
    name_esc = html.escape(skill.name, quote=True)
    path_esc = html.escape(display_path(skill, sandbox=sandbox), quote=True)
    root_esc = html.escape(display_root(skill, sandbox=sandbox), quote=True)
    return f'<skill name="{name_esc}" path="{path_esc}" root="{root_esc}">\n{body}\n</skill>'


def expand_skill_mentions(
    text: str,
    skills_by_name: dict[str, Skill],
    *,
    sandbox: bool = False,
    already_injected: set[str] | None = None,
) -> tuple[str, list[Skill]]:
    """Expand leading `/skill-name` or inline `$skill-name` references in a prompt.

    Returns `(expanded_text, newly_injected_skills)`.
    """
    if not text or not skills_by_name:
        return text, []

    seen = set(already_injected or ())
    injected: list[Skill] = []
    working = text

    # 1. Leading `/skill-name [args...]`
    m = _LEADING_SLASH_SKILL_RE.match(working)
    if m:
        key = m.group("name").lower()
        sk = skills_by_name.get(key)
        if sk is not None and sk.user_invocable:
            if key not in seen:
                seen.add(key)
                injected.append(sk)
            rest = (m.group("rest") or "").strip()
            working = rest if rest else f"Apply the {sk.name} skill."

    # 2. Inline `$skill-name` mentions
    for match in _INLINE_DOLLAR_SKILL_RE.finditer(working):
        key = match.group("name").lower()
        sk = skills_by_name.get(key)
        if sk is not None and sk.user_invocable and key not in seen:
            seen.add(key)
            injected.append(sk)

    if not injected:
        return working, []

    blocks: list[str] = []
    actually_injected: list[Skill] = []
    for sk in injected:
        try:
            blocks.append(format_invoked_skill(sk, sandbox=sandbox))
            actually_injected.append(sk)
        except (OSError, ValueError):
            pass
    if not blocks:
        return working, []
    return "\n\n".join(blocks) + "\n\n" + working, actually_injected
