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
