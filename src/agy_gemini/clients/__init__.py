"""Opt-in ACP client configuration snippets (generic ACP default, optional T3 Code / Zed)."""

from __future__ import annotations

import json

from agy_gemini.core import config

VALID_CLIENTS = ("acp", "t3", "zed", "all")


def render_snippet(exe: str, client: str = "acp") -> str:
    """Return a formatted config snippet for ``client`` ('acp', 't3', 'zed', or 'all')."""
    kind = (client or "acp").strip().lower()
    if kind in ("t3", "t3code", "t3-code"):
        kind = "t3"
    blocks = {
        "acp": (
            "Generic ACP client (stdio): configure your client to launch this command",
            {"command": exe, "args": ["acp"]},
        ),
        "t3": (
            'T3 Code: add under "providerInstances" in %USERPROFILE%\\.t3\\userdata\\settings.json, '
            'then restart T3 Code (AGY-Gemini never edits that file for you)\n'
            'Optional: set CLIENT_PROFILE=t3 in server.env for T3 worktrees/attachments',
            {
                config.DEFAULT_CONNECTOR: {
                    "driver": "acpRegistry",
                    "displayName": config.DEFAULT_CONNECTOR,
                    "enabled": True,
                    "config": {"source": "local", "commandPath": exe, "commandArgs": ["acp"]},
                }
            },
        ),
        "zed": (
            'Zed: add under "agent_servers" in %USERPROFILE%\\.config\\zed\\settings.json',
            {
                config.DEFAULT_CONNECTOR: {
                    "type": "custom",
                    "command": exe,
                    "args": ["acp"],
                    "env": {},
                }
            },
        ),
    }
    if kind not in (*blocks, "all"):
        raise ValueError(f"unknown client {client!r}; choose acp, t3, zed or all")
    parts: list[str] = []
    for name, (title, obj) in blocks.items():
        if kind in (name, "all"):
            body = json.dumps(obj, indent=2)
            shown = body if name == "acp" else body[2:-2]
            parts.append(f"{title}:\n\n{shown}\n")
    return "\n".join(parts)
