"""Back-compat facade for the UI-logic package (P2-9).

The implementation moved to the [web/ui/](ui/__init__.py) package —
``web.ui.sse``, ``web.ui.render`` and ``web.ui.graph_model``. This module
re-exports the package, so existing imports (``from web.ui_logic import ...``)
keep working; new code should import from the ``web.ui`` submodules directly.

The surface is derived from ``web.ui.__all__`` and lookups are delegated to
the package, so the facade cannot drift from the package and the objects it
hands out are identical to the ones in ``web.ui``.
"""

from __future__ import annotations

from typing import Any

from web import ui as _ui

#: Mirrors :data:`web.ui.__all__` — the single source of truth for the surface.
__all__ = list(_ui.__all__)


def __getattr__(name: str) -> Any:
    """Delegate attribute lookup to :mod:`web.ui` (same objects, no copies)."""
    try:
        return getattr(_ui, name)
    except AttributeError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None


def __dir__() -> list[str]:
    """Expose the package's names in ``dir()``/IDE completion."""
    return sorted(set(globals()) | set(dir(_ui)))
