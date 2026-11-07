"""The runtime a new session is driven by (A4: one interactive runtime)."""

from __future__ import annotations

from loom.core.config import LoomConfig
from loom.server.runner_service import session_runtime


def _config(**overrides) -> LoomConfig:
    return LoomConfig(db_path=":memory:", **overrides)


def test_an_interactive_session_runs_on_the_agent() -> None:
    assert session_runtime(_config(), agent_mode="auto", chain=None) == "agent"


def test_an_explicit_manifest_stays_on_the_deterministic_graph() -> None:
    assert session_runtime(_config(), agent_mode="auto", chain=None, explicit=True) == "graph"


def test_a_chain_stays_on_the_graph() -> None:
    assert session_runtime(_config(), agent_mode="auto", chain="rna-qc") == "graph"


def test_the_legacy_switch_still_selects_the_graph() -> None:
    assert session_runtime(_config(agent_loop=False), agent_mode="auto", chain=None) == "graph"
