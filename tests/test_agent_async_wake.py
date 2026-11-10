"""Async compute wakes its session (no polling).

A background plan or CLI run finishes on a worker thread; the completion hook
turns that into a follow-up turn of the owning session. These probes pin the
three states a wake can land in: the session is idle (delivered at once), the
session is still driving (parked and drained at the terminal point), and the
session is cancelled (never woken).
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from loom.agent.jobs import JobRecord
from loom.agent.loop import ModelDecision
from loom.agent.transcript import TranscriptStore
from tests.test_runner_agent import make_service

WAKE_MARK = "Фоновая задача job-1"


def make_job(*, session_id: str | None = "s1", exit_code: int = 0) -> JobRecord:
    """The record the completion hook receives (already closed by finish())."""
    return JobRecord(
        job_id="job-1",
        session_id=session_id,
        command="run_plan p1 rev 1",
        cwd="",
        started_at="2026-11-10T00:00:00+00:00",
        status="done" if exit_code == 0 else "failed",
        exit_code=exit_code,
        output_tail="plan p1 rev 1: succeeded",
        finished_at="2026-11-10T00:00:01+00:00",
        external=True,
    )


def scripted(service) -> None:
    service._build_decider = lambda *args, **kwargs: (
        lambda observations: ModelDecision(thought="шаг", final="готово")
    )


def drain(service, *, deadline_s: float = 10) -> None:
    """Wait for every submitted drive to finish."""
    limit = time.time() + deadline_s
    while time.time() < limit and service._futures:
        time.sleep(0.02)


def wakes(store) -> list[str]:
    return [
        entry.content for entry in TranscriptStore(store).load("s1") if WAKE_MARK in entry.content
    ]


def test_a_finished_job_wakes_an_idle_session(tmp_path: Path) -> None:
    """The whole point of async compute: the result arrives as a turn."""
    _config, store, service = make_service(tmp_path)
    store.create_session(
        "s1",
        source="test",
        task_text="запусти план",
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )
    store.update_status("s1", "done")
    scripted(service)
    try:
        service._on_job_finished(make_job())
        drain(service)
    finally:
        service.shutdown()

    delivered = wakes(store)
    assert len(delivered) == 1
    assert "read_job" in delivered[0]
    assert "plan p1 rev 1: succeeded" in delivered[0]
    assert store.get_session("s1")["status"] == "done"


def test_a_failed_job_wakes_with_the_failure(tmp_path: Path) -> None:
    """A failed run must not look like a successful wake."""
    _config, store, service = make_service(tmp_path)
    store.create_session(
        "s1",
        source="test",
        task_text="запусти план",
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )
    store.update_status("s1", "done")
    scripted(service)
    try:
        service._on_job_finished(make_job(exit_code=1))
        drain(service)
    finally:
        service.shutdown()

    delivered = wakes(store)
    assert len(delivered) == 1
    assert "с ошибкой" in delivered[0]


def test_a_wake_arriving_mid_drive_is_parked_then_drained(tmp_path: Path) -> None:
    """A busy session parks the wake; the terminal point delivers it once."""
    _config, store, service = make_service(tmp_path)
    store.create_session(
        "s1",
        source="test",
        task_text="запусти план",
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )
    store.update_status("s1", "running")
    scripted(service)
    try:
        service._on_job_finished(make_job())

        parked = (store.get_fact("s1", "job_wake") or {}).get("pending") or []
        assert len(parked) == 1
        assert wakes(store) == []  # nothing delivered into a live drive

        store.update_status("s1", "done")
        service._maybe_drive_goal("s1")
        drain(service)
    finally:
        service.shutdown()

    assert len(wakes(store)) == 1
    assert (store.get_fact("s1", "job_wake") or {}).get("pending") == []


def test_a_cancelled_session_is_never_woken(tmp_path: Path) -> None:
    _config, store, service = make_service(tmp_path)
    store.create_session(
        "s1",
        source="test",
        task_text="запусти план",
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )
    store.update_status("s1", "cancelled")
    try:
        service._on_job_finished(make_job())
    finally:
        service.shutdown()

    assert wakes(store) == []
    assert (store.get_fact("s1", "job_wake") or {}) == {}


def test_a_detached_job_never_wakes_anyone(tmp_path: Path) -> None:
    _config, store, service = make_service(tmp_path)
    try:
        service._on_job_finished(make_job(session_id=None))
    finally:
        service.shutdown()

    assert wakes(store) == []


def wait_for(predicate, *, timeout_s: float = 20) -> None:
    """Wait until a condition holds; the job thread and the wake are async."""
    limit = time.time() + timeout_s
    while time.time() < limit:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition was not met in time")


def test_a_background_plan_parks_the_turn_and_the_wake_finalizes(
    tmp_path: Path, monkeypatch
) -> None:
    """A detached run is a WAIT: the turn stops without failing or finalizing.

    The plan is blocked inside its step runner, so it is still running when the
    loop reaches its answer. The drive must park (done with background_running,
    no provenance, no report) instead of claiming a finished analysis; the
    job's completion hook then wakes the session and that turn finalizes from
    the ledger with a real report.
    """
    import threading

    from tests.support.fake_step_runner import FakeStepRunner
    from tests.test_plan_wiring import write_registry
    from tests.test_runner_agent import seed

    registry = write_registry(tmp_path / "pipelines")
    gate = threading.Event()
    runner = FakeStepRunner(block=gate, trace=True)
    config, store, service = make_service(
        tmp_path, step_runner=runner, registry_path=str(registry.path)
    )
    seed(config, store, tmp_path)
    proposal = {"goal": "QC", "steps": [{"id": "step-a", "pipeline": "step-a"}]}
    script = [
        ModelDecision(
            thought="запущу в фоне",
            tool="run_plan",
            arguments={"proposal": proposal, "background": True},
        )
    ]

    def decide(observations):
        if script:
            return script.pop(0)
        return ModelDecision(thought="готово", final="план завершён, отчёт готов")

    monkeypatch.setattr(service, "_build_decider", lambda *args, **kwargs: decide)
    try:
        service._execute_inner("s1", "start")

        # The turn parked: the session is done but the analysis is still running.
        session = store.get_session("s1")
        assert session is not None and session["status"] == "done"
        events = [event for event in store.get_events("s1") if event["kind"] == "done"]
        assert events and json.loads(events[-1]["payload"])["background_running"] is True
        assert not [event for event in store.get_events("s1") if event["kind"] == "error"]
        assert [row for row in store.get_artifacts("s1") if row["kind"] == "report"] == []

        gate.set()
        wait_for(
            lambda: (
                bool([row for row in store.get_artifacts("s1") if row["kind"] == "report"])
                and not service._futures
            )
        )
    finally:
        gate.set()
        service.shutdown()

    # The wake turn finalized from the ledger: a real analysis with a report.
    events = [event for event in store.get_events("s1") if event["kind"] == "done"]
    assert json.loads(events[-1]["payload"])["analysis"] is True
    assert [row for row in store.get_artifacts("s1") if row["kind"] == "report"]
