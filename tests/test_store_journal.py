"""Append-only decision journal (docs/agent-auto.md §8)."""

from __future__ import annotations

from collections.abc import Generator

import pytest

from loom.server.store import SessionStore


@pytest.fixture()
def store(tmp_path) -> Generator[SessionStore, None, None]:
    s = SessionStore(str(tmp_path / "loom.db"))
    yield s
    s.close()


def test_record_decision_is_append_only_and_ordered(store: SessionStore) -> None:
    first = store.record_decision("s1", kind="step", action="profile", rationale="start of the run")
    second = store.record_decision("s1", kind="tool_call", tool="measure_reads", action="read S1")

    assert second > first
    rows = store.decisions("s1")
    assert [row["action"] for row in rows] == ["profile", "read S1"]
    assert rows[0]["rationale"] == "start of the run"
    assert [row["seq"] for row in rows] == [first, second]


def test_decisions_carry_structured_fields(store: SessionStore) -> None:
    store.record_decision(
        "s1",
        kind="tool_call",
        tool="run_pipeline",
        action="bacass",
        inputs_hash="abc123",
        cost_usd=0.42,
        outcome="ok",
        artifacts=["assembly.fasta"],
        skill="bacass-assembly",
    )

    row = store.decisions("s1")[0]

    assert row["tool"] == "run_pipeline"
    assert row["inputs_hash"] == "abc123"
    assert row["cost_usd"] == 0.42
    assert row["artifacts"] == ["assembly.fasta"]
    assert row["skill"] == "bacass-assembly"
    assert row["created_at"]


def test_unknown_session_has_no_decisions(store: SessionStore) -> None:
    assert store.decisions("missing") == []


def test_aggregates_count_steps_errors_and_cost(store: SessionStore) -> None:
    store.record_decision("s1", kind="step", action="profile")
    store.record_decision("s1", kind="step", action="qc", cost_usd=0.1)
    store.record_decision("s1", kind="step", action="assemble", cost_usd=0.2)
    store.record_decision(
        "s1", kind="tool_call", tool="run_pipeline", action="bacass", outcome="cache_hit"
    )
    store.record_decision(
        "s1", kind="tool_call", tool="run_pipeline", action="mlst", outcome="cache_hit"
    )
    store.record_decision("s1", kind="tool_call", tool="bash", action="bad", outcome="error")

    aggregates = store.decision_aggregates("s1")

    assert aggregates["steps"] == 3
    assert aggregates["tool_calls"] == 3
    assert aggregates["cache_hits"] == 2
    assert aggregates["errors"] == 1
    assert aggregates["cost_usd"] == 0.3


def test_aggregates_group_by_tool_and_skill(store: SessionStore) -> None:
    store.record_decision(
        "s1", kind="tool_call", tool="run_pipeline", action="a", skill="bacass-assembly"
    )
    store.record_decision(
        "s1", kind="tool_call", tool="run_pipeline", action="b", skill="bacass-assembly"
    )
    store.record_decision("s1", kind="tool_call", tool="bash", action="c")

    aggregates = store.decision_aggregates("s1")

    assert aggregates["by_tool"] == {"run_pipeline": 2, "bash": 1}
    assert aggregates["by_skill"] == {"bacass-assembly": 2}


def test_aggregates_of_unknown_session_are_zero(store: SessionStore) -> None:
    aggregates = store.decision_aggregates("missing")

    assert aggregates["steps"] == 0
    assert aggregates["cost_usd"] == 0.0
    assert aggregates["by_tool"] == {}
    assert aggregates["by_skill"] == {}
