"""Back-compat shim: the agent graph now lives in [loom/core/agent_graph.py](agent_graph.py).

Renamed in P2-10 — ``loom/core/graph.py`` and ``loom/app/graph.py`` had the
same module name, which made imports and tracebacks ambiguous. This module
re-exports the old path so existing third-party imports keep working.
"""

from __future__ import annotations

from loom.core.agent_graph import *
