"""Tests for the durable sqlite SessionStore (T0.11, tech-spec §11)."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Generator

import pytest

from loom.store import SESSION_STATUSES, SessionStore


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
    assert (
        frozenset(
            {
                "pending",
                "running",
                "waiting_hitl",
                # Operator pause (spec §1.2): stopped at a step boundary.
                "paused",
                "done",
                "failed",
                "cancelled",
                "refused",
            }
        )
        == SESSION_STATUSES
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


def test_dequeue_claims_session_atomically(store: SessionStore) -> None:
    """New contract: one transaction removes the row AND flips status → running."""
    store.create_session("s1", source="interactive", analysis_yaml="pipeline: x")
    store.enqueue("s1", priority=0)

    assert store.dequeue() == "s1"

    assert store.list_queue() == []
    assert store.get_session("s1")["status"] == "running"


def test_dequeue_drops_queue_row_of_missing_session(store: SessionStore) -> None:
    """A queue row without a session row is still removed (caller drops it)."""
    store.enqueue("ghost", priority=0)

    assert store.dequeue() == "ghost"
    assert store.list_queue() == []
    assert store.get_session("ghost") is None


def test_dequeue_rolls_back_when_update_raises(store: SessionStore, monkeypatch) -> None:
    """A failed claim rolls back the queue DELETE and re-raises (NIT 6).

    Without rollback the half-open transaction would stay on the process-wide
    connection and the next unrelated ``commit()`` would ride on it.
    """
    store.create_session("s1", source="interactive", analysis_yaml="pipeline: x")
    store.enqueue("s1", priority=0)
    real_conn = store._conn

    class _FailingConn:
        """Proxy whose ``UPDATE sessions`` raises, recording rollbacks."""

        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn
            self.rollbacks = 0

        def __getattr__(self, name: str):
            return getattr(self._conn, name)

        def execute(self, sql: str, *params):
            if sql.lstrip().upper().startswith("UPDATE SESSIONS"):
                raise sqlite3.OperationalError("database is locked")
            return self._conn.execute(sql, *params)

        def rollback(self) -> None:
            self.rollbacks += 1
            self._conn.rollback()

    failing = _FailingConn(real_conn)
    monkeypatch.setattr(store, "_conn", failing)

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        store.dequeue()

    assert failing.rollbacks == 1
    # The DELETE was rolled back: the entry is still queued and still pending.
    monkeypatch.setattr(store, "_conn", real_conn)
    assert [row["session_id"] for row in store.list_queue()] == ["s1"]
    assert store.get_session("s1")["status"] == "pending"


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
    store.add_cost("s1", "Anthropic", 1000, 500, compute_seconds=3.5)
    store.add_cost("s1", "Anthropic", 800, 200, compute_seconds=2.0)
    costs = store.get_costs("s1")
    assert len(costs) == 2
    assert costs[0]["llm_provider"] == "Anthropic"
    assert costs[0]["input_tokens"] == 1000
    assert costs[0]["output_tokens"] == 500
    assert "cost_usd" not in costs[0]
    assert costs[1]["compute_seconds"] == pytest.approx(2.0)


def test_add_cost_clamps_negative_usage(store: SessionStore) -> None:
    """Negative usage reported by a provider must not poison token accounting."""
    store.add_cost("s1", "openai", -100, -50, compute_seconds=-2.5)
    cost = store.get_costs("s1")[0]
    assert cost["input_tokens"] == 0
    assert cost["output_tokens"] == 0
    assert cost["compute_seconds"] == 0.0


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


def test_wal_mode_uses_normal_synchronous(tmp_path) -> None:
    """One fsync per commit is too much: WAL runs with synchronous=NORMAL.

    The pragma is per connection, so it is read from the writer connection; the
    journal mode is persistent and read from a fresh connection.
    """
    db = str(tmp_path / "sync.db")
    store = SessionStore(db)
    try:
        assert store._conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        with sqlite3.connect(db) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        store.close()


def test_memory_store_accepts_the_synchronous_pragma() -> None:
    """An in-memory store has no WAL, so the pragma must not raise on open."""
    store = SessionStore(":memory:")
    try:
        assert store._conn.execute("PRAGMA synchronous").fetchone()[0] in {0, 1, 2}
    finally:
        store.close()


def test_memory_store_works() -> None:
    store = SessionStore(":memory:")
    try:
        store.create_session("s1", source="cli", task_text="t")
        store.enqueue("s1", priority=0)
        assert store.get_session("s1")["status"] == "pending"
        assert store.dequeue() == "s1"
        # dequeue is an atomic claim: the status flips in the same transaction.
        assert store.get_session("s1")["status"] == "running"
        store.set_pending("s1", "conclusion", "{}")
        assert store.get_pending("s1")["type"] == "conclusion"
    finally:
        store.close()


class TestClaimTaskAndEnqueue:
    """P2-11: status check + enqueue must be one atomic store operation."""

    def test_pending_session_is_claimed_and_queued(self, tmp_path) -> None:
        store = SessionStore(str(tmp_path / "s.db"))
        store.create_session("s1", source="interactive", task_text="do it")

        assert store.claim_task_and_enqueue("s1", task_text="do it", priority=0) is True

        queued = [row["session_id"] for row in store.list_queue()]
        assert queued == ["s1"]

    def test_resubmit_of_pending_queued_session_is_accepted(self, tmp_path) -> None:
        """New contract: pending+queued is a legitimate corrected re-submit."""
        store = SessionStore(str(tmp_path / "s.db"))
        store.create_session("s1", source="interactive", analysis_yaml="pipeline: first")
        assert (
            store.claim_task_and_enqueue("s1", analysis_yaml="pipeline: first", priority=0) is True
        )

        assert (
            store.claim_task_and_enqueue("s1", analysis_yaml="pipeline: corrected", priority=0)
            is True
        )

        session = store.get_session("s1")
        assert session is not None
        assert session["status"] == "pending"
        assert session["analysis_yaml"] == "pipeline: corrected"
        # Idempotent enqueue: still exactly one queue row for the session.
        assert [row["session_id"] for row in store.list_queue()] == ["s1"]

    def test_claim_after_dequeue_is_refused(self, tmp_path) -> None:
        """The dequeue window is closed: a claimed session is no longer pending."""
        store = SessionStore(str(tmp_path / "s.db"))
        store.create_session("s1", source="interactive", analysis_yaml="pipeline: first")
        assert (
            store.claim_task_and_enqueue("s1", analysis_yaml="pipeline: first", priority=0) is True
        )

        assert store.dequeue() == "s1"

        assert (
            store.claim_task_and_enqueue("s1", analysis_yaml="pipeline: late", priority=0) is False
        )
        session = store.get_session("s1")
        assert session is not None
        assert session["status"] == "running"
        # The refused submit did not write its payload.
        assert session["analysis_yaml"] == "pipeline: first"
        assert store.list_queue() == []

    def test_claim_on_running_session_is_refused(self, tmp_path) -> None:
        store = SessionStore(str(tmp_path / "s.db"))
        store.create_session("s1", source="interactive", task_text="do it")
        assert store.claim_task_and_enqueue("s1", task_text="do it", priority=0) is True
        store.update_status("s1", "running")

        assert store.claim_task_and_enqueue("s1", task_text="do it", priority=0) is False
        # Still exactly one queue row; the loser wrote nothing.
        assert [row["session_id"] for row in store.list_queue()] == ["s1"]

    def test_unknown_session_is_not_claimed(self, tmp_path) -> None:
        store = SessionStore(str(tmp_path / "s.db"))

        assert store.claim_task_and_enqueue("nope", priority=0) is False
        assert store.list_queue() == []

    def test_concurrent_claims_keep_one_row_and_last_write(self, tmp_path) -> None:
        """New contract: pending re-submits are accepted, the queue keeps one row.

        Every writer is legitimate (the session is pending), so the queue
        must not grow past its primary-key limit and the session must keep one
        of the submitted payloads — no update is silently lost.
        """
        store = SessionStore(str(tmp_path / "s.db"))
        store.create_session("s1", source="interactive", task_text="do it")
        payloads = [f"pipeline: candidate-{i}" for i in range(8)]
        results: list[bool] = []
        barrier = threading.Barrier(len(payloads))

        def worker(payload: str) -> None:
            barrier.wait(timeout=5)
            results.append(store.claim_task_and_enqueue("s1", analysis_yaml=payload, priority=0))

        threads = [threading.Thread(target=worker, args=(p,)) for p in payloads]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        assert results == [True] * len(payloads)
        assert [row["session_id"] for row in store.list_queue()] == ["s1"]
        session = store.get_session("s1")
        assert session is not None
        assert session["status"] == "pending"
        assert session["analysis_yaml"] in payloads

    def test_legacy_sessions_table_gets_manifest_dir(self, tmp_path) -> None:
        """An existing DB must gain the new column instead of breaking on insert."""
        db = str(tmp_path / "legacy.db")
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE sessions ("
            "session_id TEXT PRIMARY KEY, batch_id TEXT, source TEXT,"
            "task_text TEXT, analysis_yaml TEXT, status TEXT,"
            "created_at TEXT, updated_at TEXT)"
        )
        conn.commit()
        conn.close()

        store = SessionStore(db)
        try:
            store.create_session("legacy", source="cli", manifest_dir="/tmp/paper")
            assert store.get_session("legacy")["manifest_dir"] == "/tmp/paper"
            columns = {row[1] for row in store._conn.execute("PRAGMA table_info(sessions)")}
            assert "manifest_dir" in columns
        finally:
            store.close()

    def test_dequeue_from_other_store_blocks_claim(self, tmp_path) -> None:
        """Compose topology: api and worker are separate processes on one file."""
        db = str(tmp_path / "shared.db")
        api_store = SessionStore(db)
        worker_store = SessionStore(db)
        try:
            api_store.create_session("s1", source="interactive", analysis_yaml="pipeline: first")
            assert (
                api_store.claim_task_and_enqueue("s1", analysis_yaml="pipeline: first", priority=0)
                is True
            )

            # The worker process claims the entry: status flips to running.
            assert worker_store.dequeue() == "s1"
            assert worker_store.get_session("s1")["status"] == "running"

            # The api process now sees running and refuses the late submit.
            assert (
                api_store.claim_task_and_enqueue("s1", analysis_yaml="pipeline: late", priority=0)
                is False
            )
            assert api_store.list_queue() == []
        finally:
            api_store.close()
            worker_store.close()


def test_refused_is_a_terminal_lifecycle_state(store: SessionStore) -> None:
    """A refusal is an outcome of its own; it must not be recorded as failed."""
    store.create_session("s1", source="interactive")
    store.update_status("s1", "refused")

    assert store.get_session("s1")["status"] == "refused"
    assert [row["session_id"] for row in store.list_sessions(status="refused")] == ["s1"]


def test_session_facts_are_append_only_with_a_latest_projection(store: SessionStore) -> None:
    """Facts keep history: a second write is a new revision, not an overwrite."""
    store.set_fact("s1", "data_profile", {"kind": "wgs", "n_samples": 12})
    assert store.get_fact("s1", "data_profile") == {"kind": "wgs", "n_samples": 12}

    store.set_fact("s1", "data_profile", {"kind": "rnaseq"})
    store.set_fact("s1", "decision", '{"action": "auto"}')

    # Current state is the latest revision per kind.
    assert store.get_fact("s1", "data_profile") == {"kind": "rnaseq"}
    assert store.get_facts("s1") == {
        "data_profile": {"kind": "rnaseq"},
        "decision": {"action": "auto"},
    }
    assert store.get_fact("s1", "missing") is None

    # History is preserved in revision order (the audit trail of §6.3).
    history = store.get_fact_history("s1", "data_profile")
    assert [entry["revision"] for entry in history] == [1, 2]
    assert [entry["payload"] for entry in history] == [
        {"kind": "wgs", "n_samples": 12},
        {"kind": "rnaseq"},
    ]
    assert all(entry["created_at"].endswith("+00:00") for entry in history)
    assert store.get_fact_history("s1", "missing") == []


def test_fact_kind_is_restricted_to_the_pilot_kinds(store: SessionStore) -> None:
    with pytest.raises(ValueError, match="kind"):
        store.set_fact("s1", "not_a_pilot_kind", {"x": 1})


def test_old_session_facts_schema_is_migrated(tmp_path) -> None:
    """A database created before revisions keeps its facts as revision 1."""
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        "CREATE TABLE session_facts ("
        " session_id TEXT NOT NULL, kind TEXT NOT NULL,"
        " payload TEXT NOT NULL, created_at TEXT NOT NULL,"
        " PRIMARY KEY (session_id, kind));"
    )
    conn.execute(
        "INSERT INTO session_facts VALUES ('s1', 'decision', '{\"action\": \"auto\"}',"
        " '2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()

    legacy = SessionStore(str(db_path))
    try:
        assert legacy.get_fact("s1", "decision") == {"action": "auto"}
        assert [entry["revision"] for entry in legacy.get_fact_history("s1", "decision")] == [1]

        legacy.set_fact("s1", "decision", {"action": "ask"})
        assert legacy.get_fact("s1", "decision") == {"action": "ask"}
        assert [entry["revision"] for entry in legacy.get_fact_history("s1", "decision")] == [1, 2]
    finally:
        legacy.close()


def test_corrupt_fact_payload_does_not_crash_a_read(store: SessionStore) -> None:
    store.set_fact("s1", "verification", "{not json")
    assert store.get_fact("s1", "verification") == {"raw": "{not json"}
    assert store.get_facts("s1") == {"verification": {"raw": "{not json"}}
    history = store.get_fact_history("s1", "verification")
    assert [(entry["revision"], entry["payload"]) for entry in history] == [
        (1, {"raw": "{not json"})
    ]


def test_pipeline_validation_upsert_and_filter(store: SessionStore) -> None:
    from loom.explore.models import DataKind, PipelineValidation, ValidationStatus

    validation = PipelineValidation(
        pipeline="bacass",
        organism_pack="ecoli_k12",
        data_kind=DataKind.WGS,
        status=ValidationStatus.EXPERIMENTAL,
        evidence_session_id="s1",
    )
    store.upsert_validation(validation)

    row = store.get_validation("bacass", "ecoli_k12", "wgs")
    assert row is not None
    assert row["status"] == "experimental"
    assert row["evidence_session_id"] == "s1"

    store.upsert_validation(validation.model_copy(update={"status": ValidationStatus.VALIDATED}))
    assert store.get_validation("bacass", "ecoli_k12", "wgs")["status"] == "validated"
    assert [row["pipeline"] for row in store.list_validations(status="validated")] == ["bacass"]
    assert store.list_validations(status="experimental") == []


def test_invalid_validation_status_is_rejected(store: SessionStore) -> None:
    from types import SimpleNamespace

    with pytest.raises(ValueError):
        store.upsert_validation(
            SimpleNamespace(
                pipeline="bacass",
                organism_pack="ecoli_k12",
                data_kind="wgs",
                status="trust-me",
            )
        )


# -- steer queue (spec §1.2): atomic append / claim / confirm -------------------


def test_steer_queue_append_claim_confirm_round_trip(store: SessionStore) -> None:
    store.append_steer_message("s1", "первое")
    store.append_steer_message("s1", "второе")

    assert store.claim_steer_messages("s1") == ["первое", "второе"]
    store.confirm_steer_messages("s1", 2)

    assert store.claim_steer_messages("s1") == []
    # The fact keeps the queue shape the pilot reads (empty after the drain).
    assert store.get_fact("s1", "steer_queue")["messages"] == []


def test_steer_confirm_keeps_messages_appended_after_the_claim(store: SessionStore) -> None:
    """The confirm drops exactly the delivered prefix, not the live queue."""
    store.append_steer_message("s1", "доставлено")
    claimed = store.claim_steer_messages("s1")
    store.append_steer_message("s1", "пришло пока шла доставка")

    store.confirm_steer_messages("s1", len(claimed))

    assert store.claim_steer_messages("s1") == ["пришло пока шла доставка"]


def test_steer_queue_survives_concurrent_append_and_drain_across_connections(
    tmp_path,
) -> None:
    """Split deploy (C2): the api process queues while the worker drains.

    Two connections to the same database, two threads: every queued message
    must be claimed exactly once — no loss, no duplicates.
    """
    db_path = str(tmp_path / "loom.db")
    writer = SessionStore(db_path)
    drainer = SessionStore(db_path)
    total = 120
    expected = [f"m{index:03d}" for index in range(total)]
    collected: list[str] = []
    done = threading.Event()

    def drain() -> None:
        deadline = time.monotonic() + 10
        while len(collected) < total and time.monotonic() < deadline:
            batch = drainer.claim_steer_messages("s1")
            if not batch:
                continue
            collected.extend(batch)  # "persist" before the confirm
            drainer.confirm_steer_messages("s1", len(batch))
        done.set()

    thread = threading.Thread(target=drain)
    thread.start()
    for text in expected:
        writer.append_steer_message("s1", text)
    done.wait(timeout=15)
    thread.join(timeout=5)

    assert sorted(collected) == expected  # every message exactly once
    assert drainer.claim_steer_messages("s1") == []
    writer.close()
    drainer.close()


# -- conditional cancel (M3): a terminal status is never regressed --------------


def test_cancel_if_active_cancels_a_live_session(store: SessionStore) -> None:
    store.create_session("s1", source="interactive")

    assert store.cancel_if_active("s1") == "cancelled"
    assert store.get_session("s1")["status"] == "cancelled"


def test_cancel_if_active_does_not_regress_a_terminal_status(store: SessionStore) -> None:
    """The UPDATE is conditional: done/failed/cancelled survive a late cancel."""
    store.create_session("s1", source="interactive")
    store.update_status("s1", "done")

    assert store.cancel_if_active("s1") == "done"
    assert store.get_session("s1")["status"] == "done"

    store.create_session("s2", source="interactive")
    store.update_status("s2", "failed")
    assert store.cancel_if_active("s2") == "failed"
    assert store.get_session("s2")["status"] == "failed"


def test_cancel_if_active_rejects_an_unknown_session(store: SessionStore) -> None:
    with pytest.raises(ValueError, match="unknown session"):
        store.cancel_if_active("nope")


def test_cancel_if_active_does_not_regress_a_refused_session(store: SessionStore) -> None:
    """A refusal is terminal too: a late cancel must not rewrite it.

    `refused` is in SESSION_STATUSES and gc.TERMINAL_STATUSES, so a cancel that
    only excludes done/failed/cancelled silently turned "the admission refused
    this run" into "the operator cancelled it".
    """
    store.create_session("s1", source="interactive")
    store.update_status("s1", "refused")

    assert store.cancel_if_active("s1") == "refused"
    assert store.get_session("s1")["status"] == "refused"


# -- execution leases: claim semantics and the periodic-recovery query ----------


def test_claim_execution_refuses_a_foreign_boot_until_the_lease_expires(
    store: SessionStore,
) -> None:
    """A live lease is never stolen; a lapsed one is reclaimed (spec §4.2)."""
    store.create_session("s1", source="interactive")
    store.update_status("s1", "running")

    # A second process (different pid -> different owner, different boot) cannot
    # take a live lease.
    assert store.claim_execution("s1", "host:111", "bootA", 300.0) is True
    assert store.claim_execution("s1", "host:222", "bootB", 300.0) is False
    # The holder renews its own lease.
    assert store.claim_execution("s1", "host:111", "bootA", 300.0) is True

    # A short lease lapses on its own; the next owner may then claim it.
    store.create_session("s2", source="interactive")
    store.update_status("s2", "running")
    assert store.claim_execution("s2", "host:111", "bootA", 0.01) is True
    time.sleep(0.05)
    assert store.claim_execution("s2", "host:222", "bootB", 300.0) is True


def test_sessions_with_lapsed_lease_lists_only_unprotected_running_sessions(
    store: SessionStore,
) -> None:
    """The recovery sweep asks this: a live lease of any owner is excluded."""
    # running, no lease at all: a crash between the claim and the lease
    store.create_session("no-lease", source="interactive")
    store.update_status("no-lease", "running")
    # running, lease of a dead boot that already lapsed
    store.create_session("lapsed", source="interactive")
    store.update_status("lapsed", "running")
    assert store.claim_execution("lapsed", "host:111", "bootA", 0.01) is True
    # running, a live lease: somebody is still driving it
    store.create_session("live", source="interactive")
    store.update_status("live", "running")
    assert store.claim_execution("live", "host:222", "bootB", 300.0) is True
    # not running: never a recovery candidate
    store.create_session("done", source="interactive")
    store.update_status("done", "done")
    assert store.claim_execution("done", "host:111", "bootA", 0.01) is True
    time.sleep(0.05)

    assert sorted(store.sessions_with_lapsed_lease()) == ["lapsed", "no-lease"]


def test_terminal_statuses_include_refused() -> None:
    """One set decides what a cancel may not touch (done/failed/cancelled/refused)."""
    from loom.store.store import TERMINAL_STATUSES

    assert frozenset({"done", "failed", "cancelled", "refused"}) == TERMINAL_STATUSES
    assert TERMINAL_STATUSES <= SESSION_STATUSES


def test_events_of_kinds_filters_in_sql_and_keeps_order(store: SessionStore) -> None:
    store.create_session("s1", source="interactive")
    store.append_event("s1", "stage", '{"node": "plan"}')
    store.append_event("s1", "intervention", '{"type": "retry"}')
    store.append_event("s1", "error", '{"error": "boom"}')
    store.append_event("s1", "intervention", '{"type": "repair"}')

    rows = store.events_of_kinds("s1", ("intervention", "error"))

    assert [row["kind"] for row in rows] == ["intervention", "error", "intervention"]
    assert [row["seq"] for row in rows] == [2, 3, 4]
    assert store.events_of_kinds("s1", ()) == []
