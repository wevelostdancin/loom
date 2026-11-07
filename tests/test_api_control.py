"""Flow control of a live agent drive: pause/resume, steer, rewind (§1.2).

The controls only exist while a drive is going: the tests drive real session
threads (the service executor) with a scripted model and hit the HTTP routes.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.agent.loop import ModelDecision
from loom.agent.model import ChatModelDecider
from loom.agent.transcript import TranscriptStore, validate
from loom.core.config import LoomConfig
from loom.server.api import create_app


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    config = LoomConfig(db_path=str(tmp_path / "loom.db"), agent_loop=True)
    return TestClient(create_app(config))


def _seed(client: TestClient) -> None:
    client.app.state.store.create_session(
        "s1",
        source="test",
        task_text="проанализируй данные",
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )
    # The queue worker claims a pending session before dispatching it.
    client.app.state.store.update_status("s1", "running")


class _ScriptedModel:
    """The bind_tools/invoke surface of a chat model with scripted replies."""

    def __init__(self, replies: list[SimpleNamespace]) -> None:
        self._replies = list(replies)

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        return self._replies.pop(0)


def _reply(content: str = "", tool_calls: list[dict] | None = None) -> SimpleNamespace:
    return SimpleNamespace(content=content, tool_calls=tool_calls or [], usage_metadata=None)


def _blocking(
    decisions: list[ModelDecision], hold_at: int, entered: threading.Event, release: threading.Event
):
    """A scripted decider that blocks at one call until the test releases it."""
    counter = {"n": 0}

    def decide(observations: list[str]) -> ModelDecision:
        index = counter["n"]
        counter["n"] += 1
        if index == hold_at:
            entered.set()
            assert release.wait(timeout=10)
        return decisions[min(index, len(decisions) - 1)]

    return decide


def test_pause_stops_after_the_current_step_and_resume_continues_the_counters(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec §1.2: pause is a soft stop at the step boundary; the state is kept."""
    service = client.app.state.service
    store = client.app.state.store
    _seed(client)
    entered, release = threading.Event(), threading.Event()
    decide = _blocking(
        [
            ModelDecision(
                thought="шаг",
                tool="write_file",
                arguments={"path": "one.txt", "content": "1"},
            ),
            ModelDecision(thought="готово", final="ответ готов"),
        ],
        hold_at=0,
        entered=entered,
        release=release,
    )
    monkeypatch.setattr(service, "_build_decider", lambda session_id, task, registry: decide)
    service._submit("s1", "start")
    assert entered.wait(timeout=10)

    response = client.post("/sessions/s1/pause")

    assert response.status_code == 200
    assert response.json()["status"] == "pausing"
    release.set()
    service.wait("s1", timeout=10)
    session = store.get_session("s1")
    assert session is not None and session["status"] == "paused"
    # The current step completed and only then the drive stopped.
    assert store.get_fact("s1", "agent_state")["state"]["steps"] == 1

    response = client.post("/sessions/s1/resume")

    assert response.status_code == 200
    service.wait("s1", timeout=10)
    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"
    # The step counter continued from the kept LoopState, it did not restart.
    assert store.get_fact("s1", "results_digest")["steps"] == 2


def test_steer_lands_as_a_user_turn_before_the_next_model_call(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec §1.2: a queued steer is a user turn at the boundary, history paired."""
    service = client.app.state.service
    store = client.app.state.store
    _seed(client)
    entered, release = threading.Event(), threading.Event()
    model = _ScriptedModel(
        [
            _reply(
                "",
                [{"name": "write_file", "args": {"path": "a.txt", "content": "x"}, "id": "call_1"}],
            ),
            _reply("готово с учётом уточнения"),
        ]
    )
    snapshots: list[list[tuple[str, str]]] = []

    def build(session_id, task, registry):
        transcript, sink = service._transcripts.get(session_id, ((), None))
        decide = ChatModelDecider(
            model,
            task=task,
            tools=registry.specs(),
            transcript=transcript,
            on_message=sink,
        ).decide
        counter = {"n": 0}

        def wrapped(observations: list[str]) -> ModelDecision:
            index = counter["n"]
            counter["n"] += 1
            snapshots.append(
                [(entry.role, entry.content) for entry in TranscriptStore(store).load("s1")]
            )
            if index == 0:
                entered.set()
                assert release.wait(timeout=10)
            return decide(observations)

        return wrapped

    monkeypatch.setattr(service, "_build_decider", build)
    service._submit("s1", "start")
    assert entered.wait(timeout=10)

    response = client.post("/sessions/s1/steer", json={"text": "считай только образец S1"})

    assert response.status_code == 200
    assert response.json() == {"queued": True}
    release.set()
    service.wait("s1", timeout=10)
    assert store.get_session("s1")["status"] == "done"

    entries = TranscriptStore(store).load("s1")
    validate(entries)  # the history stays provider-valid (paired turns)
    steer_turns = [entry for entry in entries if entry.content == "считай только образец S1"]
    assert [entry.role for entry in steer_turns] == ["user"]
    # Before the second model call the correction was already durable history.
    assert any(role == "user" and text == "считай только образец S1" for role, text in snapshots[1])
    assert not any(
        role == "user" and text == "считай только образец S1" for role, text in snapshots[0]
    )
    # It sits between the two assistant turns: the model reads it as the next turn.
    steer_seq = steer_turns[0].seq
    assert any(entry.role == "assistant" and entry.seq < steer_seq for entry in entries)
    assert any(entry.role == "assistant" and entry.seq > steer_seq for entry in entries)


def test_rewind_cuts_the_transcript_to_the_user_turn_and_re_drives(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec §1.2: rewind drops the last turn and the drive re-runs it."""
    service = client.app.state.service
    store = client.app.state.store
    _seed(client)
    models = [
        _ScriptedModel(
            [
                _reply(
                    "",
                    [
                        {
                            "name": "write_file",
                            "args": {"path": "a.txt", "content": "x"},
                            "id": "call_1",
                        }
                    ],
                ),
                _reply("первый ответ"),
            ]
        ),
        _ScriptedModel([_reply("второй ответ")]),
    ]

    def build(session_id, task, registry):
        model = models.pop(0)
        transcript, sink = service._transcripts.get(session_id, ((), None))
        return ChatModelDecider(
            model,
            task=task,
            tools=registry.specs(),
            transcript=transcript,
            on_message=sink,
        ).decide

    monkeypatch.setattr(service, "_build_decider", build)
    service._submit("s1", "start")
    service.wait("s1", timeout=10)
    assert store.get_session("s1")["status"] == "done"

    response = client.post("/sessions/s1/rewind")

    assert response.status_code == 200
    assert response.json() == {"status": "running"}
    service.wait("s1", timeout=10)
    assert store.get_session("s1")["status"] == "done"

    entries = TranscriptStore(store).load("s1")
    validate(entries)
    contents = [entry.content for entry in entries]
    assert "первый ответ" not in contents  # the rewound turn is gone
    assert "второй ответ" in contents
    # The cut happened exactly at the user turn: it is still the only user row.
    user_turns = [entry for entry in entries if entry.role == "user"]
    assert len(user_turns) == 1
    assert user_turns[0].content.startswith("проанализируй данные")
    assert entries[-1].role == "assistant"


def test_flow_control_only_applies_to_a_drive_that_exists(client: TestClient) -> None:
    """The controls do not exist where there is nothing to control (DSH)."""
    _seed(client)
    client.app.state.store.update_status("s1", "done")

    # A finished session: no pause/resume/steer (a follow-up is the route).
    assert client.post("/sessions/s1/pause").status_code == 409
    assert client.post("/sessions/s1/resume").status_code == 409
    assert client.post("/sessions/s1/steer", json={"text": "привет"}).status_code == 409

    client.app.state.store.create_session(
        "s2", source="test", task_text="x", mode="explore", runtime="agent"
    )
    # A session that never started has nothing to rewind or steer.
    assert client.post("/sessions/s2/rewind").status_code == 409
    assert client.post("/sessions/s2/steer", json={"text": ""}).status_code == 409
    assert client.post("/sessions/s2/pause").status_code == 409

    client.app.state.store.update_status("s2", "cancelled")
    assert client.post("/sessions/s2/rewind").status_code == 409
    assert client.post("/sessions/nope/pause").status_code == 404


# -- goals / todos / schedules (Task 6a, spec §2.4) ---------------------------


def test_goal_endpoints_upsert_read_and_close(client: TestClient) -> None:
    """POST/GET /goal and /goal/close: one active goal per session."""
    _seed(client)
    assert client.get("/sessions/s1/goal").json() is None

    created = client.post("/sessions/s1/goal", json={"objective": "сделай отчёт"})

    assert created.status_code == 200
    goal = created.json()
    assert goal["objective"] == "сделай отчёт"
    assert goal["phase"] == "active"
    assert goal["rounds"] == 0
    assert goal["max_rounds"] == 32
    assert client.get("/sessions/s1/goal").json() == goal

    closed = client.post("/sessions/s1/goal/close")

    assert closed.json() == {"phase": "complete"}
    assert client.get("/sessions/s1/goal").json()["phase"] == "complete"
    # An unknown session has no goal and cannot get one.
    assert client.get("/sessions/nope/goal").status_code == 404


def test_todos_written_by_the_agent_are_readable_through_the_api(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(б) todo_write writes the fact; GET /sessions/{id}/todos reads it."""
    service = client.app.state.service
    _seed(client)
    decisions = iter(
        [
            ModelDecision(
                thought="запишу план",
                tool="todo_write",
                arguments={
                    "items": [
                        {"text": "сделать X", "status": "pending"},
                        {"text": "сделать Y", "status": "done"},
                    ]
                },
            ),
            ModelDecision(thought="готово", final="задачи записаны"),
        ]
    )
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: lambda observations: next(decisions),
    )
    service._submit("s1", "start")
    service.wait("s1", timeout=10)

    response = client.get("/sessions/s1/todos")

    assert response.status_code == 200
    assert response.json() == {
        "items": [
            {"text": "сделать X", "status": "pending"},
            {"text": "сделать Y", "status": "done"},
        ]
    }


def test_schedule_endpoints_create_list_and_delete(client: TestClient) -> None:
    created = client.post(
        "/schedules",
        json={"kind": "at", "at": "2026-11-08T10:00:00+00:00", "task_text": "прогони qc"},
    )

    assert created.status_code == 201
    row = created.json()
    assert row["kind"] == "at"
    assert row["next_run_at"] == "2026-11-08T10:00:00+00:00"
    assert client.get("/schedules").json() == {"items": [row]}

    deleted = client.delete(f"/schedules/{row['id']}")

    assert deleted.status_code == 200
    assert deleted.json() == {"ok": True}
    assert client.get("/schedules").json() == {"items": []}
    assert client.delete(f"/schedules/{row['id']}").status_code == 404
    # Bodies that do not match their kind are refused.
    assert client.post("/schedules", json={"kind": "at", "task_text": "x"}).status_code == 422
    assert (
        client.post(
            "/schedules", json={"kind": "every", "every_minutes": 30, "task_text": "x"}
        ).status_code
        == 201
    )
