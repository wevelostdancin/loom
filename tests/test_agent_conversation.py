"""A finished agent session continues as one dialogue, not a new session."""

from __future__ import annotations

from pathlib import Path

from loom.agent.loop import ModelDecision
from loom.agent.transcript import TranscriptStore
from tests.test_runner_agent import make_service


def test_a_follow_up_appends_a_user_turn_to_the_same_transcript(
    tmp_path: Path, monkeypatch
) -> None:
    _config, store, service = make_service(tmp_path)
    store.create_session(
        "s1",
        source="test",
        task_text="привет",
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )
    finals = iter(["привет!", "умею читать данные и базы"])
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: (
            lambda observations: ModelDecision(thought="ответ", final=next(finals))
        ),
    )
    try:
        service._execute_inner("s1", "start")
        assert store.get_session("s1")["status"] == "done"
        service.continue_session("s1", "что ты умеешь?")
        service.wait("s1", timeout=5)
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"
    entries = TranscriptStore(store).load("s1")
    assert any(entry.role == "user" and entry.content == "что ты умеешь?" for entry in entries)
    assert store.get_fact("s1", "results_digest")["final"] == "умею читать данные и базы"


def test_a_follow_up_is_refused_while_the_session_is_running(tmp_path: Path) -> None:
    _config, store, service = make_service(tmp_path)
    store.create_session(
        "s1",
        source="test",
        task_text="привет",
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )
    try:
        service.continue_session("s1", "ещё")
    except ValueError as exc:
        assert "wait for it to finish" in str(exc)
    else:  # pragma: no cover - the assertion is the contract
        raise AssertionError("a pending session must not accept a follow-up")
    finally:
        service.shutdown()
