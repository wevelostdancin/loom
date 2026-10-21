"""Plotly rendering of the Loom agent graph (WP8 Studio redesign).

Turns a pure [GraphModel](web/ui_logic.py) into a ``plotly`` figure: a layered
left-to-right DAG whose nodes are coloured by status and whose forward edges
are solid while reject/back edges are dashed red. Plotly is imported only in
this module — [web/ui_logic.py](ui_logic.py) stays dependency-free.
"""

from __future__ import annotations

from collections.abc import Sequence

import plotly.graph_objects as go

from web.ui_logic import (
    NODE_DONE,
    NODE_ERROR,
    NODE_IDLE,
    NODE_RUNNING,
    NODE_SKIPPED,
    NODE_WAITING_HITL,
    GraphModel,
    GraphNode,
    node_status_label,
)

__all__ = ["STATUS_COLORS", "graph_figure"]

#: Node status → marker colour (idle grey, running blue, done green, waiting
#: amber, error red, skipped dim).
STATUS_COLORS: dict[str, str] = {
    NODE_IDLE: "#bdbdbd",
    NODE_RUNNING: "#1e88e5",
    NODE_DONE: "#43a047",
    NODE_WAITING_HITL: "#fb8c00",
    NODE_ERROR: "#e53935",
    NODE_SKIPPED: "#e0e0e0",
}

#: Marker colour for a status not present in :data:`STATUS_COLORS`.
_FALLBACK_COLOR = "#bdbdbd"

#: Fixed node marker size (px).
_NODE_SIZE = 42

#: Edge kind → line colour (reject/back edges are additionally dashed).
_EDGE_COLORS: dict[str, str] = {"forward": "#9e9e9e", "reject": "#e53935"}


def _node_positions(nodes: Sequence[GraphNode]) -> dict[str, tuple[float, float]]:
    """Assign ``(x, y)`` to every node: x by layer, y spread within the layer.

    Args:
        nodes: Nodes to place (order within a layer is preserved top-down).

    Returns:
        Mapping of node id → ``(x, y)`` figure coordinates.

    """
    layers: dict[int, list[str]] = {}
    for node in nodes:
        layers.setdefault(node.layer, []).append(node.id)
    positions: dict[str, tuple[float, float]] = {}
    for layer, node_ids in layers.items():
        count = len(node_ids)
        for index, node_id in enumerate(node_ids):
            positions[node_id] = (float(layer), (count - 1) / 2 - index)
    return positions


def _edge_segments(
    model: GraphModel,
    positions: dict[str, tuple[float, float]],
) -> dict[str, tuple[list[float | None], list[float | None]]]:
    """Split edges into ``{kind: (xs, ys)}`` polylines (``None`` breaks a line).

    Args:
        model: Graph snapshot.
        positions: Node id → ``(x, y)`` coordinates.

    Returns:
        Per-kind ``(xs, ys)`` coordinate lists ready for ``go.Scatter``.

    """
    segments: dict[str, tuple[list[float | None], list[float | None]]] = {}
    for edge in model.edges:
        source = positions.get(edge.source)
        target = positions.get(edge.target)
        if source is None or target is None:
            continue
        xs, ys = segments.setdefault(edge.kind, ([], []))
        xs += [source[0], target[0], None]
        ys += [source[1], target[1], None]
    return segments


def graph_figure(model: GraphModel) -> go.Figure:
    """Build the layered DAG figure for a graph snapshot.

    Args:
        model: Graph snapshot produced by
            [graph_model](web/ui_logic.py:graph_model).

    Returns:
        A :class:`plotly.graph_objects.Figure` with two edge traces (forward
        solid grey, reject/back dashed red) and one marker trace for the nodes
        (coloured by status, labelled, status included in the hover text).

    Examples:
        >>> import web.ui_logic as ui
        >>> figure = graph_figure(ui.graph_model([]))
        >>> isinstance(figure, go.Figure)
        True

    """
    positions = _node_positions(model.nodes)
    segments = _edge_segments(model, positions)

    figure = go.Figure()
    for kind, color in _EDGE_COLORS.items():
        xs, ys = segments.get(kind, ([], []))
        figure.add_trace(
            go.Scatter(
                x=xs,
                y=ys,
                mode="lines",
                line={
                    "color": color,
                    "width": 1.5,
                    "dash": "dash" if kind == "reject" else "solid",
                },
                hoverinfo="skip",
                showlegend=False,
            )
        )

    node_x = [positions[node.id][0] for node in model.nodes]
    node_y = [positions[node.id][1] for node in model.nodes]
    node_colors = [STATUS_COLORS.get(node.status, _FALLBACK_COLOR) for node in model.nodes]
    node_text = [node.label for node in model.nodes]
    node_hover = [
        f"{node.label}<br>id: {node.id}<br>статус: {node_status_label(node.status)}"
        for node in model.nodes
    ]
    figure.add_trace(
        go.Scatter(
            x=node_x,
            y=node_y,
            mode="markers+text",
            marker={
                "size": _NODE_SIZE,
                "color": node_colors,
                "line": {"color": "#424242", "width": 1},
            },
            text=node_text,
            textposition="top center",
            hovertext=node_hover,
            hoverinfo="text",
            showlegend=False,
        )
    )
    figure.update_layout(
        margin={"l": 20, "r": 20, "t": 30, "b": 20},
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        xaxis={"visible": False},
        yaxis={"visible": False},
    )
    return figure
