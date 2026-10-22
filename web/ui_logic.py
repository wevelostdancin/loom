"""Back-compat facade for the UI-logic package (P2-9).

The implementation moved to the [web/ui/](ui/__init__.py) package —
``web.ui.sse``, ``web.ui.render`` and ``web.ui.graph_model``. This module
re-exports every public name explicitly, so existing imports
(``from web.ui_logic import ...``) keep working; new code should import
from the ``web.ui`` submodules directly.
"""

from __future__ import annotations

from web.ui.graph_model import (
    NODE_DONE,
    NODE_ERROR,
    NODE_IDLE,
    NODE_RUNNING,
    NODE_SKIPPED,
    NODE_WAITING_HITL,
    GraphEdge,
    GraphModel,
    GraphNode,
    NodeId,
    graph_model,
    is_terminal_status,
    node_status_label,
)
from web.ui.render import (
    HitlCard,
    approve_payload,
    batch_dashboard,
    batch_items_rows,
    cost_markdown,
    event_to_chat_line,
    extract_artifact_key,
    history_markdown,
    pending_to_card,
    reject_payload,
    stage_panel,
    status_emoji,
    verdict_card,
    verdict_from_report,
)
from web.ui.sse import (
    SseEvent,
    SseParser,
    parse_sse_text,
)

__all__ = [
    "NODE_DONE",
    "NODE_ERROR",
    "NODE_IDLE",
    "NODE_RUNNING",
    "NODE_SKIPPED",
    "NODE_WAITING_HITL",
    "GraphEdge",
    "GraphModel",
    "GraphNode",
    "HitlCard",
    "NodeId",
    "SseEvent",
    "SseParser",
    "approve_payload",
    "batch_dashboard",
    "batch_items_rows",
    "cost_markdown",
    "event_to_chat_line",
    "extract_artifact_key",
    "graph_model",
    "history_markdown",
    "is_terminal_status",
    "node_status_label",
    "parse_sse_text",
    "pending_to_card",
    "reject_payload",
    "stage_panel",
    "status_emoji",
    "verdict_card",
    "verdict_from_report",
]
