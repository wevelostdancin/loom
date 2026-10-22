"""Pure UI logic for the Gradio demo (WP8, plan §2 WP8), as a package.

Everything here is a pure function over plain dicts/strings — no gradio, no
I/O, no ``loom.*`` imports — so it is unit-testable without the ``web`` extra
installed. The Gradio shell ([web/gradio_demo.py](../gradio_demo.py)) stays
thin: it fetches data through [web/api_client.py](../api_client.py) and
delegates all mapping/formatting to this package.

Layout (P2-9: the former single 868-line ``web/ui_logic.py`` was split):

- [web/ui/sse.py](sse.py) — SSE wire format: :class:`SseEvent`, ``SseParser``.
- [web/ui/render.py](render.py) — stage panel, HITL cards, verdict/cost
  cards, batch dashboard, session history, chat lines.
- [web/ui/graph_model.py](graph_model.py) — static topology + live status for
  the Studio graph view.

``web/ui_logic.py`` remains as a back-compat facade re-exporting this package.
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
    VERDICT_LABELS,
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
    "VERDICT_LABELS",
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
