"""Backwards-compatible re-export facade for ``agy-gemini`` CLI commands."""

from __future__ import annotations

import sys
import types
from typing import Any

from agy_gemini.cli import (
    browser_cmd,
    chats_cmd,
    info_cmd,
    server_cmd,
    settings_cmd,
    tunnel,
)
from agy_gemini.mcp import lifecycle

_SUBMODULES: tuple[types.ModuleType, ...] = (
    browser_cmd,
    chats_cmd,
    info_cmd,
    server_cmd,
    settings_cmd,
    tunnel,
    lifecycle,
)

# Map every non-dunder, non-ModuleType symbol back to the submodule(s) that bind it so
# ``mock.patch.object(commands, ...)`` propagates cleanly to every owning submodule.
_SYMBOL_OWNERS: dict[str, list[types.ModuleType]] = {}
for _mod in _SUBMODULES:
    for _name, _val in vars(_mod).items():
        if _name.startswith("__") or isinstance(_val, types.ModuleType):
            continue
        _SYMBOL_OWNERS.setdefault(_name, []).append(_mod)
        globals().setdefault(_name, _val)

__all__ = sorted(name for name in _SYMBOL_OWNERS if not name.startswith("_"))


class _CommandsFacade(types.ModuleType):
    """Module subclass that propagates attribute writes/deletes to owning submodules."""

    def __getattr__(self, name: str) -> Any:
        for mod in _SUBMODULES:
            if name in vars(mod):
                val = getattr(mod, name)
                if not isinstance(val, types.ModuleType):
                    return val
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        for mod in _SYMBOL_OWNERS.get(name, ()):
            setattr(mod, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        for mod in _SYMBOL_OWNERS.get(name, ()):
            if hasattr(mod, name):
                delattr(mod, name)


sys.modules[__name__].__class__ = _CommandsFacade
