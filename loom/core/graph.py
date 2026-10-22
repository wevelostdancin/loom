"""Back-compat shim: the agent graph now lives in [loom/core/agent_graph.py](agent_graph.py).

Renamed in P2-10 — ``loom/core/graph.py`` and ``loom/app/graph.py`` had the
same module name, which made imports and tracebacks ambiguous. This module
re-exports the old path so existing third-party imports keep working.

Names are resolved by delegation rather than a star import: public *and*
private (``_make_stage_node``) names keep resolving, and ``__all__`` mirrors
the implementation module.
"""

from __future__ import annotations

from typing import Any

from loom.core import agent_graph as _impl

#: Mirrors the implementation's ``__all__``; computed from its module namespace
#: when the implementation does not declare one.
__all__ = list(getattr(_impl, "__all__", [name for name in dir(_impl) if not name.startswith("_")]))


def __getattr__(name: str) -> Any:
    """Delegate attribute lookup to the implementation module."""
    try:
        return getattr(_impl, name)
    except AttributeError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None


def __dir__() -> list[str]:
    """Expose the implementation's names in ``dir()``/IDE completion."""
    return sorted(set(globals()) | set(dir(_impl)))
