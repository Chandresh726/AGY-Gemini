# AGENTS.md — AGY-Gemini Development Guide

Repository-specific notes for coding agents working on AGY-Gemini itself.

## Running Tests

```powershell
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v
```

## Restarting the MCP Server Safely

Do **not** restart the AGY-Gemini MCP server synchronously mid-turn (doing so kills your active MCP connection before `submit_answer` completes).

When changes to `src/agy_gemini/mcp/server.py` (or imported modules) require a server restart, schedule a **detached delayed restart** via `run_command` right before calling `submit_answer`:

```powershell
Start-Process -WindowStyle Hidden -FilePath ".\.venv\Scripts\python.exe" -ArgumentList "-c","import time, subprocess, sys; time.sleep(10); subprocess.run([sys.executable, '-m', 'agy_gemini.cli.main', 'server', 'restart'], check=False)"
```

Give it ~10 seconds so `submit_answer` finishes cleanly before the server restarts.

## Versioning & Releases

Versioning is derived from Git tags (`vMAJOR.MINOR.PATCH`) via `setuptools-scm`, which generates the gitignored `src/agy_gemini/_version.py` at install/build time (zero runtime overhead).

To cut a release locally (and later push tags to GitHub):

```powershell
git tag -a vX.Y.Z -m "Release vX.Y.Z"
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
```

## Repo Hygiene

- Leave `.agy-gemini/` untouched (it holds live bridge inbox state).
- Keep the MCP server (`src/agy_gemini/mcp/server.py`) project-agnostic—do not add AGY-Gemini-only dev hooks to general MCP tool schemas.
