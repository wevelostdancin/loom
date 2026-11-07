"""Scheduled tasks: durable CRUD and the due tick (Task 6a, spec §2.4).

The scheduler is deliberately mini: one-shot ``at`` and fixed-rate ``every``
rows in the durable store, and one tick the queue worker calls. A tick that
fires creates a session (source="schedule"), enqueues it and pings the Inbox.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from loom.core.config import LoomConfig
from loom.queue.worker import run_once
from loom.server.scheduler import create, run_due
from loom.server.store import SessionStore


def make_store(tmp_path: Path) -> SessionStore:
    return SessionStore(str(tmp_path / "loom.db"))


def test_a_schedule_round_trips_through_the_store(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    row = create(
        store,
        kind="at",
        at="2026-11-08T10:00:00+00:00",
        task_text="проверь данные",
    )

    assert row["kind"] == "at"
    assert row["task_text"] == "проверь данные"
    assert row["next_run_at"] == row["at"]
    assert store.get_schedule(row["id"]) == row
    assert store.list_schedules() == [row]

    assert store.delete_schedule(row["id"]) is True
    assert store.delete_schedule(row["id"]) is False
    assert store.get_schedule(row["id"]) is None
    assert store.list_schedules() == []


def test_create_rejects_bodies_that_do_not_match_their_kind(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    with pytest.raises(ValueError):
        create(store, kind="at", task_text="x")  # no 'at'
    with pytest.raises(ValueError):
        create(store, kind="every", task_text="x")  # no interval
    with pytest.raises(ValueError):
        create(store, kind="every", every_minutes=0, task_text="x")
    with pytest.raises(ValueError):
        create(store, kind="at", at="not-a-date", task_text="x")
    with pytest.raises(ValueError):
        create(store, kind="at", at="2026-11-08T10:00:00+00:00", every_minutes=5, task_text="x")
    with pytest.raises(ValueError):
        create(store, kind="at", at="2026-11-08T10:00:00+00:00", task_text="   ")
    assert store.list_schedules() == []


def test_a_due_schedule_creates_a_session_enqueues_it_and_pings_the_inbox(
    tmp_path: Path,
) -> None:
    """Task 6: a fired schedule becomes a queued session + an Inbox notice."""
    store = make_store(tmp_path)
    row = create(
        store,
        kind="at",
        at="2026-11-08T10:00:00+00:00",
        task_text="прогони qc",
    )

    fired = run_due(store, now=datetime(2026, 11, 8, 10, 0, 1, tzinfo=UTC))

    assert [entry["schedule_id"] for entry in fired] == [row["id"]]
    session = store.get_session(fired[0]["session_id"])
    assert session is not None
    assert session["source"] == "schedule"
    assert session["task_text"] == "прогони qc"
    assert session["status"] == "pending"
    assert [entry["session_id"] for entry in store.list_queue()] == [fired[0]["session_id"]]
    notices = [item for item in store.list_hitl_inbox() if item["pending_type"] == "schedule_fired"]
    assert len(notices) == 1
    assert notices[0]["session_id"] == fired[0]["session_id"]


def test_a_deleted_schedule_does_not_fire(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    kept = create(store, kind="at", at="2026-11-08T10:00:00+00:00", task_text="останься")
    dropped = create(store, kind="at", at="2026-11-08T10:00:00+00:00", task_text="удалён")
    assert store.delete_schedule(dropped["id"]) is True

    fired = run_due(store, now=datetime(2026, 11, 8, 12, 0, 0, tzinfo=UTC))

    assert [entry["schedule_id"] for entry in fired] == [kept["id"]]


def test_an_at_schedule_fires_once(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    create(store, kind="at", at="2026-11-08T10:00:00+00:00", task_text="один раз")

    first = run_due(store, now=datetime(2026, 11, 8, 10, 0, 1, tzinfo=UTC))
    second = run_due(store, now=datetime(2026, 11, 8, 10, 0, 2, tzinfo=UTC))

    assert len(first) == 1
    assert second == []
    assert store.list_schedules() == []  # the one-shot row is consumed


def test_the_queue_worker_tick_fires_due_schedules(tmp_path: Path) -> None:
    """The tick lives in the durable worker: one run_once pass fires what is due."""
    store = make_store(tmp_path)
    config = LoomConfig(db_path=str(tmp_path / "loom.db"), agent_loop=True)
    create(store, kind="at", at="2020-01-01T00:00:00+00:00", task_text="прогони qc")
    started: list[str] = []
    service = SimpleNamespace(
        start_session=lambda session_id: started.append(session_id),
        resume_running_sessions=lambda: [],
    )

    run_once(store, service, config)

    sessions = [row for row in store.list_sessions() if row["source"] == "schedule"]
    assert len(sessions) == 1
    assert started == [sessions[0]["session_id"]]


def test_an_every_schedule_advances_its_next_run(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    row = create(store, kind="every", every_minutes=60, task_text="каждый час")
    moment = datetime.now(UTC) + timedelta(hours=2)

    first = run_due(store, now=moment)

    assert len(first) == 1
    due_again = run_due(store, now=moment)  # the same moment must not re-fire
    assert due_again == []
    advanced = store.get_schedule(row["id"])
    assert advanced is not None
    assert datetime.fromisoformat(advanced["next_run_at"]) > moment


# -- atomic fire (I3) and per-row isolation (M4) -------------------------------


def test_two_concurrent_ticks_fire_a_due_schedule_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I3: the fire is claimed atomically — a crash or a second worker between
    the fire and the reschedule/delete must not create a duplicate session."""
    store = make_store(tmp_path)
    row = create(store, kind="at", at="2026-11-08T10:00:00+00:00", task_text="один раз")
    moment = datetime(2026, 11, 8, 10, 0, 1, tzinfo=UTC)
    # Both ticks read the due row before either one fires it.
    barrier = threading.Barrier(2)
    original = store.list_schedules

    def synced():
        rows = original()
        barrier.wait(timeout=5)
        return rows

    monkeypatch.setattr(store, "list_schedules", synced)
    results: list[list[dict]] = []

    def tick() -> None:
        results.append(run_due(store, now=moment))

    threads = [threading.Thread(target=tick) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    fired = [entry for batch in results for entry in batch]
    assert [entry["schedule_id"] for entry in fired] == [row["id"]]
    sessions = [s for s in store.list_sessions() if s["source"] == "schedule"]
    assert len(sessions) == 1  # one session, not one per tick


def test_a_schedule_deleted_before_the_fire_does_not_fire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I3: a parallel DELETE lands between the tick's read and its fire."""
    store = make_store(tmp_path)
    row = create(store, kind="at", at="2026-11-08T10:00:00+00:00", task_text="исчез")
    original = store.list_schedules

    def listed_then_deleted():
        rows = original()
        for item in rows:
            store.delete_schedule(str(item["id"]))
        return rows

    monkeypatch.setattr(store, "list_schedules", listed_then_deleted)

    fired = run_due(store, now=datetime(2026, 11, 8, 10, 0, 1, tzinfo=UTC))

    assert fired == []  # the claim fails for a deleted row: nothing fires
    assert store.list_sessions() == []
    assert store.get_schedule(row["id"]) is None


def test_one_broken_row_does_not_stop_the_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M4: one row whose fire raises is logged and skipped, the next still runs."""
    store = make_store(tmp_path)
    create(store, kind="at", at="2026-11-08T10:00:00+00:00", task_text="сломан")
    create(store, kind="at", at="2026-11-08T10:00:00+00:00", task_text="жив")
    original = store.create_session

    def broken(session_id, **kwargs):
        if kwargs.get("task_text") == "сломан":
            raise RuntimeError("boom")
        return original(session_id, **kwargs)

    monkeypatch.setattr(store, "create_session", broken)

    fired = run_due(store, now=datetime(2026, 11, 8, 10, 0, 1, tzinfo=UTC))

    sessions = [s for s in store.list_sessions() if s["source"] == "schedule"]
    assert [s["task_text"] for s in sessions] == ["жив"]
    assert len(fired) == 1
