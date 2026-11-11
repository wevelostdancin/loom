"""Goals and the round-driver (Task 6a, spec §2.4).

One active goal per session, kept in the goal_state fact; a terminal drive
of a session with an active goal re-submits a continue turn until the goal's
round limit stops the loop.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from loom.agent import goals
from loom.agent.loop import ModelDecision
from loom.agent.transcript import TranscriptStore
from loom.server.store import SessionStore
from tests.test_runner_agent import make_service


def make_goal_store(tmp_path: Path) -> SessionStore:
    return SessionStore(str(tmp_path / "loom.db"))


def test_a_goal_upserts_one_active_objective(tmp_path: Path, monkeypatch) -> None:
    store = make_goal_store(tmp_path)
    monkeypatch.setenv("LOOM_AGENT_GOAL_ROUNDS", "5")

    goal = goals.set_active(store, "s1", "сделай отчёт по данным")

    assert goal["objective"] == "сделай отчёт по данным"
    assert goal["phase"] == "active"
    assert goal["rounds"] == 0
    assert goal["max_rounds"] == 5
    assert goals.get_goal(store, "s1") == goal

    again = goals.set_active(store, "s1", "и ещё сводку")
    assert again["id"] == goal["id"]  # one active goal, upserted
    assert again["objective"] == "и ещё сводку"
    assert again["rounds"] == 0  # no round was spent, so nothing to preserve


def test_rearming_an_active_goal_keeps_its_rounds_and_checkpoints(tmp_path: Path) -> None:
    """A re-arm changes the objective, never the spent budget (spec §2.4)."""
    store = make_goal_store(tmp_path)
    first = goals.set_active(store, "s1", "цель", criteria=["a"], max_rounds=5)
    goals.take_round(store, "s1")
    goals.checkpoint(store, "s1", "первый шаг закрыт")
    goals.take_round(store, "s1")

    again = goals.set_active(store, "s1", "уточнённая цель", criteria=["b"], max_rounds=99)

    assert again["id"] == first["id"]
    assert again["objective"] == "уточнённая цель"
    assert again["criteria"] == ["b"]
    assert again["rounds"] == 2  # the spent rounds survive the re-arm
    assert [entry["note"] for entry in again["checkpoints"]] == ["первый шаг закрыт"]
    assert again["max_rounds"] == 5  # the budget is not re-granted
    assert goals.get_goal(store, "s1") == again


def test_a_blocked_goal_starts_fresh_on_the_next_set(tmp_path: Path) -> None:
    """Only a finished goal is history: the next one gets a new id and budget."""
    store = make_goal_store(tmp_path)
    first = goals.set_active(store, "s1", "старая цель", max_rounds=5)
    goals.take_round(store, "s1")
    goals.checkpoint(store, "s1", "старый шаг")
    goals.block(store, "s1", "нужен человек")

    second = goals.set_active(store, "s1", "новая цель", max_rounds=7)

    assert second["id"] != first["id"]
    assert second["rounds"] == 0
    assert second["max_rounds"] == 7
    assert second["checkpoints"] == []


def test_rounds_default_to_the_env_limit(tmp_path: Path, monkeypatch) -> None:
    store = make_goal_store(tmp_path)
    monkeypatch.delenv("LOOM_AGENT_GOAL_ROUNDS", raising=False)

    goal = goals.set_active(store, "s1", "цель")

    assert goal["max_rounds"] == 32


def test_close_finishes_the_goal_and_the_next_one_is_new(tmp_path: Path) -> None:
    store = make_goal_store(tmp_path)
    first = goals.set_active(store, "s1", "первая")

    closed = goals.close(store, "s1")

    assert closed["phase"] == "complete"
    assert goals.get_goal(store, "s1")["phase"] == "complete"
    second = goals.set_active(store, "s1", "вторая")
    assert second["id"] != first["id"]
    assert second["phase"] == "active"


def test_take_round_claims_one_drive_until_the_limit(tmp_path: Path) -> None:
    store = make_goal_store(tmp_path)
    goals.set_active(store, "s1", "цель", max_rounds=2)

    first = goals.take_round(store, "s1")
    second = goals.take_round(store, "s1")

    assert first is not None and first["rounds"] == 1
    assert second is not None and second["rounds"] == 2
    assert goals.take_round(store, "s1") is None  # the limit stops the loop
    assert goals.drive_message(second) == "Продолжь цель: цель"


def test_take_round_never_continues_a_closed_goal(tmp_path: Path) -> None:
    store = make_goal_store(tmp_path)
    goals.set_active(store, "s1", "цель")
    goals.close(store, "s1")

    assert goals.take_round(store, "s1") is None


def test_an_active_goal_keeps_driving_the_session_until_its_round_limit(
    tmp_path: Path, monkeypatch
) -> None:
    """(а) A terminal drive + an active goal = an automatic continue turn."""
    monkeypatch.setenv("LOOM_AGENT_GOAL_ROUNDS", "2")
    _config, store, service = make_service(tmp_path)
    store.create_session(
        "s1",
        source="test",
        task_text="собери отчёт",
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )
    goals.set_active(store, "s1", "сделай отчёт по данным")
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: (
            lambda observations: ModelDecision(thought="шаг", final="готово")
        ),
    )
    try:
        service._execute_inner("s1", "start")
        deadline = time.time() + 10
        while time.time() < deadline:
            current = goals.get_goal(store, "s1") or {}
            if current.get("rounds") == 2 and not service._futures:
                # A claimed round may still sit between its claim and the
                # continue submit: settle before declaring the chain over.
                time.sleep(0.2)
                if not service._futures:
                    break
            time.sleep(0.02)
    finally:
        service.shutdown()

    assert store.get_session("s1")["status"] == "done"
    assert (goals.get_goal(store, "s1") or {})["rounds"] == 2
    turns = [
        entry.content
        for entry in TranscriptStore(store).load("s1")
        if entry.content.startswith("Продолжь цель:")
    ]
    assert turns == ["Продолжь цель: сделай отчёт по данным"] * 2


def test_a_closed_goal_does_not_continue_the_session(tmp_path: Path, monkeypatch) -> None:
    _config, store, service = make_service(tmp_path)
    store.create_session(
        "s1",
        source="test",
        task_text="собери отчёт",
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )
    goals.set_active(store, "s1", "сделай отчёт")
    goals.close(store, "s1")
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: (
            lambda observations: ModelDecision(thought="шаг", final="готово")
        ),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    assert store.get_session("s1")["status"] == "done"
    entries = TranscriptStore(store).load("s1")
    assert not any(entry.content.startswith("Продолжь цель:") for entry in entries)


def test_concurrent_take_round_claims_never_exceed_the_limit(tmp_path: Path, monkeypatch) -> None:
    """Two drivers must not both claim the same round (atomic claim)."""
    store = make_goal_store(tmp_path)
    goals.set_active(store, "s1", "цель", max_rounds=3)
    # A slow read widens the read-modify-write window: without an atomic
    # claim, every thread reads the same round and overshoots the limit.
    real_get = store.get_fact

    def slow_get(session_id: str, kind: str):
        result = real_get(session_id, kind)
        time.sleep(0.01)
        return result

    monkeypatch.setattr(store, "get_fact", slow_get)
    claims: list[dict] = []
    guard = threading.Lock()
    start = threading.Barrier(8)

    def worker() -> None:
        start.wait()
        claimed = goals.take_round(store, "s1")
        if claimed is not None:
            with guard:
                claims.append(claimed)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(claims) == 3
    assert (goals.get_goal(store, "s1") or {})["rounds"] == 3


def test_pause_and_resume_keep_the_rounds_and_the_checkpoints(tmp_path: Path) -> None:
    """A pause is a stop, not a reset: the budget and the breadcrumbs survive."""
    store = make_goal_store(tmp_path)
    goals.set_active(store, "s1", "цель", max_rounds=5)
    goals.take_round(store, "s1")
    goals.checkpoint(store, "s1", "гипотеза A проверена")

    paused = goals.pause(store, "s1")

    assert paused["phase"] == "paused"
    assert paused["rounds"] == 1
    assert [entry["note"] for entry in paused["checkpoints"]] == ["гипотеза A проверена"]
    assert "paused" in goals.GOAL_PHASES
    # A paused goal claims no round: the driver cannot start another turn.
    assert goals.take_round(store, "s1") is None

    resumed = goals.resume(store, "s1")

    assert resumed["phase"] == "active"
    assert resumed["rounds"] == 1
    assert [entry["note"] for entry in resumed["checkpoints"]] == ["гипотеза A проверена"]
    claimed = goals.take_round(store, "s1")
    assert claimed is not None and claimed["rounds"] == 2


def test_pause_and_resume_refuse_a_phase_that_does_not_allow_them(tmp_path: Path) -> None:
    """Only active pauses and only paused resumes; everything else is a conflict."""
    store = make_goal_store(tmp_path)

    with pytest.raises(ValueError):
        goals.pause(store, "missing")
    with pytest.raises(ValueError):
        goals.resume(store, "missing")

    goals.set_active(store, "s1", "цель")
    goals.pause(store, "s1")
    with pytest.raises(ValueError, match="cannot be paused"):
        goals.pause(store, "s1")

    goals.resume(store, "s1")
    with pytest.raises(ValueError, match="cannot be resumed"):
        goals.resume(store, "s1")

    goals.close(store, "s1")
    with pytest.raises(ValueError, match="cannot be paused"):
        goals.pause(store, "s1")
