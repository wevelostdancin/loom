"""PlanStore, execution leases and schema-migration serialization (spec §4.2/§4.3).

A plan revision is immutable and persisted before the first side effect; the
active pointer is switched in the same transaction. The execution lease is the
cross-process claim on one session, and schema upgrades must survive two
processes initializing the same old database at once.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from loom.execution.ledger import (
    InputManifest,
    RunLedger,
    RunOwnershipError,
    RunState,
    compute_idempotency_key,
)
from loom.execution.models import ExecutionPlan, PlanLimits, PlanStep, canonical_json, seal_plan
from loom.execution.plan_store import PlanConflict, PlanNotFound, PlanStore
from loom.server.store import SessionStore


@pytest.fixture()
def store(tmp_path: Path) -> Generator[SessionStore, None, None]:
    s = SessionStore(str(tmp_path / "loom.db"))
    yield s
    s.close()


@pytest.fixture()
def plans(store: SessionStore) -> PlanStore:
    return PlanStore(store)


def make_plan(
    session_id: str = "s1",
    revision: int = 1,
    *,
    params: dict[str, Any] | None = None,
    limits: PlanLimits | None = None,
    goal: str = "assemble the genome",
) -> ExecutionPlan:
    step = PlanStep(
        id="step1",
        pipeline="demo",
        params=params if params is not None else {"min_quality": 20},
        pipeline_content_hash="0" * 64,
    )
    return seal_plan(
        session_id=session_id,
        goal=goal,
        steps=(step,),
        limits=limits if limits is not None else PlanLimits(),
        revision=revision,
    )


def test_save_and_load_round_trip_the_exact_body_and_hash(
    store: SessionStore, plans: PlanStore
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()

    assert plans.save(plan) == plan.plan_id

    loaded = plans.load(plan.plan_id, plan.revision)
    assert loaded == plan
    assert loaded.plan_hash == plan.plan_hash
    assert loaded.model_dump(mode="json") == plan.model_dump(mode="json")

    row = store._conn.execute(
        "SELECT plan_id, session_id, revision, plan_hash, body_json FROM plans"
    ).fetchone()
    assert row["plan_id"] == plan.plan_id
    assert row["session_id"] == "s1"
    assert row["revision"] == 1
    assert row["plan_hash"] == plan.plan_hash
    assert json.loads(row["body_json"])["plan_hash"] == plan.plan_hash


def test_unknown_plan_and_unknown_session_are_reported(
    store: SessionStore, plans: PlanStore
) -> None:
    with pytest.raises(PlanNotFound):
        plans.load("plan-" + "a" * 64, 1)
    with pytest.raises(PlanNotFound):
        plans.save(make_plan(session_id="ghost"))


def test_replan_appends_a_revision_and_leaves_the_old_body_unchanged(
    store: SessionStore, plans: PlanStore
) -> None:
    store.create_session("s1", source="interactive")
    first = make_plan()
    plans.save(first)
    second = make_plan(revision=2, params={"min_quality": 30})

    assert first.plan_id != second.plan_id
    plans.save(second)

    assert plans.active_for_session("s1") == second
    # The old revision is still byte-identical to what was saved.
    assert plans.load(first.plan_id, first.revision) == first
    rows = store._conn.execute("SELECT plan_id, revision FROM plans ORDER BY revision").fetchall()
    assert [(row["plan_id"], row["revision"]) for row in rows] == [
        (first.plan_id, 1),
        (second.plan_id, 2),
    ]


def test_duplicate_plan_id_and_revision_with_a_different_body_is_rejected(
    store: SessionStore, plans: PlanStore
) -> None:
    store.create_session("s1", source="interactive")
    # plan_id ignores limits, plan_hash covers them: same identity, other body.
    original = make_plan(limits=PlanLimits(memory_budget_gb=8.0))
    tampered = make_plan(limits=PlanLimits(memory_budget_gb=16.0))
    assert original.plan_id == tampered.plan_id
    assert original.plan_hash != tampered.plan_hash
    plans.save(original)

    with pytest.raises(PlanConflict, match="revision"):
        plans.save(tampered)

    assert plans.load(original.plan_id, 1) == original
    assert plans.active_for_session("s1") == original


def test_save_writes_the_plan_and_the_active_pointer_in_one_transaction(
    store: SessionStore, plans: PlanStore
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    real_conn = store._conn

    class _FailingConn:
        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn
            self.rollbacks = 0

        def __getattr__(self, name: str) -> Any:
            return getattr(self._conn, name)

        def execute(self, sql: str, *params: Any) -> Any:
            if sql.lstrip().upper().startswith("UPDATE SESSIONS"):
                raise sqlite3.OperationalError("database is locked")
            return self._conn.execute(sql, *params)

        def rollback(self) -> None:
            self.rollbacks += 1
            self._conn.rollback()

    failing = _FailingConn(real_conn)
    store._conn = failing  # type: ignore[assignment]
    try:
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            plans.save(plan)
    finally:
        store._conn = real_conn  # type: ignore[assignment]

    assert failing.rollbacks == 1
    assert store._conn.execute("SELECT COUNT(*) AS n FROM plans").fetchone()["n"] == 0
    session = store.get_session("s1")
    assert session is not None
    assert session["active_plan_id"] is None
    assert session["active_plan_revision"] is None


def test_identical_plan_is_idempotent_even_with_open_runs(
    store: SessionStore, plans: PlanStore, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    ledger = RunLedger(store, owner_instance_id="owner-a", boot_id="boot-a")
    ledger.prepare(plan, plan.steps[0], 1, str(tmp_path / "work"), InputManifest.empty())

    assert plans.save(plan) == plan.plan_id
    assert store._conn.execute("SELECT COUNT(*) AS n FROM plans").fetchone()["n"] == 1
    assert plans.active_for_session("s1") == plan


def test_a_different_plan_is_rejected_while_the_session_has_open_runs(
    store: SessionStore, plans: PlanStore, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    ledger = RunLedger(store, owner_instance_id="owner-a", boot_id="boot-a")
    ledger.prepare(plan, plan.steps[0], 1, str(tmp_path / "work"), InputManifest.empty())
    replan = make_plan(revision=2, params={"min_quality": 30})

    with pytest.raises(PlanConflict, match="open"):
        plans.save(replan)

    assert plans.active_for_session("s1") == plan
    assert store._conn.execute("SELECT COUNT(*) AS n FROM plans").fetchone()["n"] == 1


def test_active_for_session_returns_the_activated_revision_not_the_latest_row(
    store: SessionStore, plans: PlanStore
) -> None:
    store.create_session("s1", source="interactive")
    active = make_plan()
    plans.save(active)
    # A row that exists but was never activated must not win the lookup.
    stale_newer = make_plan(revision=9, params={"min_quality": 99}, goal="later work")
    store._conn.execute(
        "INSERT INTO plans (plan_id, session_id, revision, plan_hash, body_json, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            stale_newer.plan_id,
            "s1",
            9,
            stale_newer.plan_hash,
            canonical_json(stale_newer.model_dump(mode="json")),
            "2026-01-01T00:00:00+00:00",
        ),
    )
    store._conn.commit()

    assert plans.active_for_session("s1") == active
    assert plans.active_for_session("unknown") is None


def test_create_session_persists_the_runtime_marker_atomically(store: SessionStore) -> None:
    store.create_session("default", source="interactive")
    store.create_session("agent", source="interactive", runtime="agent")

    assert store.get_session("default")["runtime"] == "agent"
    assert store.get_session("agent")["runtime"] == "agent"
    with pytest.raises(ValueError, match="runtime"):
        store.create_session("bogus", source="interactive", runtime="worker")


def test_runtime_marker_survives_reopen(tmp_path: Path) -> None:
    db = str(tmp_path / "loom.db")
    store = SessionStore(db)
    store.create_session("agent", source="interactive", runtime="agent")
    store.close()

    reopened = SessionStore(db)
    try:
        assert reopened.get_session("agent")["runtime"] == "agent"
    finally:
        reopened.close()


def test_execution_lease_is_exclusive_across_two_connections(tmp_path: Path) -> None:
    db = str(tmp_path / "loom.db")
    first = SessionStore(db)
    second = SessionStore(db)
    try:
        first.create_session("s1", source="interactive")

        assert first.claim_execution("s1", "owner-a", "boot-a", 60) is True
        assert second.claim_execution("s1", "owner-b", "boot-b", 60) is False
        # The owner may renew its own lease.
        assert first.claim_execution("s1", "owner-a", "boot-a", 60) is True
        assert second.heartbeat_execution("s1", "owner-b", "boot-b", 60) is False
        assert first.heartbeat_execution("s1", "owner-a", "boot-a", 60) is True

        assert second.release_execution("s1", "owner-b", "boot-b") is False
        assert first.release_execution("s1", "owner-a", "boot-a") is True
        assert second.claim_execution("s1", "owner-b", "boot-b", 60) is True
    finally:
        first.close()
        second.close()


def test_expired_lease_can_be_reclaimed_only_after_the_owner_is_stale(tmp_path: Path) -> None:
    db = str(tmp_path / "loom.db")
    first = SessionStore(db)
    second = SessionStore(db)
    try:
        first.create_session("s1", source="interactive")
        assert first.claim_execution("s1", "owner-a", "boot-a", 0.05) is True

        # Still inside the ttl: the second owner must lose.
        assert second.claim_execution("s1", "owner-b", "boot-b", 60) is False
        time.sleep(0.12)

        assert second.claim_execution("s1", "owner-b", "boot-b", 60) is True
        # The stale owner can no longer heartbeat or release the lease.
        assert first.heartbeat_execution("s1", "owner-a", "boot-a", 60) is False
        assert first.release_execution("s1", "owner-a", "boot-a") is False
        assert second.heartbeat_execution("s1", "owner-b", "boot-b", 60) is True
    finally:
        first.close()
        second.close()


def _dead_running_run(store: SessionStore, plans: PlanStore, tmp_path: Path) -> Any:
    """One running run owned by a previous boot, plus a terminal sibling."""
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    dead = RunLedger(store, owner_instance_id="owner-a", boot_id="boot-a")
    open_run = dead.prepare(plan, plan.steps[0], 1, str(tmp_path / "open"), InputManifest.empty())
    dead.mark_launch_lock(open_run.run_id, str(tmp_path / "open" / "launch.lock"))
    dead.mark_running(open_run.run_id, 4242)
    terminal = dead.prepare(plan, plan.steps[0], 2, str(tmp_path / "done"), InputManifest.empty())
    dead.finish(terminal.run_id, RunState.FAILED, {"error": "x"}, 1)
    return open_run, terminal


def _backdate_heartbeat(store: SessionStore, run_id: str) -> None:
    stale = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    store._conn.execute("UPDATE runs SET heartbeat_at = ? WHERE run_id = ?", (stale, run_id))
    store._conn.commit()


def test_adoption_requires_the_live_lease_and_a_stale_heartbeat(
    store: SessionStore, plans: PlanStore, tmp_path: Path
) -> None:
    open_run, _terminal = _dead_running_run(store, plans, tmp_path)
    fresh = RunLedger(store, owner_instance_id="owner-b", boot_id="boot-b")

    with pytest.raises(RunOwnershipError, match="lease"):
        fresh.adopt_stale_runs("s1", "owner-b", "boot-b")

    assert store.claim_execution("s1", "owner-c", "boot-c", 60) is True
    with pytest.raises(RunOwnershipError, match="lease"):
        fresh.adopt_stale_runs("s1", "owner-b", "boot-b")
    assert store.release_execution("s1", "owner-c", "boot-c") is True

    assert store.claim_execution("s1", "owner-b", "boot-b", 60) is True
    # A fresh heartbeat means the old owner may still be alive: refuse.
    with pytest.raises(RunOwnershipError, match="live"):
        fresh.adopt_stale_runs("s1", "owner-b", "boot-b")
    assert fresh.get(open_run.run_id).owner_instance_id == "owner-a"

    _backdate_heartbeat(store, open_run.run_id)
    adopted = fresh.adopt_stale_runs("s1", "owner-b", "boot-b")
    assert [record.run_id for record in adopted] == [open_run.run_id]


def test_adoption_transfers_open_runs_and_records_the_previous_owner(
    store: SessionStore, plans: PlanStore, tmp_path: Path
) -> None:
    open_run, terminal = _dead_running_run(store, plans, tmp_path)
    _backdate_heartbeat(store, open_run.run_id)
    assert store.claim_execution("s1", "owner-b", "boot-b", 60) is True
    fresh = RunLedger(store, owner_instance_id="owner-b", boot_id="boot-b")

    adopted = fresh.adopt_stale_runs("s1", "owner-b", "boot-b")

    assert [record.run_id for record in adopted] == [open_run.run_id]
    assert adopted[0].owner_instance_id == "owner-b"
    assert adopted[0].boot_id == "boot-b"
    assert adopted[0].state == RunState.RUNNING
    # Terminal history keeps its original owner.
    assert fresh.get(terminal.run_id).owner_instance_id == "owner-a"
    events = [e for e in store.get_events("s1") if e["kind"] == "run_adopted"]
    assert len(events) == 1
    payload = json.loads(events[0]["payload"])
    assert payload["run_id"] == open_run.run_id
    assert payload["previous_owner"] == "owner-a"
    assert payload["previous_boot_id"] == "boot-a"
    assert payload["new_owner"] == "owner-b"
    assert payload["new_boot_id"] == "boot-b"


def test_concurrent_initialization_on_an_old_database_does_not_race_migrations(
    tmp_path: Path,
) -> None:
    db = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE sessions ("
        "session_id TEXT PRIMARY KEY, batch_id TEXT, source TEXT, task_text TEXT,"
        " analysis_yaml TEXT, status TEXT, created_at TEXT, updated_at TEXT)"
    )
    conn.execute(
        "INSERT INTO sessions VALUES ('legacy', NULL, 'cli', 't', NULL, 'done',"
        " '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()

    workers = 6
    barrier = threading.Barrier(workers)
    failures: list[BaseException] = []

    def initialize() -> None:
        barrier.wait(timeout=10)
        try:
            initialized = SessionStore(db)
            initialized.close()
        except BaseException as exc:  # pragma: no cover - failure path
            failures.append(exc)

    threads = [threading.Thread(target=initialize) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert failures == []
    check = sqlite3.connect(db)
    check.row_factory = sqlite3.Row
    try:
        columns = {row["name"] for row in check.execute("PRAGMA table_info(sessions)")}
        assert {"manifest_dir", "agent_mode", "runtime", "active_plan_id"} <= columns
        assert {"active_plan_revision"} <= columns
        legacy = check.execute("SELECT runtime FROM sessions WHERE session_id='legacy'").fetchone()
        # The removed graph runtime's stored marker is migrated to the one
        # runtime there is (v3 migration), so no row points at a dead module.
        assert legacy["runtime"] == "agent"
        version = check.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()
        assert version["version"] >= 1
    finally:
        check.close()


def test_plan_hash_from_the_row_is_verified_against_the_body(
    store: SessionStore, plans: PlanStore
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    store._conn.execute(
        "UPDATE plans SET plan_hash = ? WHERE plan_id = ? AND revision = ?",
        (hashlib.sha256(b"different").hexdigest(), plan.plan_id, plan.revision),
    )
    store._conn.commit()

    with pytest.raises(ValueError, match="plan_hash"):
        plans.load(plan.plan_id, plan.revision)


def test_saving_a_stored_but_superseded_revision_is_rejected(
    store: SessionStore, plans: PlanStore
) -> None:
    store.create_session("s1", source="interactive")
    first = make_plan()
    plans.save(first)
    second = make_plan(revision=2, params={"min_quality": 30})
    plans.save(second)

    with pytest.raises(PlanConflict, match="superseded"):
        plans.save(first)

    assert plans.active_for_session("s1") == second


def test_a_caught_legacy_error_does_not_poison_later_durable_writes(tmp_path: Path) -> None:
    """The reproduced leak: duplicate insert, caught, then new-style writes.

    Before the rollback guard the shared connection kept an implicit
    transaction, so plan/run/event writes joined it and were never committed;
    reopening then saw nothing and a second initialization could hit a lock.
    """
    db = str(tmp_path / "loom.db")
    store = SessionStore(db)
    plan = make_plan()
    run_id = ""
    try:
        store.create_session("s1", source="interactive")
        with pytest.raises(sqlite3.IntegrityError):
            store.create_session("s1", source="interactive")

        plans = PlanStore(store)
        plans.save(plan)
        ledger = RunLedger(store, owner_instance_id="owner-a", boot_id="boot-a")
        record = ledger.prepare(
            plan, plan.steps[0], 1, str(tmp_path / "attempt-1"), InputManifest.empty()
        )
        run_id = record.run_id
        ledger.mark_launch_lock(run_id, str(tmp_path / "attempt-1" / "launch.lock"))
        ledger.mark_running(run_id, 123)
        store.append_event("s1", "stage", "{}")
    finally:
        store.close()

    reopened = SessionStore(db)
    try:
        assert reopened._conn.execute("SELECT COUNT(*) AS n FROM plans").fetchone()["n"] == 1
        row = reopened._conn.execute(
            "SELECT state FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        assert row["state"] == "running"
        events = reopened.get_events("s1")
        assert [event["kind"] for event in events] == ["stage"]
    finally:
        reopened.close()


def test_delete_session_refuses_open_runs_and_a_live_lease(
    store: SessionStore, plans: PlanStore, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    ledger = RunLedger(store, owner_instance_id="owner-a", boot_id="boot-a")
    record = ledger.prepare(plan, plan.steps[0], 1, str(tmp_path / "w"), InputManifest.empty())

    with pytest.raises(ValueError, match="open RunRecord"):
        store.delete_session("s1")

    ledger.finish(record.run_id, RunState.FAILED, {"error": "x"}, 1)
    assert store.claim_execution("s1", "owner-a", "boot-a", 60) is True
    with pytest.raises(ValueError, match="lease"):
        store.delete_session("s1")

    assert store.release_execution("s1", "owner-a", "boot-a") is True
    assert store.delete_session("s1") is True


def test_deletion_blockers_report_open_runs(
    store: SessionStore, plans: PlanStore, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    ledger = RunLedger(store, owner_instance_id="owner-a", boot_id="boot-a")
    ledger.prepare(plan, plan.steps[0], 1, str(tmp_path / "work"), InputManifest.empty())

    assert store.deletion_blockers("s1") == ["open_runs"]


def test_concurrent_prepare_for_launch_reports_exactly_one_creator(
    store: SessionStore, plans: PlanStore, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    ledger = RunLedger(store, owner_instance_id="owner-a", boot_id="boot-a")
    key = compute_idempotency_key(plan, plan.steps[0], 1, InputManifest.empty())
    barrier = threading.Barrier(2)
    created: list[bool] = []
    lock = threading.Lock()

    def prepare() -> None:
        barrier.wait(timeout=5)
        _, is_created = ledger.prepare_for_launch(
            plan,
            "step1",
            1,
            str(tmp_path / "work"),
            InputManifest.empty(),
            idempotency_key=key,
        )
        with lock:
            created.append(is_created)

    threads = [threading.Thread(target=prepare) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert sorted(created) == [False, True]
    assert store._conn.execute("SELECT COUNT(*) AS n FROM runs").fetchone()["n"] == 1
