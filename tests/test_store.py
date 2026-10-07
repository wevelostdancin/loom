"""Tests for the durable sqlite SessionStore (T0.11, tech-spec §11)."""

from __future__ import annotations

import sqlite3
from collections.abc import Generator

import pytest

from loom.server.store import SESSION_STATUSES, SessionStore


@pytest.fixture()
def store(tmp_path) -> Generator[SessionStore, None, None]:
    """File-backed store (WAL applies); closed automatically."""
    s = SessionStore(str(tmp_path / "loom.db"))
    yield s
    s.close()


def test_create_and_get_session(store: SessionStore) -> None:
    store.create_session("s1", source="interactive", task_text="DE analysis")
    session = store.get_session("s1")
    assert session is not None
    assert session["session_id"] == "s1"
    assert session["source"] == "interactive"
    assert session["task_text"] == "DE analysis"
    assert session["analysis_yaml"] is None
    assert session["batch_id"] is None
    assert session["status"] == "pending"
    # ISO UTC timestamps
    assert session["created_at"].endswith("+00:00")
    assert session["updated_at"].endswith("+00:00")


def test_get_unknown_session_returns_none(store: SessionStore) -> None:
    assert store.get_session("nope") is None


def test_update_status_and_list_filter(store: SessionStore) -> None:
    store.create_session("s1", source="interactive")
    store.create_session("s2", source="batch", batch_id="b1")
    store.update_status("s1", "running")
    store.update_status("s2", "done")

    assert store.get_session("s1")["status"] == "running"
    assert [s["session_id"] for s in store.list_sessions(status="done")] == ["s2"]
    assert {s["session_id"] for s in store.list_sessions()} == {"s1", "s2"}
    assert store.list_sessions(status="failed") == []


def test_update_status_rejects_invalid(store: SessionStore) -> None:
    store.create_session("s1", source="interactive")
    with pytest.raises(ValueError, match="invalid status"):
        store.update_status("s1", "bogus")
    with pytest.raises(ValueError, match="unknown session"):
        store.update_status("nope", "running")
    assert SESSION_STATUSES == frozenset(
        {"pending", "running", "waiting_hitl", "done", "failed", "cancelled"}
    )


def test_queue_fifo_with_priority(store: SessionStore) -> None:
    # Batch enqueued first, interactive later — interactive (priority 0) wins.
    store.create_session("batch1", source="batch", batch_id="b1")
    store.create_session("inter1", source="interactive")
    store.enqueue("batch1", priority=10)
    store.enqueue("inter1", priority=0)

    assert store.dequeue() == "inter1"
    assert store.dequeue() == "batch1"
    assert store.dequeue() is None


def test_queue_fifo_within_same_priority(store: SessionStore) -> None:
    store.create_session("a", source="batch", batch_id="b1")
    store.create_session("b", source="batch", batch_id="b1")
    store.enqueue("a", priority=10)
    store.enqueue("b", priority=10)
    assert store.dequeue() == "a"
    assert store.dequeue() == "b"


def test_queue_remove(store: SessionStore) -> None:
    store.create_session("s1", source="interactive")
    store.enqueue("s1", priority=0)
    store.remove("s1")
    assert store.dequeue() is None
    store.remove("s1")  # no-op when not queued


def test_hitl_pending_set_get_clear(store: SessionStore) -> None:
    assert store.get_pending("s1") is None
    store.set_pending("s1", "plan", '{"steps": [1, 2]}')
    pending = store.get_pending("s1")
    assert pending is not None
    assert pending["session_id"] == "s1"
    assert pending["type"] == "plan"
    assert pending["content"] == '{"steps": [1, 2]}'
    # set_pending replaces the previous point (single row per session)
    store.set_pending("s1", "params", '{"n": 1}')
    assert store.get_pending("s1")["type"] == "params"
    store.clear_pending("s1")
    assert store.get_pending("s1") is None
    store.clear_pending("s1")  # no-op


def test_save_verdict(tmp_path) -> None:
    db = str(tmp_path / "loom.db")
    store = SessionStore(db)
    store.save_verdict("s1", "pass", '{"fdr": 0.05}', interventions_count=2)
    store.close()

    store2 = SessionStore(db)
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM verdicts WHERE session_id = ?", ("s1",)).fetchall()
    assert len(rows) == 1
    assert rows[0]["verdict"] == "pass"
    assert rows[0]["thresholds"] == '{"fdr": 0.05}'
    assert rows[0]["interventions_count"] == 2
    store2.close()


def test_artifacts(store: SessionStore) -> None:
    assert store.get_artifacts("s1") == []
    store.add_artifact("s1", "report", "sessions/s1/report.md")
    store.add_artifact("s1", "ro_crate", "sessions/s1/ro-crate/")
    artifacts = store.get_artifacts("s1")
    assert [a["kind"] for a in artifacts] == ["report", "ro_crate"]
    assert artifacts[0]["minio_key"] == "sessions/s1/report.md"


def test_costs(store: SessionStore) -> None:
    assert store.get_costs("s1") == []
    store.add_cost("s1", "Anthropic", 1000, 500, cost_usd=0.012, compute_seconds=3.5)
    store.add_cost("s1", "Anthropic", 800, 200, cost_usd=0.008, compute_seconds=2.0)
    costs = store.get_costs("s1")
    assert len(costs) == 2
    assert costs[0]["llm_provider"] == "Anthropic"
    assert costs[0]["input_tokens"] == 1000
    assert costs[0]["output_tokens"] == 500
    assert costs[0]["cost_usd"] == pytest.approx(0.012)
    assert costs[1]["compute_seconds"] == pytest.approx(2.0)


def test_wal_mode_enabled(tmp_path) -> None:
    db = str(tmp_path / "wal.db")
    store = SessionStore(db)
    try:
        # WAL is persistent per database file — visible from a fresh connection.
        with sqlite3.connect(db) as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode == "wal"
    finally:
        store.close()


def test_memory_store_works() -> None:
    store = SessionStore(":memory:")
    try:
        store.create_session("s1", source="cli", task_text="t")
        store.enqueue("s1", priority=0)
        assert store.get_session("s1")["status"] == "pending"
        assert store.dequeue() == "s1"
        store.set_pending("s1", "conclusion", "{}")
        assert store.get_pending("s1")["type"] == "conclusion"
    finally:
        store.close()
