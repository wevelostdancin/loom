"""Follow-up conversation route: only a finished agent session accepts a turn.

A live session takes the same message as a queued steer (spec §1.2): it is
delivered as a user turn at the next step boundary of the drive.
"""

from __future__ import annotations

import json
import threading

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.agent.loop import ModelDecision
from loom.agent.transcript import CORPUS_SUMMARY_PREFIX, TranscriptStore
from loom.core.config import LoomConfig
from loom.server.api import create_app


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    return TestClient(create_app(config))


def test_a_pending_session_does_not_accept_a_follow_up(client: TestClient) -> None:
    created = client.post("/sessions", json={"task_text": "привет"})
    assert created.status_code == 201
    session_id = created.json()["session_id"]

    response = client.post(f"/sessions/{session_id}/messages", json={"task_text": "ещё"})

    assert response.status_code == 409
    assert "wait for it to finish" in response.json()["detail"]


def test_an_unknown_session_is_404(client: TestClient) -> None:
    assert client.post("/sessions/nope/messages", json={"task_text": "ещё"}).status_code == 404


def test_a_planned_session_is_not_a_conversation(client: TestClient) -> None:
    store = client.app.state.store
    store.create_session(
        "s1",
        source="test",
        task_text="manifest",
        analysis_yaml=(
            "schema_version: 1\npipeline: rnaseq-de-rice\nsession: s1\n"
            "inputs: {}\nparameters: {}\nfollow_up: null\n"
        ),
        mode="reproduce",
    )
    store.update_status("s1", "done")

    response = client.post("/sessions/s1/messages", json={"task_text": "ещё"})

    assert response.status_code == 409
    assert "planned session" in response.json()["detail"]


def test_a_message_during_the_drive_is_queued_and_delivered_at_the_next_step(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec §1.2: a running session queues the message; the next step reads it."""
    service = client.app.state.service
    store = client.app.state.store
    store.create_session(
        "s2",
        source="test",
        task_text="привет",
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )
    store.update_status("s2", "running")
    entered, release = threading.Event(), threading.Event()
    counter = {"n": 0}

    def decide(observations: list[str]) -> ModelDecision:
        index = counter["n"]
        counter["n"] += 1
        if index == 0:
            entered.set()
            assert release.wait(timeout=10)
            return ModelDecision(
                thought="шаг",
                tool="write_file",
                arguments={"path": "one.txt", "content": "1"},
            )
        return ModelDecision(thought="готово", final="ответ")

    monkeypatch.setattr(service, "_build_decider", lambda session_id, task, registry: decide)
    service._submit("s2", "start")
    assert entered.wait(timeout=10)

    response = client.post("/sessions/s2/messages", json={"task_text": "считай только R1"})

    assert response.status_code == 200
    assert response.json()["status"] == "queued"
    assert store.get_fact("s2", "steer_queue")["messages"] == ["считай только R1"]
    # The operator's own turn is on the journal at once, not only when the
    # drive drains the queue at its next step boundary.
    journal = client.get("/sessions/s2/journal").json()["events"]
    assert [event["payload"]["text"] for event in journal if event["kind"] == "user_message"] == [
        "считай только R1"
    ]
    release.set()
    service.wait("s2", timeout=10)
    assert store.get_session("s2")["status"] == "done"

    entries = TranscriptStore(store).load("s2")
    assert [
        (entry.role, entry.content)
        for entry in entries
        if not entry.content.startswith(CORPUS_SUMMARY_PREFIX)
    ] == [("user", "считай только R1")]
    # §8.4: the close appended what the session attached as the last row.
    assert entries[-1].content.startswith(CORPUS_SUMMARY_PREFIX)
    # The queue drained at the step boundary: nothing waits for the next one.
    assert store.get_fact("s2", "steer_queue")["messages"] == []


def test_steer_publishes_the_operator_message_on_the_journal(client: TestClient) -> None:
    """The composer's steer is a user turn on the stream before the drive reads it."""
    store = client.app.state.store
    store.create_session(
        "s3",
        source="test",
        task_text="привет",
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )
    store.update_status("s3", "running")

    response = client.post("/sessions/s3/steer", json={"text": "считай только R1"})

    assert response.status_code == 200
    journal = client.get("/sessions/s3/journal").json()["events"]
    assert [event["payload"]["text"] for event in journal if event["kind"] == "user_message"] == [
        "считай только R1"
    ]


def test_a_follow_up_turn_publishes_the_operator_message(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The finished-session branch publishes the turn before the drive starts."""
    store = client.app.state.store
    store.create_session(
        "s4",
        source="test",
        task_text="привет",
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )
    store.update_status("s4", "done")
    submitted: list[str] = []

    # The real continue_session runs (it publishes the turn and starts the
    # drive); only the drive submission is stubbed. Publishing in the API after
    # the call raced a fast `done`, so the ordering is what this test pins.
    def submit(session_id: str, mode: str, **kwargs: object) -> None:
        submitted.append(session_id)
        store.append_event(session_id, "done", json.dumps({"status": "done"}))

    monkeypatch.setattr(client.app.state.service, "_submit", submit)

    response = client.post("/sessions/s4/messages", json={"task_text": "ещё"})

    assert response.status_code == 200
    assert submitted == ["s4"]
    journal = client.get("/sessions/s4/journal").json()["events"]
    kinds = [event["kind"] for event in journal]
    assert kinds.index("user_message") < kinds.index("done")
    assert [event["payload"]["text"] for event in journal if event["kind"] == "user_message"] == [
        "ещё"
    ]
    assert store.get_session("s4")["status"] == "running"


def test_queue_message_publishes_the_operator_turn_before_the_append(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drive that drains and finishes in the same instant must not outrun it."""
    store = client.app.state.store
    service = client.app.state.service
    store.create_session(
        "s6",
        source="test",
        task_text="привет",
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )
    store.update_status("s6", "running")
    on_the_stream: list[str] = []
    real_append = store.append_steer_message

    def append(session_id: str, message: str) -> None:
        on_the_stream.extend(
            event.kind
            for event in service.events.replay(session_id)
            if event.kind == "user_message"
        )
        real_append(session_id, message)

    monkeypatch.setattr(store, "append_steer_message", append)

    service.queue_message("s6", "считай только R1")

    # The turn was already on the stream when the queue became drainable.
    assert on_the_stream == ["user_message"]


def test_a_steer_during_the_last_model_call_lands_before_done(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The final drain keeps a message that arrived during the closing call."""
    service = client.app.state.service
    store = client.app.state.store
    store.create_session(
        "s7",
        source="test",
        task_text="привет",
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )
    store.update_status("s7", "running")
    entered, release = threading.Event(), threading.Event()

    def decide(observations: list[str]) -> ModelDecision:
        entered.set()
        assert release.wait(timeout=10)
        return ModelDecision(thought="готово", final="ответ")

    monkeypatch.setattr(service, "_build_decider", lambda session_id, task, registry: decide)
    service._submit("s7", "start")
    assert entered.wait(timeout=10)

    response = client.post("/sessions/s7/steer", json={"text": "и ещё"})

    assert response.status_code == 200
    release.set()
    service.wait("s7", timeout=10)
    assert store.get_session("s7")["status"] == "done"
    journal = client.get("/sessions/s7/journal").json()["events"]
    kinds = [event["kind"] for event in journal]
    assert kinds.index("user_message") < kinds.index("done")
    # The message the model never read is still durable history, not a lost
    # turn, and the queue it was claimed from is empty.
    entries = TranscriptStore(store).load("s7")
    assert any(entry.role == "user" and entry.content == "и ещё" for entry in entries)
    assert store.get_fact("s7", "steer_queue")["messages"] == []
