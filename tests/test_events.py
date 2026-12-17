"""Tests for WP3 SSE streaming: trace polling, events table, hybrid bus (§8)."""

from __future__ import annotations

import json
import queue
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

import loom.server.api as api_module
from loom.events import Event, EventBus, format_sse
from loom.queue.worker import run_once
from loom.runner.stream import TraceEvent, read_trace, tail_trace
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService
from loom.store import SessionStore
from tests.conftest import FakeLLM
from tests.support.fake_step_runner import FakeStepRunner, graph_config, make_data_dir

# --- fixtures -----------------------------------------------------------------

#: Nextflow trace header (nf-core style, peak_rss_mib spelling).
HEADER = "task_id\tprocess\ttag\tstatus\t%cpu\tpeak_rss_mib\ttime\n"
ROW_FASTQC = "1\tFASTQC\tsample_R1\tCOMPLETED\t250.0%\t512.5 MB\t12s\n"
ROW_STAR = "2\tSTAR\tsample\tCACHED\t-\t1.2 GB\t1m 30s\n"


@pytest.fixture()
def store(tmp_path) -> Iterator[SessionStore]:
    s = SessionStore(str(tmp_path / "loom.db"))
    yield s
    s.close()


# --- tail_trace (loom/runner/stream.py) ----------------------------------------


def test_tail_trace_yields_deltas(tmp_path: Path) -> None:
    """New rows appended between polls are yielded exactly once each (§8)."""
    trace = tmp_path / "trace.txt"
    trace.write_text(HEADER + ROW_FASTQC, encoding="utf-8")
    events: list[TraceEvent] = []

    def stop() -> bool:
        return len(events) >= 2

    gen = tail_trace(trace, stop, interval_s=0.02)
    first = next(gen)
    events.append(first)
    assert first.process == "FASTQC"
    assert first.status == "COMPLETED"
    assert first.percent_cpu == 250.0
    assert first.peak_rss == 512.5
    assert first.elapsed == "12s"
    assert first.raw == ROW_FASTQC.rstrip("\n")

    # Delta: append a second row after the first poll.
    with trace.open("a", encoding="utf-8") as handle:
        handle.write(ROW_STAR)
    second = next(gen)
    events.append(second)
    assert second.process == "STAR"
    assert second.status == "CACHED"
    assert second.percent_cpu is None  # '-' cell
    assert second.peak_rss == pytest.approx(1228.8)  # 1.2 GB → MiB (§8)
    gen.close()


def test_tail_trace_partial_line(tmp_path: Path) -> None:
    """A row written without its trailing newline is held until complete (§8)."""
    trace = tmp_path / "trace.txt"
    trace.write_text(HEADER + ROW_FASTQC + "2\tSTAR\tsample\tCACH", encoding="utf-8")
    events: list[TraceEvent] = []

    def stop() -> bool:
        return len(events) >= 2

    gen = tail_trace(trace, stop, interval_s=0.02)
    first = next(gen)
    events.append(first)
    assert first.process == "FASTQC"  # partial row not emitted

    with trace.open("a", encoding="utf-8") as handle:
        handle.write("ED\t90.0%\t100.0\t5s\n")  # complete the partial row
    second = next(gen)
    events.append(second)
    assert second.process == "STAR"
    assert second.status == "CACHED"
    gen.close()


def test_tail_trace_missing_file(tmp_path: Path) -> None:
    """No trace file yet (Nextflow creates it lazily) — polling, not an error (§8)."""
    missing = tmp_path / "absent" / "trace.txt"
    polls = {"n": 0}

    def stop() -> bool:
        polls["n"] += 1
        return polls["n"] > 3

    assert list(tail_trace(missing, stop, interval_s=0.01)) == []


def test_tail_trace_stops_on_condition(tmp_path: Path) -> None:
    """stop() ends polling (run finished/cancelled) without emitting junk (§8)."""
    trace = tmp_path / "trace.txt"
    trace.write_text(HEADER + ROW_FASTQC, encoding="utf-8")
    gen = tail_trace(trace, lambda: True, interval_s=0.01)
    assert list(gen) == []


def test_tail_trace_current_header(tmp_path: Path) -> None:
    """Current Nextflow spells the process and elapsed columns ``name``/``duration``."""
    trace = tmp_path / "trace.txt"
    header = "task_id\thash\tnative_id\tname\tstatus\texit\tduration\t%cpu\tpeak_rss\n"
    row = "1\tb2/854894\t307\tTRIM\tCOMPLETED\t0\t263ms\t104.3%\t12.7 MB\n"
    trace.write_text(header + row, encoding="utf-8")

    event = read_trace(trace)[0]

    assert event.process == "TRIM"
    assert event.elapsed == "263ms"
    assert event.percent_cpu == 104.3
    assert event.peak_rss == 12.7


def test_tail_trace_legacy_header(tmp_path: Path) -> None:
    """Older Nextflow header (``peak_rss`` instead of ``peak_rss_mib``) parses."""
    trace = tmp_path / "trace.txt"
    legacy = "task_id\tprocess\ttag\tstatus\t%cpu\tpeak_rss\ttime\n"
    trace.write_text(legacy + ROW_FASTQC, encoding="utf-8")
    events: list[TraceEvent] = []

    def stop() -> bool:
        return len(events) >= 1

    event = next(iter(tail_trace(trace, stop, interval_s=0.01)))
    assert event.process == "FASTQC"
    assert event.peak_rss == 512.5


# --- store events table (WP3, §8) ----------------------------------------------


def test_append_event_monotonic_seq(store: SessionStore) -> None:
    store.create_session("s1", source="interactive")
    assert store.append_event("s1", "stage", '{"node": "plan"}') == 1
    assert store.append_event("s1", "done", '{"status": "done"}') == 2
    # Per-session counters are independent.
    store.create_session("s2", source="interactive")
    assert store.append_event("s2", "stage", "{}") == 1


def test_get_events_after_seq(store: SessionStore) -> None:
    store.create_session("s1", source="interactive")
    for kind in ("stage", "agent_step", "pipeline_progress", "done"):
        store.append_event("s1", kind, "{}")
    events = store.get_events("s1")
    assert [e["seq"] for e in events] == [1, 2, 3, 4]
    assert [e["kind"] for e in events] == ["stage", "agent_step", "pipeline_progress", "done"]
    # Last-Event-ID replay cursor (§8).
    tail = store.get_events("s1", after_seq=2)
    assert [e["seq"] for e in tail] == [3, 4]
    assert store.get_events("s1", after_seq=99) == []


def test_events_survive_restart(tmp_path: Path) -> None:
    """A new store on the same sqlite file serves the full history (§8, §13.1)."""
    db_path = str(tmp_path / "loom.db")
    first = SessionStore(db_path)
    first.create_session("s1", source="interactive")
    first.append_event("s1", "stage", '{"node": "plan"}')
    first.append_event("s1", "done", '{"status": "done"}')
    first.close()

    second = SessionStore(db_path)
    try:
        events = second.get_events("s1")
        assert [e["kind"] for e in events] == ["stage", "done"]
        # seq continues monotonically after the restart.
        assert second.append_event("s1", "stage", "{}") == 3
    finally:
        second.close()


# --- EventBus (hybrid bus, WP3 §8) ----------------------------------------------


def test_eventbus_publish_and_replay(store: SessionStore) -> None:
    bus = EventBus(store)
    event = bus.publish("s1", "stage", {"node": "plan"})
    assert event.seq == 1
    bus.publish("s1", "done", {"status": "done"})
    replay = bus.replay("s1")
    assert [e.kind for e in replay] == ["stage", "done"]
    assert replay[0].payload == {"node": "plan"}
    assert [e.seq for e in bus.replay("s1", after_seq=1)] == [2]


def test_eventbus_contiguous_tail_is_not_truncated(store: SessionStore) -> None:
    """An empty (or short) tail behind a contiguous cursor is silence, not a gap."""
    bus = EventBus(store)
    for kind in ("stage", "agent_step", "done"):
        bus.publish("s1", kind, {})

    tail = bus.replay("s1", after_seq=2)
    assert [e.seq for e in tail] == [3]
    assert tail.truncated is False
    assert tail.earliest_seq == 1
    assert tail.epoch == bus.epoch

    silent = bus.replay("s1", after_seq=3)
    assert list(silent) == []
    assert silent.truncated is False


def test_eventbus_cursor_before_earliest_is_truncated(store: SessionStore) -> None:
    """A cursor whose next seq is gone reports a gap the client can act on."""
    bus = EventBus(store)
    for kind in ("stage", "agent_step", "done"):
        bus.publish("s1", kind, {})
    # Evict the first two events (retention / ring pressure).
    store._conn.execute("DELETE FROM events WHERE session_id = 's1' AND seq < 3")
    store._conn.commit()

    page = bus.replay("s1", after_seq=1)
    assert page.truncated is True
    assert page.earliest_seq == 3
    assert [e.seq for e in page] == [3]

    # A full replay (after=0) keeps the existing behaviour: no gap reported.
    full = bus.replay("s1")
    assert full.truncated is False
    assert full.earliest_seq == 3


def test_eventbus_live_subscription(store: SessionStore) -> None:
    bus = EventBus(store)
    q = bus.subscribe("s1")
    bus.publish("s1", "stage", {"node": "plan"})
    event = q.get(timeout=1.0)
    assert event.kind == "stage"
    bus.unsubscribe("s1", q)
    bus.publish("s1", "done", {})
    with pytest.raises(queue.Empty):
        q.get(timeout=0.05)


def test_publish_ephemeral_never_writes_the_store(store: SessionStore) -> None:
    """R2-A1: a live chunk is delivered, not journaled, and reuses the durable tail."""
    bus = EventBus(store)
    bus.publish("s1", "stage", {"node": "plan"})

    event = bus.publish_ephemeral("s1", "answer_delta", {"text_delta": "ток"})

    assert event.ephemeral is True
    # No seq of its own: the SSE id is the last durable seq, so a reload cursor
    # can never move past an event the store cannot replay.
    assert event.seq == 1
    assert store.max_event_seq("s1") == 1
    assert [row["kind"] for row in store.get_events("s1")] == ["stage"]
    assert [replayed.kind for replayed in bus.replay("s1")] == ["stage"]


def test_publish_ephemeral_reaches_live_subscribers(store: SessionStore) -> None:
    """The chunk still lands in the live queue: the stream renders it as it arrives."""
    bus = EventBus(store)
    live = bus.subscribe("s1")

    sent = bus.publish_ephemeral("s1", "answer_delta", {"text_delta": "ток"})

    assert live.get(timeout=1.0) is sent


def test_ephemeral_frames_are_not_dropped_by_the_replay_cursor(store: SessionStore) -> None:
    """A chunk shares the last durable seq; a naive seq>cursor check would drop it."""
    bus = EventBus(store)
    bus.publish("s1", "stage", {"node": "plan"})

    collected: list[Event] = []
    done = threading.Event()

    def consume() -> None:
        for event in bus.stream("s1", after_seq=0, stop=done.is_set):
            if event is not None:
                collected.append(event)
            if len(collected) >= 3:
                done.set()

    thread = threading.Thread(target=consume, daemon=True)
    thread.start()
    time.sleep(0.1)  # let the subscriber attach before publishing live
    bus.publish_ephemeral("s1", "answer_delta", {"text_delta": "ток"})
    bus.publish("s1", "done", {"status": "done"})
    thread.join(timeout=5.0)

    assert [event.kind for event in collected] == ["stage", "answer_delta", "done"]
    assert collected[1].ephemeral is True
    # The chunk did not advance the replay cursor: the durable tail is still "done".
    assert [event.kind for event in bus.replay("s1", after_seq=1)] == ["done"]


def test_an_ephemeral_frame_keeps_the_sse_shape(store: SessionStore) -> None:
    """The client parses one frame format: an ephemeral chunk is not a new contract."""
    bus = EventBus(store)

    frame = format_sse(bus.publish_ephemeral("s1", "answer_delta", {"text_delta": "ток"}))

    assert frame.startswith("id: 0\n")
    assert "event: answer_delta\n" in frame
    assert 'data: {"text_delta": "ток"}\n\n' in frame


def test_eventbus_stream_replay_then_live(store: SessionStore) -> None:
    bus = EventBus(store)
    bus.publish("s1", "stage", {"node": "plan"})
    bus.publish("s1", "agent_step", {"node": "generate"})

    collected: list[object] = []
    done = threading.Event()

    def consume() -> None:
        for event in bus.stream("s1", after_seq=0, stop=done.is_set):
            collected.append(event)
            if len(collected) >= 3:
                done.set()

    thread = threading.Thread(target=consume, daemon=True)
    thread.start()
    time.sleep(0.1)  # let the subscriber attach before publishing live
    bus.publish("s1", "done", {"status": "done"})
    thread.join(timeout=5.0)
    kinds = [getattr(e, "kind", None) for e in collected]
    assert kinds == ["stage", "agent_step", "done"]


def test_eventbus_stream_poll_fallback(store: SessionStore) -> None:
    """Without a live queue the stream still sees events via store polling (§8)."""
    bus = EventBus(store)
    collected: list[object] = []
    done = threading.Event()

    def consume() -> None:
        for event in bus.stream("s1", after_seq=0, stop=done.is_set, live=False):
            collected.append(event)
            if len(collected) >= 1:
                done.set()

    thread = threading.Thread(target=consume, daemon=True)
    thread.start()
    time.sleep(0.1)
    bus.publish("s1", "stage", {"node": "plan"})  # no subscribers attached
    thread.join(timeout=5.0)
    kinds = [getattr(e, "kind", None) for e in collected]
    assert kinds == ["stage"]


def test_eventbus_stream_polls_a_burst_in_one_page(store: SessionStore) -> None:
    """A burst from another process is delivered as one page, not one poll each.

    The split api/worker deployment publishes into the store, not into this
    process's queue. Returning a single event per poll re-read and re-parsed
    the same tail every time (2 events/s at the 0.5 s poll interval).
    """
    bus = EventBus(store)
    collected: list[object] = []
    done = threading.Event()

    def consume() -> None:
        for event in bus.stream("s1", after_seq=0, stop=done.is_set, live=False):
            if event is None:
                continue
            collected.append(event)
            if len(collected) >= 20:
                done.set()

    thread = threading.Thread(target=consume, daemon=True)
    thread.start()
    time.sleep(0.1)  # let the consumer attach and start polling
    for index in range(20):
        bus.publish("s1", "stage", {"i": index})
    started = time.monotonic()
    thread.join(timeout=5.0)
    elapsed = time.monotonic() - started

    assert [getattr(event, "seq", None) for event in collected] == list(range(1, 21))
    assert elapsed < 2.0, f"20 stored events took {elapsed:.1f}s"


def test_eventbus_stream_skips_already_delivered_live_event(store: SessionStore) -> None:
    """T10.7: a live-queue event already covered by the replay is not re-delivered."""
    bus = EventBus(store)
    first = bus.publish("s1", "stage", {"node": "plan"})

    collected: list[object] = []
    done = threading.Event()

    def consume() -> None:
        for event in bus.stream("s1", after_seq=0, stop=done.is_set):
            collected.append(event)
            if len(collected) >= 2:
                done.set()

    thread = threading.Thread(target=consume, daemon=True)
    thread.start()
    # Wait until the consumer finished the replay and attached its live queue.
    queues: list[queue.Queue] = []
    deadline = time.time() + 5.0
    while time.time() < deadline:
        with bus._lock:
            queues = list(bus._subscribers.get("s1", ()))
        if queues:
            break
        time.sleep(0.01)
    assert len(queues) == 1
    # Simulate the duplicate (T10.7): the already-replayed event lands in the
    # consumer's live queue once more — it must be dropped, not re-delivered.
    queues[0].put(first)
    bus.publish("s1", "done", {"status": "done"})
    thread.join(timeout=5.0)
    kinds = [getattr(e, "kind", None) for e in collected]
    assert kinds == ["stage", "done"]


def test_eventbus_stream_announces_a_replay_gap_once(store: SessionStore) -> None:
    """A cursor behind the store gets one synthetic replay_gap, then live events."""
    bus = EventBus(store)
    for kind in ("stage", "agent_step", "done"):
        bus.publish("s1", kind, {})
    store._conn.execute("DELETE FROM events WHERE session_id = 's1' AND seq < 3")
    store._conn.commit()

    collected: list[Event] = []
    done = threading.Event()

    def consume() -> None:
        for event in bus.stream("s1", after_seq=1, stop=done.is_set):
            if event is not None:
                collected.append(event)
                if event.kind == "done":
                    done.set()

    thread = threading.Thread(target=consume, daemon=True)
    thread.start()
    thread.join(timeout=5.0)

    assert [e.kind for e in collected] == ["replay_gap", "done"]
    assert collected[0].payload == {"from_seq": 1, "earliest_seq": 3, "epoch": bus.epoch}
    # The synthetic marker carries the client's own cursor: it never claims a
    # stored seq the client has not seen.
    assert collected[0].seq == 1
    assert collected[1].seq == 3


def test_eventbus_fresh_subscriber_gets_every_event_in_order(store: SessionStore) -> None:
    """A fresh subscriber replays the whole journal in ascending seq order."""
    bus = EventBus(store)
    for index in range(5):
        bus.publish("s1", "stage", {"index": index})

    seen: list[Event] = []

    def stop() -> bool:
        return len(seen) >= 5

    for event in bus.stream("s1", stop=stop, live=False):
        if event is not None:
            seen.append(event)

    assert [e.seq for e in seen] == [1, 2, 3, 4, 5]
    assert [e.payload["index"] for e in seen] == [0, 1, 2, 3, 4]
    assert all(e.kind == "stage" for e in seen)


def test_format_sse_chunk() -> None:
    bus = EventBus(SessionStore(":memory:"))
    event = bus.publish("s1", "stage", {"node": "plan"})
    chunk = format_sse(event, epoch="epoch-1")
    assert chunk.startswith(f"id: {event.seq}\n")
    assert "event: stage\n" in chunk
    assert "epoch: epoch-1\n" in chunk
    assert f"data: {json.dumps({'node': 'plan'})}\n\n" in chunk
    # Without an epoch the frame keeps the historical shape (no field).
    assert "epoch:" not in format_sse(event)


# --- SSE endpoint integration (api.py + runner_service, WP3 §8) ------------------


def make_tracing_runner(store: SessionStore) -> FakeStepRunner:
    """Fake StepRunner that writes a trace file and waits for its progress event.

    Waiting for the published event (instead of sleeping a guessed delay)
    keeps the SSE progress test deterministic on a loaded CI runner.
    """

    def write_trace(step, work_dir: Path) -> None:
        (work_dir / "trace.txt").write_text(HEADER + ROW_FASTQC, encoding="utf-8")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            # The StepRunner protocol does not carry the session id; this store
            # belongs to one test, so any session's progress event is the one
            # the tail poller just published.
            if any(
                "pipeline_progress"
                in [row["kind"] for row in store.get_events(session["session_id"])]
                for session in store.list_sessions()
            ):
                break
            time.sleep(0.01)

    return FakeStepRunner(on_run=write_trace, trace=True)


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:
    """App client wired with a fake LLM, a trace-writing fake runner and a tmp db."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    make_data_dir(tmp_path)
    config = graph_config(tmp_path)
    app = create_app(config)
    app.state.service = SessionRunnerService(
        app.state.store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>ok</solution>")]),
        step_runner=make_tracing_runner(app.state.store),
        trace_interval_s=0.05,
    )
    return TestClient(app)


def _wait_status(store: SessionStore, session_id: str, status: str, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        session = store.get_session(session_id)
        if session is not None and session["status"] == status:
            return
        time.sleep(0.05)
    raise AssertionError(f"status did not reach {status!r}")


def _dispatch(client: TestClient) -> None:
    """Run one queue-dispatch cycle (T5.1: tasks are dispatched by the worker)."""
    assert run_once(client.app.state.store, client.app.state.service, client.app.state.config)


def _parse_sse(text: str) -> list[dict]:
    """Parse an SSE body into {id, event, data} chunks (§8 format).

    The stream opens with a `retry:` hint (browser reconnect interval) and may
    carry `: keep-alive` comments; neither is an event, so both are skipped.
    """
    chunks: list[dict] = []
    for block in text.split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        fields = dict(
            line.split(": ", 1) for line in block.split("\n") if not line.startswith("retry:")
        )
        if not {"id", "event", "data"} <= fields.keys():
            continue
        chunks.append(
            {
                "id": int(fields["id"]),
                "event": fields["event"],
                "epoch": fields.get("epoch"),
                "data": json.loads(fields["data"]),
            }
        )
    return chunks


def test_sse_events_endpoint_full_run(client: TestClient, tmp_path) -> None:
    """The stream carries stage/agent_step/pipeline_progress/done for a run (§8)."""
    created = client.post("/sessions", json={"task_text": "DE analysis of rice RNA-seq"})
    session_id = created.json()["session_id"]
    client.post(
        f"/sessions/{session_id}/task",
        json={"analysis_yaml": _ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
    )
    _dispatch(client)
    _wait_status(client.app.state.store, session_id, "done")

    response = client.get(f"/sessions/{session_id}/events")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-store"
    assert response.text.startswith("retry: 3000\n\n")
    chunks = _parse_sse(response.text)
    kinds = [c["event"] for c in chunks]
    assert "stage" in kinds
    # A verified reproduce run goes straight to interpret; agent_step belongs
    # to the agent loop / healing path and is covered by the agent tests.
    assert "pipeline_progress" in kinds  # from the background tail_trace
    assert "done" in kinds
    # Monotonic ids and §8 chunk format.
    seqs = [c["id"] for c in chunks]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    done_chunk = next(c for c in chunks if c["event"] == "done")
    assert done_chunk["data"] == {"status": "done"}
    progress = next(c for c in chunks if c["event"] == "pipeline_progress")
    assert progress["data"]["process"] == "FASTQC"


def test_sse_replay_after_last_event_id(client: TestClient, tmp_path) -> None:
    """Last-Event-ID replays only events after the cursor (§8)."""
    created = client.post("/sessions", json={"task_text": "DE analysis of rice RNA-seq"})
    session_id = created.json()["session_id"]
    client.post(
        f"/sessions/{session_id}/task",
        json={"analysis_yaml": _ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
    )
    _dispatch(client)
    _wait_status(client.app.state.store, session_id, "done")

    full = _parse_sse(client.get(f"/sessions/{session_id}/events").text)
    first_id = full[0]["id"]
    replayed = _parse_sse(
        client.get(f"/sessions/{session_id}/events", headers={"Last-Event-ID": str(first_id)}).text
    )
    assert [c["id"] for c in replayed] == [c["id"] for c in full[1:]]
    assert all(c["id"] > first_id for c in replayed)


def test_sse_frames_carry_the_bus_epoch(client: TestClient, tmp_path) -> None:
    """Every frame and the response header carry the bus epoch; a full replay has no gap."""
    created = client.post("/sessions", json={"task_text": "DE analysis of rice RNA-seq"})
    session_id = created.json()["session_id"]
    client.post(
        f"/sessions/{session_id}/task",
        json={"analysis_yaml": _ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
    )
    _dispatch(client)
    _wait_status(client.app.state.store, session_id, "done")

    bus = client.app.state.service.events
    response = client.get(f"/sessions/{session_id}/events")
    assert response.headers["x-event-epoch"] == bus.epoch
    chunks = _parse_sse(response.text)
    assert chunks
    assert {c["epoch"] for c in chunks} == {bus.epoch}
    # after=0 is a full replay: the existing behaviour (no gap) is preserved.
    assert all(c["event"] != "replay_gap" for c in chunks)


def test_sse_replay_gap_event(client: TestClient, tmp_path) -> None:
    """A cursor behind the retained events opens the stream with replay_gap."""
    created = client.post("/sessions", json={"task_text": "DE analysis of rice RNA-seq"})
    session_id = created.json()["session_id"]
    client.post(
        f"/sessions/{session_id}/task",
        json={"analysis_yaml": _ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
    )
    _dispatch(client)
    store = client.app.state.store
    _wait_status(store, session_id, "done")
    # Evict everything before seq 3 (retention / eviction): a cursor at 1 now
    # has a real hole between itself and the earliest stored event.
    store._conn.execute("DELETE FROM events WHERE session_id = ? AND seq < 3", (session_id,))
    store._conn.commit()

    bus = client.app.state.service.events
    chunks = _parse_sse(client.get(f"/sessions/{session_id}/events", params={"after": 1}).text)

    assert chunks[0]["event"] == "replay_gap"
    assert chunks[0]["data"] == {"from_seq": 1, "earliest_seq": 3, "epoch": bus.epoch}
    assert chunks[0]["epoch"] == bus.epoch
    rest = chunks[1:]
    assert rest
    assert all(c["event"] != "replay_gap" for c in rest)
    assert [c["id"] for c in rest] == sorted(c["id"] for c in rest)
    assert all(c["id"] >= 3 for c in rest)


def test_sse_all_event_kinds_including_stubs(client: TestClient, tmp_path) -> None:
    """hitl_pending/error/verdict (WP5/WP6 stubs) stream alongside run events (§8)."""
    created = client.post("/sessions", json={"task_text": "DE analysis of rice RNA-seq"})
    session_id = created.json()["session_id"]
    client.post(
        f"/sessions/{session_id}/task",
        json={"analysis_yaml": _ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
    )
    _dispatch(client)
    _wait_status(client.app.state.store, session_id, "done")

    bus = client.app.state.service.events
    bus.publish(session_id, "hitl_pending", {"type": "plan", "content": {}})
    bus.publish(session_id, "error", {"error": "boom"})
    bus.publish(session_id, "verdict", {"verdict": "stub-until-WP5"})
    # The SSE contract still carries agent steps (the agent loop publishes
    # them); a successful graph run no longer produces one by itself.
    bus.publish(session_id, "agent_step", {"node": "generate", "outcome": "ok"})

    kinds = {c["event"] for c in _parse_sse(client.get(f"/sessions/{session_id}/events").text)}
    assert kinds >= {
        "stage",
        "agent_step",
        "pipeline_progress",
        "hitl_pending",
        "error",
        "done",
        "verdict",
    }


def test_sse_unknown_session_404(client: TestClient) -> None:
    response = client.get("/sessions/deadbeef/events")
    assert response.status_code == 404


def test_sse_events_survive_server_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Events written by the old process are replayed by a fresh app/store (§13.1)."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    make_data_dir(tmp_path)
    config = graph_config(tmp_path)

    app = create_app(config)
    app.state.service = SessionRunnerService(
        app.state.store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>ok</solution>")]),
        step_runner=make_tracing_runner(app.state.store),
        trace_interval_s=0.05,
    )
    client = TestClient(app)
    created = client.post("/sessions", json={"task_text": "DE analysis of rice RNA-seq"})
    session_id = created.json()["session_id"]
    client.post(
        f"/sessions/{session_id}/task",
        json={"analysis_yaml": _ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
    )
    _dispatch(client)
    _wait_status(app.state.store, session_id, "done")
    before = _parse_sse(client.get(f"/sessions/{session_id}/events").text)
    assert before

    # "Restart": a brand-new app on the same sqlite file (fresh store + bus).
    restarted = TestClient(create_app(config))
    after = _parse_sse(restarted.get(f"/sessions/{session_id}/events").text)
    assert [c["id"] for c in after] == [c["id"] for c in before]
    assert [c["event"] for c in after] == [c["event"] for c in before]


_ANALYSIS_YAML = """\
schema_version: 1
pipeline: rnaseq-de-rice
session: sess_events_test
inputs:
  fastq_dir: raw
  samplesheet: samplesheet.csv
reference:
  organism: Oryza_sativa
  assembly: IRGSP-1.0
  source: Ensembl Plants
  source_release: "release 59"
parameters:
  contrast: stress_vs_control
follow_up: null
"""


def test_the_global_subscriber_sees_only_inbox_kinds(tmp_path: Path) -> None:
    """The badge stream must not wake up on every pipeline progress frame."""
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        bus = EventBus(store)
        inbox = bus.subscribe_all()

        bus.publish("s1", "pipeline_progress", {"step": "qc"})
        bus.publish("s1", "hitl_pending", {"type": "effect_approval"})
        bus.publish("s2", "done", {"status": "done"})

        seen = [inbox.get_nowait().kind for _ in range(2)]

        assert seen == ["hitl_pending", "done"]
        assert inbox.empty()
    finally:
        store.close()


@pytest.mark.slow
def test_stream_global_yields_events_and_heartbeats(tmp_path: Path, monkeypatch) -> None:
    # The real heartbeat is 15 s: the test must not wait for it.
    monkeypatch.setattr("loom.events.HEARTBEAT_INTERVAL_S", 0.01)
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        bus = EventBus(store)
        calls = {"n": 0}

        def stop() -> bool:
            calls["n"] += 1
            return calls["n"] > 4

        stream = bus.stream_global(stop=stop)
        # A generator subscribes on its first next(): prime it so the event
        # published below is actually delivered.
        assert next(stream) is None

        bus.publish("s1", "verdict", {"verdict": "reproduced"})

        event = next(stream)
        assert event is not None and event.kind == "verdict"
        # No event within the heartbeat window: the stream yields a tick, not
        # a dead connection.
        assert next(stream) is None
    finally:
        store.close()


@pytest.mark.slow
def test_stream_global_sees_events_written_by_another_process(tmp_path: Path, monkeypatch) -> None:
    """The split api/worker deployment publishes into the store, not the API queue."""
    monkeypatch.setattr("loom.events.HEARTBEAT_INTERVAL_S", 0.01)
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        bus = EventBus(store)
        calls = {"n": 0}

        def stop() -> bool:
            calls["n"] += 1
            return calls["n"] > 6

        stream = bus.stream_global(stop=stop)
        assert next(stream) is None  # prime the generator
        # Simulate the worker: write straight to the shared store, never
        # through this process's bus.
        store.append_event(
            "worker-session", "hitl_pending", json.dumps({"type": "effect_approval"})
        )

        event = next(stream)
        assert event is not None
        assert event.kind == "hitl_pending"
        assert event.session_id == "worker-session"
    finally:
        store.close()


@pytest.mark.slow
def test_stream_global_wakes_on_a_new_inbox_notice(tmp_path: Path, monkeypatch) -> None:
    """A finished job is a notifications row, not a journal event: still wake."""
    monkeypatch.setattr("loom.events.HEARTBEAT_INTERVAL_S", 0.01)
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        bus = EventBus(store)
        calls = {"n": 0}

        def stop() -> bool:
            calls["n"] += 1
            return calls["n"] > 6

        stream = bus.stream_global(stop=stop)
        assert next(stream) is None  # prime the generator
        store.add_notification("worker-session", "job_done", {"job_id": "j1", "exit_code": 0})

        event = next(stream)
        assert event is not None
        assert event.kind == "notification"
        assert event.session_id == "worker-session"
        assert event.payload["kind"] == "job_done"
    finally:
        store.close()


@pytest.mark.slow
def test_stream_global_recovers_when_a_delete_rewinds_the_rowid_cursor(
    tmp_path: Path, monkeypatch
) -> None:
    """delete_session rewinds MAX(rowid): the next event reused the cursor's rowid."""
    monkeypatch.setattr("loom.events.HEARTBEAT_INTERVAL_S", 0.01)
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        store.create_session("old", source="test")
        store.append_event("old", "done", json.dumps({"status": "done"}))
        bus = EventBus(store)
        calls = {"n": 0}

        def stop() -> bool:
            calls["n"] += 1
            return calls["n"] > 40

        stream = bus.stream_global(stop=stop)
        assert next(stream) is None  # prime the generator: the cursor is the "done" row

        assert store.delete_session("old") is True
        store.append_event("new", "hitl_pending", json.dumps({"type": "effect_approval"}))

        delivered: list[Event] = []
        for _ in range(8):
            event = next(stream)
            if event is not None:
                delivered.append(event)
        assert [event.session_id for event in delivered] == ["new"]
        assert delivered[0].kind == "hitl_pending"
    finally:
        store.close()


def test_the_global_page_moves_the_cursor_past_ignored_kinds(store: SessionStore) -> None:
    """A kind filter over a rowid range scans the whole tail (no index on kind).

    The page is therefore read unfiltered and the cursor moves with every row
    read, even when none of them is inbox-worthy.
    """
    for index in range(3):
        store.append_event("busy", "pipeline_progress", json.dumps({"i": index}))

    rows = store.events_after_rowid(0, limit=2)

    assert [row["kind"] for row in rows] == ["pipeline_progress", "pipeline_progress"]
    cursor = int(rows[-1]["event_rowid"])
    assert cursor == 2
    # The next poll continues from the last row read, not from the old cursor.
    assert [row["event_rowid"] for row in store.events_after_rowid(cursor)] == [3]
    assert store.events_after_rowid(3) == []


def test_stream_global_advances_its_cursor_through_ignored_kinds(
    tmp_path: Path, monkeypatch
) -> None:
    """Every poll used to rescan the whole tail because the cursor never moved."""
    monkeypatch.setattr("loom.events.HEARTBEAT_INTERVAL_S", 0.01)
    monkeypatch.setattr("loom.events._POLL_INTERVAL_S", 0.01)
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        bus = EventBus(store)
        cursors: list[int] = []
        real = store.events_after_rowid

        def spy(rowid: int, *, limit: int = 256) -> list[dict]:
            cursors.append(rowid)
            return real(rowid, limit=limit)

        monkeypatch.setattr(store, "events_after_rowid", spy)
        calls = {"n": 0}

        def stop() -> bool:
            calls["n"] += 1
            return calls["n"] > 8

        stream = bus.stream_global(stop=stop)
        assert next(stream) is None  # prime the generator: the cursor is 0
        # A busy session writes frames the badge ignores: the poll must not
        # restart from the old cursor on every tick.
        for index in range(300):
            store.append_event("busy", "pipeline_progress", json.dumps({"i": index}))

        for _ in range(3):
            assert next(stream) is None

        assert cursors[-1] == store.max_event_rowid()
    finally:
        store.close()


def test_stream_global_takes_its_cursor_before_subscribing(tmp_path: Path, monkeypatch) -> None:
    """An event written between subscribing and reading the cursor is in neither."""
    monkeypatch.setattr("loom.events.HEARTBEAT_INTERVAL_S", 0.01)
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        bus = EventBus(store)
        original = bus.subscribe_all

        def subscribe_after_the_worker_writes() -> queue.Queue[Event]:
            # The worker writes into the shared store at the instant the
            # subscriber attaches: only a cursor taken earlier sees it.
            store.append_event("worker", "hitl_pending", json.dumps({"type": "effect_approval"}))
            return original()

        monkeypatch.setattr(bus, "subscribe_all", subscribe_after_the_worker_writes)
        calls = {"n": 0}

        def stop() -> bool:
            calls["n"] += 1
            return calls["n"] > 4

        stream = bus.stream_global(stop=stop)
        event = next(stream)
        assert event is not None
        assert event.session_id == "worker"
        assert event.kind == "hitl_pending"
    finally:
        store.close()


def test_notifications_after_does_not_read_the_notice_body(store: SessionStore) -> None:
    """The badge stream needs id and kind only: the notice body is never streamed."""
    store.add_notification("s1", "job_done", {"job_id": "j1"})

    rows = store.notifications_after(0)

    assert [row["kind"] for row in rows] == ["job_done"]
    assert "content" not in rows[0]


def test_a_global_queue_drops_the_oldest_frame_when_it_fills(tmp_path: Path) -> None:
    """A wedged client must not grow the process by every session's events."""
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        bus = EventBus(store)
        q = bus.subscribe_all()
        # A tiny bound keeps the test fast; the drop policy is what matters.
        q.maxsize = 2

        for index in range(4):
            bus.publish("s1", "done", {"index": index})

        assert q.qsize() == 2
        kinds = [q.get_nowait().payload["index"] for _ in range(2)]
        assert kinds == [2, 3]
    finally:
        store.close()


def test_a_session_subscriber_queue_is_bounded_and_never_blocks(store: SessionStore) -> None:
    """A wedged SSE reader must not grow the process or stall the publisher.

    The session queue used to be unbounded while the global one was capped; a
    client that stopped reading therefore accumulated every frame forever
    (2026-11-12 audit). Dropping the oldest is safe: durable frames are replayed
    from the store by the stream cursor, so only live-only deltas can be lost.
    """
    from loom.events import _SESSION_QUEUE_SIZE

    bus = EventBus(store)
    q = bus.subscribe("s1")

    total = _SESSION_QUEUE_SIZE + 25
    for index in range(total):
        bus.publish("s1", "agent_step", {"n": index})

    assert q.qsize() == _SESSION_QUEUE_SIZE
    # The newest frames survived, the oldest were dropped.
    first = q.get_nowait()
    assert first.payload["n"] == total - _SESSION_QUEUE_SIZE

    bus.unsubscribe("s1", q)
