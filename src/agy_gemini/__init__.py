"""AGY-Gemini: run the Gemini web app as a coding agent on Windows."""

from __future__ import annotations


def _load_version() -> str:
    try:
        from agy_gemini._version import __version__ as ver

        if ver:
            return str(ver)
    except ImportError:
        pass
    try:
        from importlib.metadata import PackageNotFoundError, version

        return version("agy-gemini")
    except PackageNotFoundError:
        return "0.0.0+unknown"


__version__ = _load_version()
VERSION = __version__
