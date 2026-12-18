"""Tests for the queue worker and batch container (WP7, §9).

Worker tests are deterministic: :func:`loom.queue.worker.run_once` performs
one dispatch attempt without sleeping, and a blocking fake runner keeps
sessions in ``running`` until the test releases them — no polling loops.
"""

from __future__ import annotations

import threading
import time
import uuid
from pathlib import Path
from typing import cast

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

import loom.execution.nextflow_runner as step_runner_module
import loom.queue.worker as worker_module
import loom.server.api as api_module
from loom.core.config import LoomConfig
from loom.queue.batch import batch_summary, cancel_batch, create_batch
from loom.queue.worker import run_once, start_worker_thread, worker_loop
from loom.server.api import create_app
from loom.server.runner_service import _DIALOG_HEADROOM, SessionRunnerService
from loom.store import SessionStore
from tests.conftest import FakeLLM
from tests.support.fake_step_runner import FakeStepRunner, graph_config, make_data_dir

FAST_INTERVAL_S = 0.05


#: Session data dir of the current test (set by the autouse fixture below).
_DATA_DIR: Path | None = None


@pytest.fixture(autouse=True)
def _session_data(tmp_path) -> Path:
    """Real analysis inputs under a data root of this test's config."""
    global _DATA_DIR
    _DATA_DIR = make_data_dir(tmp_path)
    return _DATA_DIR


def analysis_yaml(session: str) -> str:
    """A valid analysis.yaml for the registered rnaseq-de-rice pipeline."""
    assert _DATA_DIR is not None
    return f"""schema_version: 1
pipeline: rnaseq-de-rice
session: {session}
inputs:
  fastq_dir: {_DATA_DIR / "raw"}
  samplesheet: {_DATA_DIR / "samplesheet.csv"}
reference:
  organism: Oryza_sativa
  assembly: IRGSP-1.0
  source: Ensembl Plants
  source_release: "release 59"
parameters:
  contrast: stress_vs_control
follow_up: null
"""


class BlockingRunner(FakeStepRunner):
    """Fake StepRunner: records the run, blocks until released, then succeeds."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.started: list[str] = []
        super().__init__(block=self.release, trace=True)

    def run(self, step, inputs, token, *, run_id, work_dir):
        self.started.append(run_id)
        return super().run(step, inputs, token, run_id=run_id, work_dir=work_dir)


@pytest.fixture()
def store(tmp_path) -> SessionStore:
    return SessionStore(str(tmp_path / "loom.db"))


@pytest.fixture()
def config(tmp_path) -> LoomConfig:
    return graph_config(tmp_path)


def make_service(store: SessionStore, config: LoomConfig, runner) -> SessionRunnerService:
    """Service with a fake LLM and the given StepRunner (no provider, no Nextflow)."""
    return SessionRunnerService(
        store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>ok</solution>")]),
        step_runner=runner,
    )


def enqueue_session(store: SessionStore, yaml_text: str, *, priority: int) -> str:
    """Create + enqueue one session; returns its id."""
    session_id = uuid.uuid4().hex
    store.create_session(session_id, source="batch", analysis_yaml=yaml_text)
    store.enqueue(session_id, priority=priority)
    return session_id


def wait_for_status(
    store: SessionStore, session_id: str, statuses: set[str], timeout: float = 10.0
) -> str:
    deadline = time.time() + timeout
    status = ""
    while time.time() < deadline:
        session = store.get_session(session_id)
        status = session["status"] if session else ""
        if status in statuses:
            return status
        time.sleep(0.05)
    raise AssertionError(f"status did not reach {statuses}: last={status!r}")


# ---------------------------------------------------------------------------
# Worker: priority, FIFO, concurrency limit
# ---------------------------------------------------------------------------


def test_interactive_preempts_batch_at_limit_1(store: SessionStore, config: LoomConfig) -> None:
    """§9.2: with one slot, the interactive session (priority 0) goes first."""
    config.nextflow.max_concurrent_runs = 1
    runner = BlockingRunner()
    service = make_service(store, config, runner)
    batch_id = enqueue_session(store, analysis_yaml("b1"), priority=10)  # queued first
    interactive = enqueue_session(store, analysis_yaml("i1"), priority=0)  # queued second

    assert run_once(store, service, config) is True
    assert store.get_session(interactive)["status"] == "running"
    assert store.get_session(batch_id)["status"] == "pending"

    runner.release.set()
    service.wait(interactive, timeout=10.0)
    assert wait_for_status(store, interactive, {"done"}) == "done"


@pytest.mark.slow
def test_fifo_within_same_priority(store: SessionStore, config: LoomConfig) -> None:
    """§9.2: inside one priority class the queue is FIFO by enqueued_at."""
    config.nextflow.max_concurrent_runs = 1
    runner = BlockingRunner()
    service = make_service(store, config, runner)
    first = enqueue_session(store, analysis_yaml("f1"), priority=10)
    second = enqueue_session(store, analysis_yaml("f2"), priority=10)

    assert run_once(store, service, config) is True
    assert store.get_session(first)["status"] == "running"
    assert store.get_session(second)["status"] == "pending"

    runner.release.set()
    service.wait(first, timeout=10.0)
    assert wait_for_status(store, first, {"done"}) == "done"

    assert run_once(store, service, config) is True
    assert store.get_session(second)["status"] == "running"
    runner.release.set()
    service.wait(second, timeout=10.0)


def test_run_once_claims_and_runs_exactly_once(store: SessionStore, config: LoomConfig) -> None:
    """dequeue is an atomic claim: the entry becomes running before dispatch.

    The session must be ``running`` (or later terminal) after the cycle, with
    exactly one queue row consumed and exactly one graph/runner launch.
    """
    config.nextflow.max_concurrent_runs = 1
    runner = BlockingRunner()
    service = make_service(store, config, runner)
    session_id = enqueue_session(store, analysis_yaml("o1"), priority=10)

    assert run_once(store, service, config) is True
    # The claim and the removal happen in one store transaction.
    assert store.get_session(session_id)["status"] == "running"
    assert store.list_queue() == []
    assert [s["session_id"] for s in store.list_sessions(status="running")] == [session_id]

    deadline = time.time() + 5.0
    while not runner.started and time.time() < deadline:
        time.sleep(0.05)
    assert len(runner.started) == 1

    # The running session occupies the only slot: no second dispatch.
    assert run_once(store, service, config) is False
    runner.release.set()
    assert wait_for_status(store, session_id, {"done"}) == "done"
    assert len(runner.started) == 1
    assert store.list_queue() == []


def test_stale_queue_entry_is_not_double_launched(store: SessionStore, config: LoomConfig) -> None:
    """A leftover/duplicate row for a done session is dropped, not re-run."""
    runner = BlockingRunner()
    service = make_service(store, config, runner)
    session_id = enqueue_session(store, analysis_yaml("st1"), priority=10)
    assert run_once(store, service, config) is True
    runner.release.set()
    assert wait_for_status(store, session_id, {"done"}) == "done"

    # Re-enqueue a terminal session (e.g. a retried producer, or a row left
    # behind by a crashed worker). The atomic claim must not resurrect it.
    store.enqueue(session_id, priority=10)
    assert run_once(store, service, config) is True

    assert store.get_session(session_id)["status"] == "done"
    assert store.list_queue() == []
    assert len(runner.started) == 1


@pytest.mark.slow
def test_max_concurrent_runs_limit(store: SessionStore, config: LoomConfig) -> None:
    """§9.2: the second session waits while running_count == max_concurrent_runs."""
    config.nextflow.max_concurrent_runs = 1
    runner = BlockingRunner()
    service = make_service(store, config, runner)
    s1 = enqueue_session(store, analysis_yaml("c1"), priority=10)
    s2 = enqueue_session(store, analysis_yaml("c2"), priority=10)

    assert run_once(store, service, config) is True
    assert store.get_session(s1)["status"] == "running"
    # Slot is taken: nothing is dequeued, the queue keeps s2.
    assert run_once(store, service, config) is False
    assert store.get_session(s2)["status"] == "pending"

    runner.release.set()
    service.wait(s1, timeout=10.0)
    assert wait_for_status(store, s1, {"done"}) == "done"

    # Slot freed by the terminal status → the next session is dispatched.
    assert run_once(store, service, config) is True
    assert store.get_session(s2)["status"] == "running"
    runner.release.set()
    service.wait(s2, timeout=10.0)


def test_a_third_interactive_session_dispatches(store: SessionStore, config: LoomConfig) -> None:
    """Two conversations are not two compute slots: a third chat still starts.

    Counting every running session against max_concurrent_runs let two chats
    occupy the analysis limit and block the next dispatch, which made the
    dialog headroom the pool reserves meaningless.
    """
    config.nextflow.max_concurrent_runs = 2
    service = make_service(store, config, BlockingRunner())
    for index in range(2):
        chat = uuid.uuid4().hex
        store.create_session(chat, source="interactive", task_text=f"chat {index}")
        store.update_status(chat, "running")  # conversations already in flight
    third = uuid.uuid4().hex
    store.create_session(third, source="interactive", task_text="third chat")
    store.enqueue(third, priority=0)

    assert run_once(store, service, config) is True
    assert store.list_queue() == [], "the third interactive session was dispatched"
    assert store.get_session(third)["status"] != "pending"
    service.wait(third, timeout=10.0)  # let the drive finish before the test ends


def test_a_third_analysis_session_waits_for_a_compute_slot(
    store: SessionStore, config: LoomConfig
) -> None:
    """The analysis limit still holds: a chat slot is not a compute slot."""
    config.nextflow.max_concurrent_runs = 2
    service = make_service(store, config, BlockingRunner())
    for index in range(2):
        running = uuid.uuid4().hex
        store.create_session(running, source="batch", analysis_yaml=analysis_yaml(f"r{index}"))
        store.update_status(running, "running")
    third = enqueue_session(store, analysis_yaml("third"), priority=10)

    assert run_once(store, service, config) is False
    assert store.get_session(third)["status"] == "pending"
    assert [row["session_id"] for row in store.list_queue()] == [third]


def test_the_dialog_headroom_caps_the_total_running_sessions(
    store: SessionStore, config: LoomConfig
) -> None:
    """Chats get headroom, not an unlimited number of them."""
    config.nextflow.max_concurrent_runs = 1
    service = make_service(store, config, BlockingRunner())
    # No analysis session is running: the limit is one compute slot plus the
    # dialog headroom, and the chats alone have already filled it.
    for index in range(_DIALOG_HEADROOM + 1):
        chat = uuid.uuid4().hex
        store.create_session(chat, source="interactive", task_text=f"chat {index}")
        store.update_status(chat, "running")
    extra = uuid.uuid4().hex
    store.create_session(extra, source="interactive", task_text="one chat too many")
    store.enqueue(extra, priority=0)

    assert run_once(store, service, config) is False
    assert store.get_session(extra)["status"] == "pending"


def test_worker_loop_stop_keeps_queue_intact(store: SessionStore, config: LoomConfig) -> None:
    """§9.2 stop policy: queued sessions stay queued and pending on stop."""
    config.nextflow.max_concurrent_runs = 1
    runner = BlockingRunner()
    service = make_service(store, config, runner)
    s1 = enqueue_session(store, analysis_yaml("s1"), priority=10)
    s2 = enqueue_session(store, analysis_yaml("s2"), priority=10)

    assert run_once(store, service, config) is True  # s1 dispatched
    stop_event = threading.Event()
    stop_event.set()  # stop before the loop ever runs
    worker_loop(store, service, config, stop_event=stop_event, interval_s=FAST_INTERVAL_S)

    # s2 was never dequeued: still pending and still in the queue.
    assert store.get_session(s2)["status"] == "pending"
    assert store.dequeue() == s2
    runner.release.set()
    service.wait(s1, timeout=10.0)


def test_start_worker_thread_drains_queue(store: SessionStore, config: LoomConfig) -> None:
    """The serve-style worker thread dispatches queued sessions and stops cleanly."""
    runner = BlockingRunner()
    service = make_service(store, config, runner)
    s1 = enqueue_session(store, analysis_yaml("t1"), priority=10)

    thread, stop_event = start_worker_thread(store, service, config, interval_s=FAST_INTERVAL_S)
    assert wait_for_status(store, s1, {"running"}) == "running"
    runner.release.set()
    assert wait_for_status(store, s1, {"done"}) == "done"

    stop_event.set()
    thread.join(timeout=5.0)
    assert not thread.is_alive()


def test_worker_startup_redrives_session_left_running(
    store: SessionStore, config: LoomConfig, monkeypatch
) -> None:
    """A crash after the atomic claim must not consume a slot forever.

    The queue row is gone and the session is ``running``; worker startup runs
    the same recovery the API lifespan uses, and the drive re-enters the
    deterministic plan (nothing had been written yet), so the slot frees with a
    finished session.
    """
    config.nextflow.max_concurrent_runs = 1
    runner = FakeStepRunner(trace=True)
    service = make_service(store, config, runner)
    session_id = uuid.uuid4().hex
    store.create_session(session_id, source="interactive", analysis_yaml=analysis_yaml("crash"))
    store.update_status(session_id, "running")  # claimed, then the worker died
    assert store.list_queue() == []

    resumed: list[str] = []
    real_resume = service.resume_running_sessions

    def spy_resume() -> list[str]:
        ids = real_resume()
        resumed.extend(ids)
        return ids

    monkeypatch.setattr(service, "resume_running_sessions", spy_resume)

    stop_event = threading.Event()
    stop_event.set()  # recovery runs before the loop, the loop itself stops
    worker_loop(store, service, config, stop_event=stop_event, interval_s=FAST_INTERVAL_S)

    assert resumed == [session_id]
    assert wait_for_status(store, session_id, {"done", "failed"}, timeout=30.0) == "done"
    assert [call["pipeline"] for call in runner.calls] == ["rnaseq-de-rice"]


@pytest.mark.slow
def test_worker_sweeps_a_session_whose_lease_expired(
    store: SessionStore, config: LoomConfig, monkeypatch
) -> None:
    """P1-2: a lease outlives the process, so the startup pass alone cannot recover.

    The dead process's lease is still live when the new worker starts, so the
    startup recovery is refused; only the periodic sweep can adopt the session
    once the lease lapses.
    """
    config.nextflow.max_concurrent_runs = 1
    runner = FakeStepRunner(trace=True)
    service = make_service(store, config, runner)
    session_id = uuid.uuid4().hex
    store.create_session(session_id, source="interactive", analysis_yaml=analysis_yaml("lease"))
    store.update_status(session_id, "running")  # claimed by the process that died
    assert store.claim_execution(session_id, "deadhost:111", "bootDEAD", 0.4)

    monkeypatch.setattr(worker_module, "RECOVERY_SWEEP_INTERVAL_S", 0.1)
    thread, stop_event = start_worker_thread(store, service, config, interval_s=FAST_INTERVAL_S)
    try:
        assert wait_for_status(store, session_id, {"done", "failed"}, timeout=30.0) == "done"
        assert [call["pipeline"] for call in runner.calls] == ["rnaseq-de-rice"]
    finally:
        stop_event.set()
        thread.join(timeout=5.0)


def test_worker_sweep_leaves_a_live_foreign_lease_alone(
    store: SessionStore, config: LoomConfig, monkeypatch
) -> None:
    """The sweep must never steal a session somebody is still driving."""
    runner = FakeStepRunner(trace=True)
    service = make_service(store, config, runner)
    session_id = uuid.uuid4().hex
    store.create_session(session_id, source="interactive", analysis_yaml=analysis_yaml("busy"))
    store.update_status(session_id, "running")
    assert store.claim_execution(session_id, "otherhost:222", "bootOTHER", 300.0)

    monkeypatch.setattr(worker_module, "RECOVERY_SWEEP_INTERVAL_S", 0.05)
    thread, stop_event = start_worker_thread(store, service, config, interval_s=FAST_INTERVAL_S)
    try:
        time.sleep(0.4)  # several sweep ticks
        assert store.get_session(session_id)["status"] == "running"
        assert runner.calls == []
    finally:
        stop_event.set()
        thread.join(timeout=5.0)


def test_cancel_batch_leaves_a_refused_session_terminal(
    store: SessionStore, config: LoomConfig
) -> None:
    """A refusal is terminal: a batch cancel neither rewrites nor counts it."""
    service = make_service(store, config, FakeStepRunner(trace=True))
    batch_id = uuid.uuid4().hex
    entries = [(uuid.uuid4().hex, analysis_yaml("refused"))]
    store.create_batch_sessions(entries, batch_id=batch_id, priority=10)
    session_id = entries[0][0]
    store.update_status(session_id, "refused")

    assert cancel_batch(store, service, batch_id) == {"batch_id": batch_id, "cancelled": 0}
    assert store.get_session(session_id)["status"] == "refused"


def test_worker_startup_recovery_is_best_effort(
    store: SessionStore, config: LoomConfig, monkeypatch
) -> None:
    """Recovery failures (and services without the hook) never kill the worker."""
    service = make_service(store, config, FakeStepRunner(trace=True))

    def boom() -> list[str]:
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(service, "resume_running_sessions", boom)
    stop_event = threading.Event()
    stop_event.set()
    worker_loop(store, service, config, stop_event=stop_event, interval_s=FAST_INTERVAL_S)

    # A service that does not expose the hook is skipped, not an error.
    hookless = cast("SessionRunnerService", object())
    worker_loop(store, hookless, config, stop_event=stop_event, interval_s=FAST_INTERVAL_S)


# ---------------------------------------------------------------------------
# Worker: failure handling (§9.2: no batch-level re-enqueue)
# ---------------------------------------------------------------------------


def test_worker_marks_failed_on_invalid_yaml(store: SessionStore, config: LoomConfig) -> None:
    service = make_service(store, config, FakeStepRunner(trace=True))
    bad = enqueue_session(store, "schema_version: 1\n", priority=10)  # missing fields

    assert run_once(store, service, config) is True
    assert store.get_session(bad)["status"] == "failed"
    assert store.dequeue() is None  # not re-enqueued


def test_worker_marks_failed_on_unknown_pipeline(store: SessionStore, config: LoomConfig) -> None:
    service = make_service(store, config, FakeStepRunner(trace=True))
    bad = enqueue_session(
        store, analysis_yaml("u1").replace("rnaseq-de-rice", "no-such"), priority=10
    )

    assert run_once(store, service, config) is True
    assert store.get_session(bad)["status"] == "failed"
    assert store.dequeue() is None  # not re-enqueued


# ---------------------------------------------------------------------------
# Interactive sessions (T9.4): no premature enqueue of task-less sessions
# ---------------------------------------------------------------------------


def test_create_session_without_yaml_stays_pending_through_worker_cycle(
    client: TestClient,
) -> None:
    """T9.4: a session created without analysis_yaml is never marked failed.

    ``create_session`` must not enqueue the session (it has no ``analysis_yaml``
    until ``POST /task``); otherwise a worker cycle dequeues it and marks it
    ``failed`` before the task is submitted.
    """
    app = client.app
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]

    # One full worker cycle: nothing is dispatchable yet.
    assert run_once(app.state.store, app.state.service, app.state.config) is False
    assert app.state.store.get_session(session_id)["status"] == "pending"


# ---------------------------------------------------------------------------
# Batch container (§9.1)
# ---------------------------------------------------------------------------


def test_create_batch_summary_and_items(store: SessionStore) -> None:
    batch = create_batch(store, [analysis_yaml("b1"), analysis_yaml("b2")])
    assert len(batch.session_ids) == 2
    for session_id in batch.session_ids:
        session = store.get_session(session_id)
        assert session["batch_id"] == batch.batch_id
        assert session["source"] == "batch"
        assert session["status"] == "pending"

    summary = batch_summary(store, batch.batch_id)
    assert summary == {"batch_id": batch.batch_id, "total": 2, "counts": {"pending": 2}}


def test_get_sessions_by_batch(store: SessionStore) -> None:
    """T5(7): sessions of one batch are returned oldest-first; others excluded."""
    batch_a = [uuid.uuid4().hex for _ in range(3)]
    other = uuid.uuid4().hex
    for i, session_id in enumerate(batch_a):
        store.create_session(
            session_id, source="batch", batch_id="batch-a", analysis_yaml=analysis_yaml(f"a{i}")
        )
        time.sleep(0.001)  # distinct created_at → deterministic ordering
    store.create_session(
        other, source="batch", batch_id="batch-b", analysis_yaml=analysis_yaml("z")
    )

    sessions = store.get_sessions_by_batch("batch-a")
    assert [s["session_id"] for s in sessions] == batch_a
    assert other not in {s["session_id"] for s in sessions}
    assert store.get_sessions_by_batch("batch-b") == [store.get_session(other)]
    assert store.get_sessions_by_batch("no-such-batch") == []


def test_cancel_batch_pending(store: SessionStore, config: LoomConfig) -> None:
    service = make_service(store, config, FakeStepRunner(trace=True))
    batch = create_batch(store, [analysis_yaml("p1"), analysis_yaml("p2")])

    result = cancel_batch(store, service, batch.batch_id)
    assert result == {"batch_id": batch.batch_id, "cancelled": 2}
    for session_id in batch.session_ids:
        assert store.get_session(session_id)["status"] == "cancelled"
    assert store.dequeue() is None  # all removed from the queue
    assert batch_summary(store, batch.batch_id)["counts"] == {"cancelled": 2}


def test_cancel_batch_running_cancels_nextflow(
    store: SessionStore, config: LoomConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§9.1: a running element is cancelled through the live Nextflow handle."""
    runner = BlockingRunner()
    service = make_service(store, config, runner)
    # The creator declares the runtime, like the API batch route does.
    batch = create_batch(store, [analysis_yaml("r1")])
    session_id = batch.session_ids[0]
    run_once(store, service, config)
    assert store.get_session(session_id)["status"] == "running"
    # The graph runs in a background thread: wait until it reached the runner
    # (the run_id is registered in the service before runner_fn is invoked).
    deadline = time.time() + 5.0
    while not runner.started and time.time() < deadline:
        time.sleep(0.05)
    assert runner.started, "the graph never reached the runner"

    cancelled: list[object] = []
    fake_handle = object()
    # The service reaches the process layer through the execution layer only,
    # so that is the seam a test can intercept (the import-graph guard pins it).
    monkeypatch.setattr(step_runner_module, "get_active_run", lambda run_id: fake_handle)
    monkeypatch.setattr(step_runner_module, "cancel", lambda handle: cancelled.append(handle))

    result = cancel_batch(store, service, batch.batch_id)
    assert result == {"batch_id": batch.batch_id, "cancelled": 1}
    assert cancelled == [fake_handle]  # nextflow.cancel was invoked
    assert store.get_session(session_id)["status"] == "cancelled"
    assert store.dequeue() is None

    # The draining graph thread must not override the terminal status.
    runner.release.set()
    service.wait(session_id, timeout=10.0)
    assert store.get_session(session_id)["status"] == "cancelled"


def test_cancel_batch_leaves_terminal_elements(store: SessionStore, config: LoomConfig) -> None:
    service = make_service(store, config, FakeStepRunner(trace=True))
    batch = create_batch(store, [analysis_yaml("d1")])
    done_id = batch.session_ids[0]
    store.update_status(done_id, "done")

    result = cancel_batch(store, service, batch.batch_id)
    assert result == {"batch_id": batch.batch_id, "cancelled": 0}
    assert store.get_session(done_id)["status"] == "done"


# ---------------------------------------------------------------------------
# Batch e2e through the API (§9.1 + §17: batch of 3 analysis.yaml)
# ---------------------------------------------------------------------------


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:
    """App client wired with a fake LLM and an instant fake runner."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    config = graph_config(tmp_path)
    app = create_app(config)
    app.state.service = SessionRunnerService(
        app.state.store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>ok</solution>")]),
        step_runner=FakeStepRunner(trace=True),
    )
    return TestClient(app)


@pytest.mark.slow
def test_batch_of_three_e2e(client: TestClient) -> None:
    """§17: a batch of 3 analysis.yaml runs to done through the queue worker."""
    app = client.app
    config: LoomConfig = app.state.config
    yamls = [analysis_yaml(f"e{i}") for i in range(3)]

    response = client.post("/batch", json={"analysis_yamls": yamls})
    assert response.status_code == 201
    body = response.json()
    batch_id = body["batch_id"]
    assert len(body["session_ids"]) == 3

    # The worker drains the batch (max_concurrent_runs=2 by default).
    thread, stop_event = start_worker_thread(
        app.state.store, app.state.service, config, interval_s=FAST_INTERVAL_S
    )
    try:
        for session_id in body["session_ids"]:
            assert wait_for_status(app.state.store, session_id, {"done"}) == "done"
    finally:
        stop_event.set()
        thread.join(timeout=5.0)

    status = client.get(f"/batch/{batch_id}")
    assert status.status_code == 200
    assert status.json() == {"batch_id": batch_id, "total": 3, "counts": {"done": 3}}

    items = client.get(f"/batch/{batch_id}/items")
    assert items.status_code == 200
    assert [i["status"] for i in items.json()["items"]] == ["done", "done", "done"]
    assert [i["session_id"] for i in items.json()["items"]] == body["session_ids"]

    # Everything is terminal: cancel is a no-op.
    cancel = client.post(f"/batch/{batch_id}/cancel")
    assert cancel.status_code == 200
    assert cancel.json() == {"batch_id": batch_id, "cancelled": 0}


def test_batch_cancel_pending_via_api(client: TestClient) -> None:
    app = client.app
    response = client.post("/batch", json={"analysis_yamls": [analysis_yaml("ap1")]})
    batch_id = response.json()["batch_id"]
    session_id = response.json()["session_ids"][0]

    cancel = client.post(f"/batch/{batch_id}/cancel")
    assert cancel.status_code == 200
    assert cancel.json() == {"batch_id": batch_id, "cancelled": 1}
    assert app.state.store.get_session(session_id)["status"] == "cancelled"
    assert client.get(f"/batch/{batch_id}").json()["counts"] == {"cancelled": 1}


def test_batch_unknown_404_and_invalid_422(client: TestClient) -> None:
    assert client.get("/batch/nope").status_code == 404
    assert client.get("/batch/nope/items").status_code == 404
    assert client.post("/batch/nope/cancel").status_code == 404
    assert client.post("/batch", json={"analysis_yamls": []}).status_code == 422
    assert client.post("/batch", json={"analysis_yamls": ["schema_version: 1"]}).status_code == 422
    assert client.post("/batch", json={"bogus": 1}).status_code == 422
