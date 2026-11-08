"""Read-only connections: a reader never waits for the writer (WAL)."""

from __future__ import annotations

import threading
import time

from loom.server.store import SessionStore


def test_a_reader_is_a_separate_read_only_connection(tmp_path) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        store.create_session("s1", source="test")
        store.append_event("s1", "stage", '{"stage": "plan"}')

        reader = store.reader()

        assert reader is not None
        assert reader is not store._conn
        rows = store.get_events("s1")
        assert [row["kind"] for row in rows] == ["stage"]
    finally:
        store.close_readers()
        store.close()


def test_a_reader_is_not_blocked_by_the_writer_lock(tmp_path) -> None:
    """The UI replay must not queue behind an in-flight transcript write."""
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("s1", source="test")
    store.append_event("s1", "stage", '{"stage": "plan"}')

    locked = threading.Event()
    release = threading.Event()

    def hold_the_writer() -> None:
        with store._lock:
            locked.set()
            release.wait(10)

    holder = threading.Thread(target=hold_the_writer, daemon=True)
    holder.start()
    assert locked.wait(5)

    try:
        started = time.monotonic()
        rows = store.get_events("s1")
        elapsed = time.monotonic() - started
    finally:
        release.set()
        holder.join(timeout=5)
        store.close_readers()
        store.close()

    assert [row["kind"] for row in rows] == ["stage"]
    assert elapsed < 1.0, f"the reader waited {elapsed:.2f}s for the writer lock"


def test_an_in_memory_store_falls_back_to_the_writer_connection() -> None:
    store = SessionStore(":memory:")
    try:
        assert store.reader() is None
        store.create_session("s1", source="test")
        store.append_event("s1", "done", "{}")
        assert [row["kind"] for row in store.get_events("s1")] == ["done"]
    finally:
        store.close_readers()
        store.close()


def test_close_readers_is_idempotent(tmp_path) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        assert store.reader() is not None
        store.close_readers()
        store.close_readers()
    finally:
        store.close()


def test_a_read_inside_a_write_transaction_sees_its_own_rows(tmp_path) -> None:
    """A reader sees the last COMMITTED snapshot: inside a transaction that
    would silently hide the row the caller just wrote."""
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        store.create_session("s1", source="test")
        with store.write_transaction():
            store.append_event("s1", "stage", '{"stage": "plan"}')
            rows = store.get_events("s1")
        assert [row["kind"] for row in rows] == ["stage"]
    finally:
        store.close()


def test_a_query_after_close_readers_still_works(tmp_path) -> None:
    """The thread-local cache must not hand out a closed connection."""
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        store.create_session("s1", source="test")
        store.append_event("s1", "done", "{}")
        assert store.reader() is not None

        store.close_readers()

        assert [row["kind"] for row in store.get_events("s1")] == ["done"]
    finally:
        store.close()
