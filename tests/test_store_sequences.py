"""Atomic per-session sequence allocation across separate connections (spec §4.1, §8).

Two SessionStore instances model two processes writing events/decisions to one
SQLite file. The seq must be unique and gap-free for replay; the store-level
guarantee does not claim multi-process execution support.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from loom.server.store import SequenceTable, SessionStore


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
