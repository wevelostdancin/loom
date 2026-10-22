"""Guards for the P2-10 graph shims and the P2-9 UI facade (back-compat).

The renames moved implementations to ``loom.core.agent_graph``,
``loom.app.session_graph`` and the ``web.ui`` package while the old import
paths stay supported. These tests pin that promise: public *and* private names
must resolve through the shims/facade, and ``__all__`` must mirror the
implementation so the compatibility surface cannot drift silently.
"""

from __future__ import annotations

import pytest

import loom.app.graph as app_graph
import loom.app.session_graph as session_graph
import loom.core.agent_graph as agent_graph
import loom.core.graph as core_graph
import web.ui as ui
import web.ui_logic as ui_logic
from web.ui.render import VERDICT_LABELS as RENDER_VERDICT_LABELS

SHIMS = [(core_graph, agent_graph), (app_graph, session_graph)]
SHIM_IDS = ["core", "app"]


def _expected_all(implementation) -> list[str]:
    """The implementation's declared ``__all__``, or its public names if none."""
    declared = getattr(implementation, "__all__", None)
    if declared is not None:
        return list(declared)
    return [name for name in dir(implementation) if not name.startswith("_")]


@pytest.mark.parametrize(("shim", "implementation"), SHIMS, ids=SHIM_IDS)
def test_shim_all_matches_implementation(shim, implementation) -> None:
    assert shim.__all__ == _expected_all(implementation)


@pytest.mark.parametrize(("shim", "implementation"), SHIMS, ids=SHIM_IDS)
def test_shim_public_names_are_identical(shim, implementation) -> None:
    for name in shim.__all__:
        assert getattr(shim, name) is getattr(implementation, name), name


@pytest.mark.parametrize(("shim", "implementation"), SHIMS, ids=SHIM_IDS)
def test_shim_dir_includes_implementation_names(shim, implementation) -> None:
    assert set(dir(implementation)) <= set(dir(shim))


@pytest.mark.parametrize(("shim", "implementation"), SHIMS, ids=SHIM_IDS)
def test_shim_unknown_name_raises_attribute_error(shim, implementation) -> None:
    with pytest.raises(AttributeError, match=shim.__name__):
        _ = shim.not_a_real_name


def test_shim_identity_for_public_entry_points() -> None:
    assert core_graph.build_graph is agent_graph.build_graph
    assert app_graph.build_session_graph is session_graph.build_session_graph


def test_core_shim_reaches_private_names() -> None:
    from loom.core.graph import _AgentStateCore, _config, _make_stage_node

    assert _make_stage_node is agent_graph._make_stage_node
    assert _AgentStateCore is agent_graph._AgentStateCore
    assert _config is agent_graph._config


def test_app_shim_reaches_private_names() -> None:
    from loom.app.graph import _valid_plan

    assert _valid_plan is session_graph._valid_plan


def test_verdict_labels_importable_from_both_web_paths() -> None:
    from web.ui import VERDICT_LABELS as package_labels
    from web.ui_logic import VERDICT_LABELS as facade_labels

    assert facade_labels is package_labels is RENDER_VERDICT_LABELS
    assert {"reproduced", "not_reproduced_unexplained"} <= set(package_labels)


def test_facade_all_matches_ui_package() -> None:
    assert ui_logic.__all__ == list(ui.__all__)


@pytest.mark.parametrize("name", list(ui.__all__))
def test_facade_exposes_every_ui_export(name: str) -> None:
    assert hasattr(ui_logic, name)
    assert getattr(ui_logic, name) is getattr(ui, name)


def test_facade_stage_panel_identity() -> None:
    assert ui_logic.stage_panel is ui.stage_panel
