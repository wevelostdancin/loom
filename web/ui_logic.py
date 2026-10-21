"""Back-compat facade for the UI-logic package (P2-9).

The implementation moved to [web/ui/](ui/__init__.py) — ``web.ui.sse``,
``web.ui.render`` and ``web.ui.graph_model``. This module re-exports every
public name so existing imports (``from web.ui_logic import ...``) keep
working; new code should import from :mod:`web` ``.ui`` submodules directly.
"""

from __future__ import annotations

from web.ui import *  # noqa: F403
from web.ui import __all__  # noqa: F401
