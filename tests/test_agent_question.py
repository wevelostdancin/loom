"""ask_user: a durable HITL question answered once, then the loop continues."""

from __future__ import annotations

from pathlib import Path

from loom.agent.loop import ModelDecision
from loom.agent.transcript import ASSISTANT, TranscriptEntry, TranscriptStore
from tests.test_runner_agent import make_service, seed


def test_ask_user_pauses_and_resumes_with_the_answer(tmp_path: Path, monkeypatch) -> None:
    config, store, service = make_service(tmp_path)
    seed(config, store, tmp_path)
    decisions = iter(
        [
            ModelDecision(
                thought="нужно уточнить образец",
                tool="ask_user",
                arguments={
                    "questions": [
                        {
                            "question": "Какой образец контрольный?",
                            "options": ["S1", "S2"],
                        }
                    ]
                },
                tool_call_id="call_q",
            ),
            ModelDecision(thought="готово", final="принял ответ: S1"),
        ]
    )

    def decide(observations):
        decision = next(decisions)
        if decision.tool and decision.tool_call_id:
            # ChatModelDecider persists the assistant turn; this scripted model
            # does the same so the call has a durable id to answer on resume.
            TranscriptStore(store).append(
                "s1",
                TranscriptEntry(
                    role=ASSISTANT,
                    content=decision.thought,
                    tool_calls=(
                        {
                            "id": decision.tool_call_id,
                            "name": decision.tool,
                            "args": dict(decision.arguments),
                        },
                    ),
                ),
            )
        return decision

    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: decide,
    )
    try:
        service._execute_inner("s1", "start")
        session = store.get_session("s1")
        assert session is not None and session["status"] == "waiting_hitl"
        pending = store.get_pending("s1")
        assert pending is not None and pending["type"] == "agent_question"

        service.approve("s1", "agent_question", {"answers": {"q0": "S1"}})
        service.wait("s1", timeout=5)
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"
    entries = TranscriptStore(store).load("s1")
    answers = [entry.content for entry in entries if entry.role == "tool"]
    assert any("S1" in text and "ask_user" in text for text in answers)


def test_declining_a_question_continues_with_assumptions(tmp_path: Path, monkeypatch) -> None:
    config, store, service = make_service(tmp_path)
    seed(config, store, tmp_path)
    decisions = iter(
        [
            ModelDecision(
                thought="спрошу",
                tool="ask_user",
                arguments={"questions": [{"question": "Какой референс?"}]},
                tool_call_id="call_q2",
            ),
            ModelDecision(thought="продолжаю", final="использовал допущение"),
        ]
    )

    def decide(observations):
        decision = next(decisions)
        if decision.tool and decision.tool_call_id:
            TranscriptStore(store).append(
                "s1",
                TranscriptEntry(
                    role=ASSISTANT,
                    content=decision.thought,
                    tool_calls=(
                        {
                            "id": decision.tool_call_id,
                            "name": decision.tool,
                            "args": dict(decision.arguments),
                        },
                    ),
                ),
            )
        return decision

    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: decide,
    )
    try:
        service._execute_inner("s1", "start")
        service.reject("s1", "agent_question", "нет данных")
        service.wait("s1", timeout=5)
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"
    entries = TranscriptStore(store).load("s1")
    assert any("не ответил" in entry.content for entry in entries if entry.role == "tool")
