# Contributing to AGY-Gemini

Thank you for your interest in contributing to AGY-Gemini!

## Local Development Setup

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

## Running Tests & Linting

```powershell
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v
.\.venv\Scripts\ruff.exe check src tests
```

## Guidelines

- Keep `src/agy_gemini/` organized across its 6 subpackages (`core/`, `browser/`, `mcp/`, `runtime/`, `cli/`, `clients/`) and project-agnostic — no personal paths, hostnames, emails, or credentials in code or tests.
- Keep the MCP tool surface lean and well-documented.
- Add or update unit tests in `tests/` for any bug fix or behavioral change.
- Ensure all unit tests pass on Windows before opening a pull request.
