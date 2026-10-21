"""Back-compat shim: the session graph now lives in [loom/app/session_graph.py](session_graph.py).

Renamed in P2-10 — ``loom/core/graph.py`` and ``loom/app/graph.py`` had the
same module name. This module re-exports the old path for existing imports.
"""

from __future__ import annotations

from loom.app.session_graph import *
from loom.app.session_graph import __all__
