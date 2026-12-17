"""Atomic per-session sequence allocation across separate connections (spec §4.1, §8).

Two SessionStore instances model two processes writing events/decisions to one
SQLite file. The seq must be unique and gap-free for replay; the store-level
guarantee does not claim multi-process execution support.
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

import pytest

from loom.store import SequenceTable, SessionStore


@pytest.fixture()
def db(tmp_path: Path) -> str:
    return str(tmp_path / "loom.db")


@pytest.fixture()
def stores(db: str) -> Generator[tuple[SessionStore, SessionStore], None, None]:
    first = SessionStore(db)
    second = SessionStore(db)
    try:
        first.create_session("s1", source="interactive")
        yield first, second
    finally:
        first.close()
        second.close()


def _run_writers(writers: list[Any]) -> None:
    barrier = threading.Barrier(len(writers))
    failures: list[BaseException] = []

    def run(writer: Any) -> None:
        barrier.wait(timeout=10)
        try:
            writer()
        except BaseException as exc:  # pragma: no cover - failure path
            failures.append(exc)

    threads = [threading.Thread(target=run, args=(writer,)) for writer in writers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert failures == []


def test_concurrent_event_seqs_are_unique_and_increasing(
    stores: tuple[SessionStore, SessionStore],
) -> None:
    first, second = stores
    per_writer = 25
    seen: list[int] = []
    lock = threading.Lock()

    def writer(store: SessionStore) -> Any:
        def run() -> None:
            for index in range(per_writer):
                seq = store.append_event("s1", "stage", f'{{"i": {index}}}')
                with lock:
                    seen.append(seq)

        return run

    _run_writers([writer(first), writer(second)])

    assert sorted(seen) == list(range(1, 2 * per_writer + 1))
    assert len(set(seen)) == len(seen)

    events = first.get_events("s1")
    assert [event["seq"] for event in events] == list(range(1, 2 * per_writer + 1))
    # Replay with a cursor returns every remaining row exactly once.
    tail = first.get_events("s1", after_seq=10)
    assert [event["seq"] for event in tail] == list(range(11, 2 * per_writer + 1))
    assert len({event["seq"] for event in tail}) == len(tail)


def test_concurrent_decision_seqs_are_unique(
    stores: tuple[SessionStore, SessionStore],
) -> None:
    first, second = stores
    per_writer = 20
    seen: list[int] = []
    lock = threading.Lock()

    def writer(store: SessionStore) -> Any:
        def run() -> None:
            for index in range(per_writer):
                seq = store.record_decision("s1", kind="step", action=f"step-{index}")
                with lock:
                    seen.append(seq)

        return run

    _run_writers([writer(first), writer(second)])

    assert sorted(seen) == list(range(1, 2 * per_writer + 1))
    rows = first.decisions("s1")
    assert [row["seq"] for row in rows] == list(range(1, 2 * per_writer + 1))


def test_partial_insert_failure_leaves_no_gap(
    stores: tuple[SessionStore, SessionStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    first, _second = stores
    real_conn = first._conn

    class _FailingConn:
        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn
            self.rolled_back = 0

        def __getattr__(self, name: str) -> Any:
            return getattr(self._conn, name)

        def execute(self, sql: str, *params: Any) -> Any:
            if sql.lstrip().upper().startswith("INSERT INTO EVENTS"):
                raise sqlite3.OperationalError("disk I/O error")
            return self._conn.execute(sql, *params)

        def rollback(self) -> None:
            self.rolled_back += 1
            self._conn.rollback()

    failing = _FailingConn(real_conn)
    monkeypatch.setattr(first, "_conn", failing)

    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        first.append_event("s1", "stage", "{}")

    assert failing.rolled_back == 1
    monkeypatch.setattr(first, "_conn", real_conn)
    # The failed allocation did not consume a seq: replay starts at 1.
    assert first.get_events("s1") == []
    assert first.append_event("s1", "stage", "{}") == 1
    assert [event["seq"] for event in first.get_events("s1")] == [1]


def test_next_session_seq_rejects_a_raw_table_name(
    stores: tuple[SessionStore, SessionStore],
) -> None:
    first, _second = stores
    with pytest.raises(TypeError, match="SequenceTable"):
        first.next_session_seq("s1", "events")  # type: ignore[arg-type]


def test_allocated_sequences_are_per_session(
    stores: tuple[SessionStore, SessionStore],
) -> None:
    first, second = stores
    first.create_session("s2", source="interactive")
    first.append_event("s1", "stage", "{}")
    second.append_event("s2", "stage", "{}")
    second.append_event("s1", "stage", "{}")

    assert [event["seq"] for event in first.get_events("s1")] == [1, 2]
    assert [event["seq"] for event in first.get_events("s2")] == [1]
    # The enum resolves to an allowlisted table, not caller-supplied SQL.
    with first.write_transaction() as conn:
        assert first.next_session_seq("s1", SequenceTable.EVENTS) == 3
        conn.execute("DELETE FROM events WHERE seq = 3 AND session_id = 's1'")


def test_nested_write_transactions_commit_at_the_outer_boundary(db: str) -> None:
    store = SessionStore(db)
    try:
        store.create_session("s1", source="interactive")
        with store.write_transaction():
            first = store.append_event("s1", "stage", "{}")
            with store.write_transaction():
                second = store.append_event("s1", "stage", "{}")
        assert (first, second) == (1, 2)
    finally:
        store.close()

    reopened = SessionStore(db)
    try:
        assert [event["seq"] for event in reopened.get_events("s1")] == [1, 2]
    finally:
        reopened.close()


def test_nested_failure_rolls_back_only_the_inner_block(db: str) -> None:
    store = SessionStore(db)
    try:
        store.create_session("s1", source="interactive")
        with store.write_transaction():
            store.append_event("s1", "stage", '{"n": 1}')
            with pytest.raises(RuntimeError, match="inner"), store.write_transaction():
                store.append_event("s1", "stage", '{"n": 2}')
                raise RuntimeError("inner")
            store.append_event("s1", "stage", '{"n": 3}')

        events = store.get_events("s1")
        assert [event["seq"] for event in events] == [1, 2]
        assert [event["payload"] for event in events] == ['{"n": 1}', '{"n": 3}']
    finally:
        store.close()


def test_write_transaction_discards_a_foreign_implicit_transaction(db: str) -> None:
    """A stray transaction from direct SQL must not be committed by a later write.

    The legacy writer layer is gone; this guard stays only because tests,
    migrations and operators still execute raw SQL on ``_conn``.
    """
    store = SessionStore(db)
    try:
        store.create_session("s1", source="interactive")
        store._conn.execute("INSERT INTO sessions (session_id, status) VALUES ('ghost', 'pending')")
        assert store._conn.in_transaction is True

        with store.write_transaction():
            store.append_event("s1", "stage", "{}")

        assert store.get_session("ghost") is None
        assert [event["seq"] for event in store.get_events("s1")] == [1]
    finally:
        store.close()


def test_write_method_does_not_commit_an_outer_transaction_early(db: str) -> None:
    store = SessionStore(db)
    try:
        store.create_session("s1", source="interactive")
        with pytest.raises(RuntimeError, match="abort"), store.write_transaction():
            store.add_artifact("s1", "report", "sessions/s1/report.md")
            assert store._conn.in_transaction is True
            raise RuntimeError("abort")
        # The nested write stayed inside the outer block and rolled back with it.
        assert store.get_artifacts("s1") == []
    finally:
        store.close()


def test_write_method_failure_inside_outer_transaction_preserves_earlier_writes(
    db: str,
) -> None:
    store = SessionStore(db)
    try:
        store.create_session("s1", source="interactive")
        with store.write_transaction():
            first = store.append_event("s1", "stage", '{"n": 1}')
            with pytest.raises(sqlite3.IntegrityError):
                store.create_batch_sessions([("dup", "a"), ("dup", "b")], batch_id="b1", priority=0)
            assert store.claim_task_and_enqueue("ghost", priority=0) is False
            second = store.append_event("s1", "stage", '{"n": 2}')
        assert (first, second) == (1, 2)
    finally:
        store.close()

    reopened = SessionStore(db)
    try:
        assert [event["seq"] for event in reopened.get_events("s1")] == [1, 2]
        assert reopened.get_session("dup") is None
        assert reopened.list_queue() == []
    finally:
        reopened.close()


def test_write_method_error_leaves_no_open_transaction(db: str) -> None:
    """A failed write must not leave the shared connection mid-transaction."""
    store = SessionStore(db)
    try:
        store.create_session("s1", source="interactive")
        with pytest.raises(sqlite3.IntegrityError):
            store.create_batch_sessions([("dup", "a"), ("dup", "b")], batch_id="b1", priority=0)
        assert store._conn.in_transaction is False
        # A later unrelated write commits normally and stays durable.
        store.append_event("s1", "stage", "{}")
        assert [event["seq"] for event in store.get_events("s1")] == [1]
    finally:
        store.close()


def test_every_write_method_routes_through_write_transaction(
    db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B17: no write method may fall back to implicit execute + commit.

    A spy on the single transaction boundary catches any method still on the
    removed legacy path, including ones whose old decorator happened to
    emulate the same outcome.
    """
    store = SessionStore(db)
    try:
        store.create_session("s1", source="interactive")
        real = store.write_transaction
        entries = 0

        @contextlib.contextmanager
        def spy() -> Generator[sqlite3.Connection, None, None]:
            nonlocal entries
            entries += 1
            with real() as conn:
                yield conn

        monkeypatch.setattr(store, "write_transaction", spy)
        calls: list[tuple[str, Callable[[], object]]] = [
            ("create_session", lambda: store.create_session("s2", source="interactive")),
            ("update_task", lambda: store.update_task("s2", task_text="t")),
            (
                "create_batch_sessions",
                lambda: store.create_batch_sessions([("s3", "x")], batch_id="b1", priority=10),
            ),
            ("update_status", lambda: store.update_status("s2", "running")),
            (
                "transition_status",
                lambda: store.transition_status("s2", "waiting_hitl", expected="running"),
            ),
            ("restart_status", lambda: store.restart_status("s2")),
            ("cancel_if_active", lambda: store.cancel_if_active("s2")),
            ("set_fact", lambda: store.set_fact("s2", "snapshot", {"a": 1})),
            ("prune_memories", lambda: store.prune_memories("fact", 5)),
            ("set_manifest_dir", lambda: store.set_manifest_dir("s2", None)),
            ("set_data_dir", lambda: store.set_data_dir("s2", None)),
            ("set_pipeline_name", lambda: store.set_pipeline_name("s2", "p")),
            ("add_notification", lambda: store.add_notification("s2", "job_done", {"a": 1})),
            ("dismiss_notification", lambda: store.dismiss_notification(999999)),
            ("clear_notifications", lambda: store.clear_notifications()),
            ("add_audit", lambda: store.add_audit("tester", "test")),
            ("enqueue", lambda: store.enqueue("s2", 0)),
            ("dequeue", lambda: store.dequeue()),
            ("remove", lambda: store.remove("s2")),
            ("set_pending", lambda: store.set_pending("s2", "admission", "{}")),
            ("clear_pending", lambda: store.clear_pending("s2")),
            (
                "save_verdict",
                lambda: store.save_verdict("s2", "not_reproduced", "[]", 0),
            ),
            ("add_artifact", lambda: store.add_artifact("s2", "report", "k")),
            ("add_cost", lambda: store.add_cost("s2", "compute", 1, 1, 1.0)),
            ("delete_session", lambda: store.delete_session("s3")),
        ]
        for name, call in calls:
            entries = 0
            call()
            assert entries >= 1, f"{name} did not use write_transaction"
    finally:
        store.close()


def test_stored_open_run_states_mirror_the_execution_contract() -> None:
    from loom.execution.models import OPEN_RUN_STATES
    from loom.store import _OPEN_RUN_STATE_VALUES

    assert frozenset(_OPEN_RUN_STATE_VALUES) == frozenset(state.value for state in OPEN_RUN_STATES)
