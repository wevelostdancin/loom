"""Graph model for the Studio view (WP8: static topology + live status, §4).

Pure: turns ``stage``/``agent_step`` events into a :class:`GraphModel` that
[web/graph_view.py](graph_view.py) renders with plotly.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NewType

from web.ui.sse import SseEvent

# ---------------------------------------------------------------------------
# Graph model (WP8 Studio: static topology + live status, tech-spec §4)
# ---------------------------------------------------------------------------

#: Domain primitive: a graph node identifier (also the SSE ``node`` value).
NodeId = NewType("NodeId", str)

#: Node has not been reached yet.
NODE_IDLE = "idle"
#: Node is the current (last-seen) stage while the run is live.
NODE_RUNNING = "running"
#: Node finished successfully.
NODE_DONE = "done"
#: Node is a HITL gate awaiting human approval.
NODE_WAITING_HITL = "waiting_hitl"
#: Node failed (``error`` event on the current node).
NODE_ERROR = "error"
#: Node was intentionally skipped.
NODE_SKIPPED = "skipped"

#: Node status → Russian human label.
_NODE_STATUS_LABELS: dict[str, str] = {
    NODE_IDLE: "ожидание",
    NODE_RUNNING: "выполняется",
    NODE_DONE: "готово",
    NODE_WAITING_HITL: "ожидает подтверждения",
    NODE_ERROR: "ошибка",
    NODE_SKIPPED: "пропущено",
}

#: HITL ``type``/``gate`` value → gate node id (tech-spec §4).
_GATE_NODES: dict[str, str] = {
    "pipeline_choice": "approve_pipeline_choice",
    "plan": "approve_plan",
    "params": "approve_params",
    "conclusion": "approve_conclusion",
    "manual_review": "manual_review",
}

#: Nextflow process status → node status (running/completed/failed core).
_PROCESS_STATUSES: dict[str, str] = {
    "running": NODE_RUNNING,
    "submitted": NODE_RUNNING,
    "completed": NODE_DONE,
    "done": NODE_DONE,
    "failed": NODE_ERROR,
    "error": NODE_ERROR,
    "aborted": NODE_ERROR,
}

#: Static topology ``(node_id, label, kind, layer)`` in execution order (§4).
_TOPOLOGY: tuple[tuple[str, str, str, int], ...] = (
    ("select_pipeline", "Выбор пайплайна", "stage", 0),
    ("approve_pipeline_choice", "Утверждение выбора", "gate", 1),
    ("plan", "План", "stage", 2),
    ("approve_plan", "Утверждение плана", "gate", 3),
    ("prepare_params", "Параметры", "stage", 4),
    ("approve_params", "Утверждение параметров", "gate", 5),
    ("run_pipeline", "Запуск пайплайна", "stage", 6),
    ("manual_review", "Ручная проверка", "gate", 7),
    ("generate", "Генерация", "stage", 8),
    ("execute", "Выполнение кода", "stage", 9),
    ("interpret", "Интерпретация", "stage", 10),
    ("approve_conclusion", "Утверждение вывода", "gate", 11),
)

#: Layer assigned to dynamically discovered Nextflow sub-process nodes.
_SUBPROCESS_LAYER = 7

#: Static edges ``(source, target, kind)``; ``reject`` covers reject/back edges.
_STATIC_EDGES: tuple[tuple[str, str, str], ...] = (
    ("select_pipeline", "approve_pipeline_choice", "forward"),
    ("approve_pipeline_choice", "plan", "forward"),
    ("approve_pipeline_choice", "select_pipeline", "reject"),
    ("plan", "approve_plan", "forward"),
    ("approve_plan", "prepare_params", "forward"),
    ("approve_plan", "plan", "reject"),
    ("prepare_params", "approve_params", "forward"),
    ("approve_params", "run_pipeline", "forward"),
    ("approve_params", "prepare_params", "reject"),
    ("run_pipeline", "generate", "forward"),
    ("run_pipeline", "manual_review", "forward"),
    ("manual_review", "generate", "forward"),
    ("generate", "execute", "forward"),
    ("generate", "interpret", "forward"),
    ("execute", "generate", "reject"),
    ("interpret", "approve_conclusion", "forward"),
    ("approve_conclusion", "interpret", "reject"),
)


@dataclass(frozen=True)
class GraphNode:
    """One node of the Loom agent graph (§4).

    Attributes:
        id: Stable node identifier (also the SSE ``node`` value).
        label: Human label shown on the graph.
        status: One of the :data:`NODE_*` status constants.
        kind: ``"stage"``, ``"gate"`` or ``"subprocess"``.
        layer: Horizontal layer in the layered layout (0 = leftmost).
        detail: Optional extra text (e.g. a Nextflow ``tag``).

    Examples:
        >>> GraphNode("plan", "План", NODE_IDLE, "stage", 2)
        GraphNode(id='plan', label='План', status='idle', kind='stage', layer=2, detail=None)

    """

    id: NodeId
    label: str
    status: str
    kind: str
    layer: int
    detail: str | None = None


@dataclass(frozen=True)
class GraphEdge:
    """One directed edge of the Loom agent graph (§4).

    Attributes:
        source: Source node id.
        target: Target node id.
        kind: ``"forward"`` for normal flow, ``"reject"`` for reject/back edges.

    Examples:
        >>> GraphEdge("plan", "approve_plan", "forward")
        GraphEdge(source='plan', target='approve_plan', kind='forward')

    """

    source: NodeId
    target: NodeId
    kind: str


@dataclass(frozen=True)
class GraphModel:
    """Immutable graph snapshot: nodes + edges (§4).

    Attributes:
        nodes: All nodes (static topology plus Nextflow sub-processes).
        edges: All directed edges.

    Examples:
        >>> GraphModel(nodes=(), edges=()).nodes
        ()

    """

    nodes: tuple[GraphNode, ...]
    edges: tuple[GraphEdge, ...]


def node_status_label(status: str) -> str:
    """Map a node status to its Russian human label.

    Args:
        status: One of the :data:`NODE_*` status constants (or an unknown
            value).

    Returns:
        Russian label; unknown statuses are returned unchanged.

    Examples:
        >>> node_status_label(NODE_WAITING_HITL)
        'ожидает подтверждения'
        >>> node_status_label("unknown")
        'unknown'

    """
    return _NODE_STATUS_LABELS.get(status, status)


def is_terminal_status(status: str) -> bool:
    """Whether a node status is terminal (no further progress expected).

    Args:
        status: A node status value.

    Returns:
        ``True`` for :data:`NODE_DONE`, :data:`NODE_ERROR`,
        :data:`NODE_SKIPPED`.

    Examples:
        >>> is_terminal_status(NODE_DONE)
        True
        >>> is_terminal_status(NODE_RUNNING)
        False

    """
    return status in {NODE_DONE, NODE_ERROR, NODE_SKIPPED}


def _gate_node_id(payload: Mapping[str, Any]) -> str | None:
    """Map a HITL ``type``/``gate`` value to its gate node id (§4)."""
    value = payload.get("type") or payload.get("gate")
    if not value:
        return None
    return _GATE_NODES.get(str(value))


def _process_status(status: str) -> str:
    """Map a Nextflow process status to a node status (unknown → idle)."""
    return _PROCESS_STATUSES.get(status, NODE_IDLE)


def graph_model(
    events: Sequence[SseEvent],
    pending: Mapping[str, Any] | None = None,
) -> GraphModel:
    """Build the full node/edge model and derive live statuses (§4).

    The static topology (stages, gates, reject/back edges) is returned in
    full; statuses are then derived from ``events``:

    - every node starts :data:`NODE_IDLE`;
    - a node seen in a ``stage``/``agent_step`` event becomes
      :data:`NODE_DONE` and the last-seen node becomes :data:`NODE_RUNNING`
      (unless a terminal event arrived);
    - ``hitl_pending`` (and ``pending``) mark the matching gate
      :data:`NODE_WAITING_HITL`;
    - ``error`` marks the current node :data:`NODE_ERROR`;
    - ``verdict``/``done`` mark every node :data:`NODE_DONE`;
    - each distinct ``pipeline_progress`` ``process`` becomes a
      ``"subprocess"`` node in the layer after ``run_pipeline``.

    Args:
        events: Decoded SSE events in stream order.
        pending: Current HITL pending payload (``{"type": ...}``) or ``None``.

    Returns:
        A :class:`GraphModel` with every static node plus one sub-process
        node per distinct Nextflow process seen in ``pipeline_progress``.

    Examples:
        >>> events = [
        ...     SseEvent(seq=1, kind="stage", data={"node": "select_pipeline"}),
        ...     SseEvent(seq=2, kind="stage", data={"node": "plan"}),
        ... ]
        >>> model = graph_model(events)
        >>> by_id = {node.id: node.status for node in model.nodes}
        >>> by_id["select_pipeline"], by_id["plan"]
        ('done', 'running')

    """
    statuses: dict[str, str] = {row[0]: NODE_IDLE for row in _TOPOLOGY}
    subprocess_detail: dict[str, str | None] = {}
    subprocess_status: dict[str, str] = {}
    last_seen: str | None = None
    is_terminal = False

    for event in events:
        kind = event.kind
        data = event.data
        if kind in {"stage", "agent_step"}:
            node_id = str(data.get("node") or "")
            if not node_id:
                continue
            if node_id in statuses:
                statuses[node_id] = NODE_DONE
            last_seen = node_id
        elif kind == "hitl_pending":
            gate_id = _gate_node_id(data)
            if gate_id is not None:
                statuses[gate_id] = NODE_WAITING_HITL
        elif kind == "pipeline_progress":
            process = str(data.get("process") or "")
            if not process:
                continue
            tag = data.get("tag")
            subprocess_detail[process] = str(tag) if tag else None
            subprocess_status[process] = _process_status(str(data.get("status") or ""))
        elif kind == "error":
            if last_seen is not None:
                statuses[last_seen] = NODE_ERROR
        elif kind in {"verdict", "done"}:
            is_terminal = True

    if pending:
        gate_id = _gate_node_id(pending)
        if gate_id is not None:
            statuses[gate_id] = NODE_WAITING_HITL

    if is_terminal:
        statuses = dict.fromkeys(statuses, NODE_DONE)
        subprocess_status = dict.fromkeys(subprocess_status, NODE_DONE)
    elif last_seen is not None and statuses.get(last_seen) not in {
        NODE_ERROR,
        NODE_WAITING_HITL,
    }:
        statuses[last_seen] = NODE_RUNNING

    nodes: list[GraphNode] = [
        GraphNode(
            id=NodeId(node_id),
            label=label,
            status=statuses[node_id],
            kind=node_kind,
            layer=layer,
        )
        for node_id, label, node_kind, layer in _TOPOLOGY
    ]
    edges: list[GraphEdge] = [
        GraphEdge(source=NodeId(source), target=NodeId(target), kind=edge_kind)
        for source, target, edge_kind in _STATIC_EDGES
    ]
    for process, process_status in subprocess_status.items():
        nodes.append(
            GraphNode(
                id=NodeId(process),
                label=process,
                status=process_status,
                kind="subprocess",
                layer=_SUBPROCESS_LAYER,
                detail=subprocess_detail.get(process),
            )
        )
        edges.append(
            GraphEdge(source=NodeId("run_pipeline"), target=NodeId(process), kind="forward")
        )

    return GraphModel(nodes=tuple(nodes), edges=tuple(edges))
