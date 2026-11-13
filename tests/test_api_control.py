"""Flow control of a live agent drive: pause/resume, steer, rewind (§1.2).

The controls only exist while a drive is going: the tests drive real session
threads (the service executor) with a scripted model and hit the HTTP routes.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.agent.loop import ModelDecision
from loom.agent.model import ChatModelDecider
from loom.agent.transcript import CORPUS_SUMMARY_PREFIX, TranscriptStore, validate
from loom.core.config import LoomConfig
from loom.server.api import create_app


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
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
    # The cut happened exactly at the user turn: the synthetic closing summary
    # (§8.4) is not a turn boundary, so the task stays the only real user turn.
    user_turns = [
        entry
        for entry in entries
        if entry.role == "user" and not entry.content.startswith(CORPUS_SUMMARY_PREFIX)
    ]
    assert len(user_turns) == 1
    assert user_turns[0].content.startswith("проанализируй данные")
    assert entries[-2].role == "assistant"
    assert entries[-1].content.startswith(CORPUS_SUMMARY_PREFIX)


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


def test_goal_pause_and_resume_flip_the_phase_and_keep_the_rounds(
    client: TestClient,
) -> None:
    """POST /goal/pause stops the rounds; /goal/resume re-arms the same goal."""
    _seed(client)
    created = client.post("/sessions/s1/goal", json={"objective": "сделай отчёт"}).json()

    paused = client.post("/sessions/s1/goal/pause")

    assert paused.status_code == 200
    assert paused.json()["phase"] == "paused"
    assert paused.json()["rounds"] == created["rounds"]
    assert client.get("/sessions/s1/goal").json()["phase"] == "paused"
    # Pausing a paused goal is a conflict, not a silent second transition.
    assert client.post("/sessions/s1/goal/pause").status_code == 409

    resumed = client.post("/sessions/s1/goal/resume")

    assert resumed.status_code == 200
    assert resumed.json()["phase"] == "active"
    assert resumed.json()["id"] == created["id"]
    assert client.post("/sessions/s1/goal/resume").status_code == 409
    # An unknown session has no goal to pause.
    assert client.post("/sessions/nope/goal/pause").status_code == 404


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


# -- regressions from the server/web code review (2026-11-07) ------------------


def test_pause_refuses_a_session_driven_by_another_process(client: TestClient) -> None:
    """I1: a running session with no local drive is driven elsewhere (or dead);
    pausing it here would flip the status under the real drive's feet."""
    _seed(client)  # status=running, but this process has no future for it

    response = client.post("/sessions/s1/pause")

    assert response.status_code == 409
    assert "another process" in response.json()["detail"]
    assert client.app.state.store.get_session("s1")["status"] == "running"


def test_pause_re_reads_the_status_after_the_flag(client: TestClient, monkeypatch) -> None:
    """M2: a drive that finished while the pause flag was set is reported
    honestly — the answer reflects the durable status, not the stale read."""
    service = client.app.state.service
    store = client.app.state.store
    _seed(client)
    service._futures["s1"] = concurrent.futures.Future()  # a drive in flight
    original = store.get_session
    reads = {"n": 0}

    def staged(session_id: str):
        reads["n"] += 1
        row = original(session_id)
        # First read: running (the drive is going). Second: it finished while
        # the pause flag was being set.
        return row if reads["n"] == 1 else {**row, "status": "done"}

    monkeypatch.setattr(store, "get_session", staged)

    with pytest.raises(ValueError, match="'done'"):
        service.pause_session("s1")

    assert service._pause_requested == set()  # the stale flag is dropped


def test_rewind_does_not_block_the_event_loop(client: TestClient, monkeypatch) -> None:
    """C1: the blocking drive stop must not freeze every other request (SSE)."""
    service = client.app.state.service
    _seed(client)
    release = threading.Event()
    order: list[str] = []

    def blocking_rewind(session_id: str) -> str:
        release.wait(timeout=5)  # the real one blocks in future.result(timeout=30)
        order.append("rewind")
        return "running"

    monkeypatch.setattr(service, "rewind_session", blocking_rewind)

    async def scenario() -> None:
        # ASGITransport's peer is loopback, so the Host must be a loopback
        # name too (a loopback caller is unauthenticated: its origin is what
        # separates the operator's browser from a DNS-rebinding page).
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8000") as ac:

            async def probe() -> None:
                await asyncio.sleep(0.1)
                order.append("probe")  # another session's request got through
                release.set()

            task = asyncio.create_task(probe())
            response = await ac.post("/sessions/s1/rewind")
            assert response.status_code == 200
            await task

    asyncio.run(scenario())

    assert order == ["probe", "rewind"]


def test_steer_queue_clears_only_after_the_batch_reached_the_transcript(
    client: TestClient,
) -> None:
    """C2: a drain is a claim; the clear happens after the messages are
    persisted, so a crash in between re-delivers instead of losing input."""
    service = client.app.state.service
    store = client.app.state.store
    _seed(client)
    service.queue_message("s1", "первое")
    service.queue_message("s1", "второе")

    batch = service._drain_steer("s1")

    # The claim removed nothing: the loop persists each message as it goes.
    assert store.get_fact("s1", "steer_queue")["messages"] == ["первое", "второе"]
    assert list(batch) == ["первое", "второе"]
    # Consumed (persisted) -> and only now is the queue cleared.
    assert store.get_fact("s1", "steer_queue")["messages"] == []


def test_concurrent_queue_and_drain_deliver_every_message_exactly_once(
    client: TestClient, monkeypatch
) -> None:
    """C2 split deploy: the api process queues while the worker drains (two
    processes on one database) — no loss, no duplicates."""
    from loom.server.api import create_app

    _seed(client)
    config = client.app.state.config
    other = TestClient(create_app(config))  # the "other process" on the same DB
    writer = client.app.state.service
    drainer = other.app.state.service
    total = 60
    expected = [f"m{index:03d}" for index in range(total)]
    collected: list[str] = []
    stop = threading.Event()

    def drain() -> None:
        while not stop.is_set() and len(collected) < total:
            batch = drainer._drain_steer("s1")
            for text in batch:
                collected.append(text)  # "persist" before the batch confirms
            if not batch:
                threading.Event().wait(0.001)

    thread = threading.Thread(target=drain)
    thread.start()
    for text in expected:
        writer.queue_message("s1", text)
    thread.join(timeout=20)
    stop.set()

    assert sorted(collected) == expected


def test_goal_driver_fires_inside_the_execution_lease(client: TestClient, monkeypatch) -> None:
    """I2: the round-driver runs at the terminal point, before the lease is
    released (and only for a drive that held it)."""
    service = client.app.state.service
    _seed(client)
    order: list[str] = []
    monkeypatch.setattr(service, "_claim_execution", lambda sid: order.append("claim") or True)
    monkeypatch.setattr(service, "_recover", lambda sid: SimpleNamespace(resumed=True))
    monkeypatch.setattr(
        service,
        "_drive",
        lambda sid, mode, reject_comment=None, approve_content=None: order.append("drive"),
    )
    monkeypatch.setattr(service, "_release_execution", lambda sid: order.append("release"))
    monkeypatch.setattr(service, "_maybe_drive_goal", lambda sid: order.append("goal"))

    service._execute_inner("s1", "start")

    assert order.index("goal") < order.index("release")


def test_sse_stream_ends_on_a_refused_session(client: TestClient, monkeypatch) -> None:
    """M1: refused is terminal — the stream must close instead of idling."""
    _seed(client)
    store = client.app.state.store
    captured: dict = {}

    def fake_stream(session_id, *, after_seq=0, stop=None):
        captured["stop"] = stop
        return iter(())

    monkeypatch.setattr(client.app.state.service.events, "stream", fake_stream)
    store.update_status("s1", "refused")

    response = client.get("/sessions/s1/events")

    assert response.status_code == 200
    assert captured["stop"]() is True
    store.update_status("s1", "done")
    assert captured["stop"]() is True
