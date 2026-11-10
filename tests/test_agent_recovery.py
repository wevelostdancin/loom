"""Task 8: recovery, cancellation and shutdown of a saved plan (spec §4.6).

The recovery state machine is the only thing between a crash and a second side
effect. These tests pin the contract:

* the runtime marker decides the path, never "has a plan or a transcript";
* the execution lease is the exclusive right to drive a session;
* a stored plan is loaded from PlanStore, never recompiled;
* an adopted run is reconciled from its durable launch record (spec §4.6):
  succeeded + frozen outputs are reused, a live pid/lock is interrupted/HITL,
  a finished run is settled without a relaunch, a lost exit code becomes
  verified_without_exit_code and never success/done;
* a clean prelaunch record is the same attempt retried, a dirty one is HITL;
* the transcript is answered from the ledger before any model call;
* cancel/shutdown act on owned/adopted ledger rows and never on a foreign live
  owner.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from loom.agent.loop import ModelDecision
from loom.agent.transcript import TranscriptEntry, TranscriptStore
from loom.execution.ledger import InputManifest, RunLedger, RunState, VerificationState
from loom.execution.models import PlanProposal, plan_hash_for
from loom.execution.nextflow_runner import LAUNCH_JSON, LAUNCH_LOCK
from loom.execution.outputs import verify_outputs
from loom.execution.plan_store import PlanStore
from loom.execution.recovery import recover_session
from loom.execution.service import PlanService
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore
from tests.conftest import FakeLLM
from tests.support.fake_step_runner import FakeStepRunner, analysis_yaml, materialize_outputs
from tests.test_nextflow_cancel import (
    SLEEP,
    alive,
    kill_quiet,
    spawn_detached,
    wait_dead,
    write_launch,
)
from tests.test_plan_wiring import agent_config, write_registry

SESSION_ID = "s1"
PROPOSAL = {"goal": "QC", "steps": [{"id": "step-a", "pipeline": "step-a"}]}


# --- fixtures -----------------------------------------------------------------


def recovery_session(
    tmp_path: Path,
    *,
    runtime: str | None = "agent",
    status: str | None = "running",
    runner: object | None = None,
    session_id: str = SESSION_ID,
    **overrides: object,
):
    """A session service over a tmp registry, with the runtime marker recorded."""
    registry = write_registry(tmp_path / "pipelines")
    config = agent_config(tmp_path, registry, **overrides)
    store = SessionStore(config.db_path)
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    (data / "s1.fastq.gz").write_bytes(b"")
    store.create_session(
        session_id,
        source="interactive",
        task_text="посчитай QC",
        data_dir=str(data),
        mode="explore",
        runtime=runtime,
    )
    if status is not None:
        store.update_status(session_id, status)
    service = SessionRunnerService(
        store,
        config,
        llm=FakeLLM([AIMessage(content="ok")]),
        step_runner=runner or FakeStepRunner(),
    )
    return config, store, service, registry


def stored_plan(service: SessionRunnerService, session_id: str = SESSION_ID, proposal=None):
    """Compile and activate a plan the way run_plan does (stored, never recompiled)."""
    plan_service = service.recovery_plan_service(session_id)
    plan = plan_service.compile_proposal(PlanProposal.model_validate(proposal or PROPOSAL))
    plan_service.save(plan)
    return plan


def work_dir_for(service: SessionRunnerService, plan, step_id: str = "step-a", attempt: int = 1):
    """The attempt work dir the executor would use for this plan."""
    base = Path(service._run_config().nextflow.work_dir).resolve()
    return (
        base
        / "agent"
        / plan.session_id
        / plan.plan_id
        / f"r{plan.revision}"
        / step_id
        / f"attempt-{attempt}"
    )


@pytest.fixture
def attributed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the OS probes: ps/proc may be unavailable in the test sandbox."""
    monkeypatch.setattr(
        "loom.execution.nextflow_runner.process_cmdline",
        lambda pid: "nextflow run demo.nf",
    )
    monkeypatch.setattr(
        "loom.execution.nextflow_runner.process_start_time", lambda pid: "start-now"
    )


def dead_ledger(store: SessionStore, owner: str = "old-owner", boot: str = "old-boot"):
    """The ledger of the boot that crashed."""
    return RunLedger(store, owner_instance_id=owner, boot_id=boot)


def backdate(store: SessionStore, *run_ids: str) -> None:
    """Make the dead boot's heartbeat stale (a real restart outlives the TTL)."""
    stale = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    for run_id in run_ids:
        store._conn.execute("UPDATE runs SET heartbeat_at = ? WHERE run_id = ?", (stale, run_id))
    store._conn.commit()


def prelaunch_record(
    store: SessionStore, plan, work_dir, *, tool_call_id: str | None = None, step=None
):
    """The write-ahead record of the dead boot: intent exists, nothing launched."""
    ledger = dead_ledger(store)
    record = ledger.prepare(
        plan,
        step or plan.steps[0],
        1,
        str(work_dir),
        InputManifest.empty(),
        tool_call_id=tool_call_id,
    )
    return record, ledger


def running_record(
    store: SessionStore, plan, work_dir, *, tool_call_id=None, pid: int = 4242, step=None
):
    record, ledger = prelaunch_record(store, plan, work_dir, tool_call_id=tool_call_id, step=step)
    ledger.mark_launch_lock(record.run_id, str(Path(work_dir) / LAUNCH_LOCK))
    ledger.mark_running(record.run_id, pid)
    return record, ledger


def recovered(store: SessionStore, run_id: str) -> RunLedger:
    """A read-only ledger over the current rows."""
    return RunLedger(store)


def record_of(store: SessionStore, run_id: str):
    return RunLedger(store).get(run_id)


def pending_of(store: SessionStore, session_id: str = SESSION_ID) -> dict:
    pending = store.get_pending(session_id)
    assert pending is not None
    return pending


def run_recovery(service: SessionRunnerService, session_id: str = SESSION_ID):
    return recover_session(service, session_id, service._owner_instance_id, service._boot_id)


def final_decider(text: str = "готово"):
    return lambda observations: ModelDecision(thought="итог", final=text)


# --- routing on the persisted runtime marker (spec §4.2) -----------------------


def test_a_resumed_agent_session_routes_on_the_runtime_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored plan does not decide the runtime: the marker does."""
    _config, store, service, _registry = recovery_session(
        tmp_path, runtime="agent", runner=FakeStepRunner(trace=True)
    )
    stored_plan(service)
    service._build_decider = lambda *args: final_decider()  # type: ignore[method-assign]

    def boom(*args, **kwargs):
        raise AssertionError("a resumed agent session must not enter the graph")

    monkeypatch.setattr(service, "_load_context", boom)
    try:
        service._execute_inner(SESSION_ID, "resume")
    finally:
        service.shutdown()

    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "done"


def test_a_stored_plan_does_not_change_the_route_of_a_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The durable manifest decides the path; a stored plan never reroutes it."""
    _config, _store, service, _registry = recovery_session(tmp_path)
    stored_plan(service)
    calls: list[str] = []
    monkeypatch.setattr(service, "_run_agent", lambda session_id: calls.append(session_id))
    try:
        service._execute_inner(SESSION_ID, "resume")
    finally:
        service.shutdown()

    assert calls == [SESSION_ID]


def test_an_explicit_manifest_routes_to_the_deterministic_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pipeline manifest is a plan, not a conversation — even with a transcript."""
    _config, _store, service, _registry = recovery_session(tmp_path)
    manifest = analysis_yaml(None, session=SESSION_ID, pipeline="step-a")
    service.store.update_task(SESSION_ID, analysis_yaml=manifest)
    calls: list[str] = []
    monkeypatch.setattr(service, "_run_agent", lambda session_id: calls.append(session_id))
    planned: list[str] = []
    monkeypatch.setattr(
        service,
        "_run_manifest",
        lambda session_id, *args, **kwargs: planned.append(session_id),
    )
    try:
        service._execute_inner(SESSION_ID, "resume")
    finally:
        service.shutdown()

    assert planned == [SESSION_ID]
    assert calls == []


def test_a_session_without_a_runtime_marker_stops_for_a_human(tmp_path: Path) -> None:
    """NULL runtime fails closed: recovery never guesses a path."""
    _config, store, service, _registry = recovery_session(tmp_path, runtime=None)

    result = run_recovery(service)
    assert result.resumed is False
    assert result.reason == "runtime_unknown"

    service._execute_inner(SESSION_ID, "resume")
    try:
        pending = pending_of(store)
        assert pending["type"] == "manual_review"
        assert json.loads(pending["content"])["reason"] == "runtime_unknown"
        assert store.get_session(SESSION_ID)["status"] == "waiting_hitl"
    finally:
        service.shutdown()


def test_a_crash_before_the_first_write_still_routes_by_the_marker(
    tmp_path: Path,
) -> None:
    """Nothing was written yet: the marker alone decides, and the drive runs."""
    _config, store, service, _registry = recovery_session(tmp_path, runtime="agent")
    calls: list[int] = []
    service._build_decider = lambda *args: (  # type: ignore[method-assign]
        lambda observations: (calls.append(1), final_decider()(""))[1]
    )
    try:
        service._execute_inner(SESSION_ID, "resume")
    finally:
        service.shutdown()

    assert calls == [1]
    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "done"


# --- the execution lease -------------------------------------------------------


def test_two_services_cannot_drive_one_session(tmp_path: Path) -> None:
    """The lease, not the in-memory future map, is what keeps one driver."""
    config, store, service_a, _registry = recovery_session(tmp_path)
    assert store.claim_execution(SESSION_ID, "foreign", "foreign-boot", 300) is True
    service_b = SessionRunnerService(store, config, step_runner=FakeStepRunner())
    calls: list[int] = []
    service_b._build_decider = lambda *args: (  # type: ignore[method-assign]
        lambda observations: (calls.append(1), final_decider()(""))[1]
    )
    try:
        result = run_recovery(service_b)
        assert result.resumed is False
        assert result.reason == "lease_held"

        service_b._execute_inner(SESSION_ID, "resume")
    finally:
        service_a.shutdown()
        service_b.shutdown()

    assert calls == []
    # The foreign owner still holds the session: nothing was driven or written.
    assert store.get_session(SESSION_ID)["status"] == "running"


# --- adoption and ownership ----------------------------------------------------


def test_recovery_adopts_open_runs_of_a_dead_boot_and_records_the_old_owner(
    tmp_path: Path,
) -> None:
    _config, store, service, _registry = recovery_session(tmp_path)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record, _dead = prelaunch_record(store, plan, work_dir)
    backdate(store, record.run_id)

    result = run_recovery(service)
    assert result.resumed is True

    adopted = record_of(store, record.run_id)
    assert adopted.owner_instance_id == service._owner_instance_id
    assert adopted.boot_id == service._boot_id
    events = [
        json.loads(event["payload"])
        for event in store.get_events(SESSION_ID)
        if event["kind"] == "run_adopted"
    ]
    assert len(events) == 1
    assert events[0]["previous_owner"] == "old-owner"
    assert events[0]["previous_boot_id"] == "old-boot"
    assert events[0]["run_id"] == record.run_id


def test_recovery_never_adopts_a_fresh_heartbeat(tmp_path: Path) -> None:
    """A possibly live owner is left alone: no adoption, no launch, HITL."""
    _config, store, service, _registry = recovery_session(tmp_path)
    plan = stored_plan(service)
    # A running record carries a fresh heartbeat (mark_running sets it), which
    # is exactly what makes the old owner possibly alive.
    record, _dead = running_record(store, plan, work_dir_for(service, plan))

    result = run_recovery(service)

    assert result.resumed is False
    assert result.reason == "stale_owner"
    assert record_of(store, record.run_id).owner_instance_id == "old-owner"
    pending = pending_of(store)
    assert pending["type"] == "manual_review"
    assert json.loads(pending["content"])["reason"] == "run_interrupted"


# --- the stored plan is loaded, never recompiled -------------------------------


def test_recovery_loads_the_stored_plan_and_never_recompiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config, store, service, _registry = recovery_session(tmp_path)
    plan = stored_plan(service)
    record, _dead = prelaunch_record(store, plan, work_dir_for(service, plan))
    backdate(store, record.run_id)

    def boom(*args, **kwargs):
        raise AssertionError("recovery must never recompile a stored plan")

    monkeypatch.setattr(PlanService, "compile_proposal", boom)
    monkeypatch.setattr(PlanService, "compile_chain", boom)
    monkeypatch.setattr(PlanService, "compile_single", boom)

    result = run_recovery(service)
    assert result.resumed is True

    stored = PlanStore(store).load(plan.plan_id, plan.revision)
    assert stored.plan_hash == plan.plan_hash == plan_hash_for(stored)
    records = RunLedger(store).runs_for_session(SESSION_ID)
    assert records
    assert {(item.plan_id, item.revision) for item in records} == {(plan.plan_id, plan.revision)}


# --- spec §4.6: one open record at a time --------------------------------------


def test_a_prelaunch_record_without_a_side_effect_is_retried_in_the_same_attempt(
    tmp_path: Path,
) -> None:
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record, _dead = prelaunch_record(store, plan, work_dir)
    backdate(store, record.run_id)

    result = run_recovery(service)

    assert result.resumed is True
    assert [call["run_id"] for call in runner.calls] == [record.run_id]
    assert [Path(call["work_dir"]) for call in runner.calls] == [work_dir]
    settled = record_of(store, record.run_id)
    assert settled.attempt == 1
    assert settled.state is RunState.SUCCEEDED
    assert settled.exit_code == 0


def test_a_prelaunch_record_with_leftover_artifacts_pauses_instead_of_succeeding(
    tmp_path: Path,
) -> None:
    """Stale outputs must never be adopted as the result of an unlaunched attempt."""
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    work_dir.mkdir(parents=True)
    (work_dir / "trace.txt").write_text("stale\n", encoding="utf-8")
    record, _dead = prelaunch_record(store, plan, work_dir)
    backdate(store, record.run_id)

    result = run_recovery(service)

    assert result.resumed is False
    assert result.reason == "interrupted_run"
    assert runner.calls == []
    pending = pending_of(store)
    assert pending["type"] == "interrupted_run"
    assert record_of(store, record.run_id).state is RunState.PRELAUNCH


def test_a_launch_lock_without_a_pid_is_interrupted_and_never_relaunched(
    tmp_path: Path,
) -> None:
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    work_dir.mkdir(parents=True)
    (work_dir / LAUNCH_LOCK).write_text("", encoding="utf-8")
    record, _dead = prelaunch_record(store, plan, work_dir)
    backdate(store, record.run_id)

    result = run_recovery(service)

    assert result.resumed is False
    assert result.reason == "interrupted_run"
    assert runner.calls == []
    assert (work_dir / LAUNCH_LOCK).exists()


def test_an_unparseable_launch_record_is_interrupted_and_never_relaunched(
    tmp_path: Path,
) -> None:
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    work_dir.mkdir(parents=True)
    (work_dir / LAUNCH_JSON).write_text("{not json", encoding="utf-8")
    record, _dead = running_record(store, plan, work_dir)
    backdate(store, record.run_id)

    result = run_recovery(service)

    assert result.resumed is False
    assert result.reason == "interrupted_run"
    assert runner.calls == []
    # Unparseable metadata is kept: it is the only record of a possible process.
    assert (work_dir / LAUNCH_JSON).exists()


def test_a_live_run_yields_interrupted_run_without_a_second_process(
    tmp_path: Path, attributed
) -> None:
    pid = spawn_detached(SLEEP)
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record, _dead = running_record(store, plan, work_dir, pid=pid)
    write_launch(work_dir, pid, run_id=record.run_id)
    backdate(store, record.run_id)
    try:
        result = run_recovery(service)

        assert result.resumed is False
        assert result.reason == "interrupted_run"
        pending = pending_of(store)
        assert pending["type"] == "interrupted_run"
        content = json.loads(pending["content"])
        assert content["run_id"] == record.run_id
        assert content["liveness"] == "live"
        assert runner.calls == []
        assert alive(pid)
        assert store.get_session(SESSION_ID)["status"] == "waiting_hitl"
    finally:
        kill_quiet(pid)


def test_a_finished_run_with_a_recorded_exit_code_is_completed_without_relaunch(
    tmp_path: Path, attributed
) -> None:
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    materialize_outputs(plan.steps[0], work_dir)
    record, _dead = running_record(store, plan, work_dir, pid=999_999)
    write_launch(work_dir, 999_999, run_id=record.run_id, start_time="start-gone")
    store._conn.execute("UPDATE runs SET exit_code = 0 WHERE run_id = ?", (record.run_id,))
    store._conn.commit()
    backdate(store, record.run_id)

    result = run_recovery(service)

    assert result.resumed is True
    settled = record_of(store, record.run_id)
    assert settled.state is RunState.SUCCEEDED
    assert settled.verification_state is VerificationState.VERIFIED
    assert settled.output_hashes_frozen is True
    assert runner.calls == []


def test_a_finished_run_with_a_lost_exit_code_is_verified_without_exit_code(
    tmp_path: Path, attributed
) -> None:
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    materialize_outputs(plan.steps[0], work_dir)
    record, _dead = running_record(store, plan, work_dir, pid=999_999)
    write_launch(work_dir, 999_999, run_id=record.run_id, start_time="start-gone")
    backdate(store, record.run_id)

    result = run_recovery(service)

    assert result.resumed is False
    assert result.reason == "verified_without_exit_code"
    settled = record_of(store, record.run_id)
    assert settled.state is RunState.VERIFIED_WITHOUT_EXIT_CODE
    assert settled.exit_code is None
    pending = pending_of(store)
    assert pending["type"] == "verified_without_exit_code"
    assert json.loads(pending["content"])["run_id"] == record.run_id
    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "waiting_hitl"
    assert service._done_gate(SESSION_ID) is not None


def test_a_running_record_with_verified_outputs_and_exit_zero_is_completed(
    tmp_path: Path,
) -> None:
    """Outputs ready while the record is still running: verify, never relaunch."""
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    materialize_outputs(plan.steps[0], work_dir)
    record, _dead = running_record(store, plan, work_dir, pid=999_999)
    store._conn.execute("UPDATE runs SET exit_code = 0 WHERE run_id = ?", (record.run_id,))
    store._conn.commit()
    backdate(store, record.run_id)

    result = run_recovery(service)

    assert result.resumed is True
    assert record_of(store, record.run_id).state is RunState.SUCCEEDED
    assert runner.calls == []


# --- HITL routes: interrupted_run ---------------------------------------------


def test_approving_an_interrupted_run_requires_a_confirmed_dead_process(
    tmp_path: Path, attributed
) -> None:
    pid = spawn_detached(SLEEP)
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record, _dead = running_record(store, plan, work_dir, pid=pid)
    write_launch(work_dir, pid, run_id=record.run_id)
    backdate(store, record.run_id)
    assert run_recovery(service).reason == "interrupted_run"
    try:
        with pytest.raises(ValueError, match="may still be alive"):
            service.approve(SESSION_ID, "interrupted_run")
        assert record_of(store, record.run_id).state is RunState.RUNNING
        assert alive(pid)
    finally:
        kill_quiet(pid)

    # The process is gone: the explicit route settles the record and continues.
    service.approve(SESSION_ID, "interrupted_run")
    service.wait(SESSION_ID, timeout=5)
    try:
        settled = record_of(store, record.run_id)
        assert settled.state is RunState.FAILED
        assert settled.state not in (RunState.SUCCEEDED, RunState.ACCEPTED_WITHOUT_EXIT_CODE)
        assert store.get_pending(SESSION_ID) is None
        assert store.get_session(SESSION_ID)["status"] != "waiting_hitl"
    finally:
        service.shutdown()


def test_cancelling_an_interrupted_run_kills_the_process_and_clears_the_lock(
    tmp_path: Path, attributed
) -> None:
    pid = spawn_detached(SLEEP)
    _config, store, service, _registry = recovery_session(tmp_path)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record, _dead = running_record(store, plan, work_dir, pid=pid)
    write_launch(work_dir, pid, run_id=record.run_id)
    backdate(store, record.run_id)
    assert run_recovery(service).reason == "interrupted_run"
    try:
        service.reject(SESSION_ID, "interrupted_run", "останови")

        assert wait_dead(pid)
        assert not (work_dir / LAUNCH_JSON).exists()
        assert not (work_dir / LAUNCH_LOCK).exists()
        assert record_of(store, record.run_id).state is RunState.CANCELLED
        assert store.get_session(SESSION_ID)["status"] == "cancelled"
        assert store.get_pending(SESSION_ID) is None
        actions = [row["action"] for row in store.list_audit(session_id=SESSION_ID)]
        assert "cancel_run" in actions
    finally:
        kill_quiet(pid)
        service.shutdown()


# --- HITL routes: verified_without_exit_code ----------------------------------


def _verified_without_exit_code(store: SessionStore, plan, work_dir):
    record, ledger = running_record(store, plan, work_dir, pid=999_999)
    materialize_outputs(plan.steps[0], work_dir)
    verification = verify_outputs(plan.steps[0], work_dir)
    ledger.freeze_outputs(record.run_id, verification.hashes)
    ledger.mark_verification(record.run_id, VerificationState.VERIFIED)
    ledger.finish(record.run_id, RunState.VERIFIED_WITHOUT_EXIT_CODE)
    backdate(store, record.run_id)
    return record


def test_verified_without_exit_code_waits_for_a_human_decision(tmp_path: Path) -> None:
    _config, store, service, _registry = recovery_session(tmp_path)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record = _verified_without_exit_code(store, plan, work_dir)

    result = run_recovery(service)

    assert result.resumed is False
    assert result.reason == "verified_without_exit_code"
    pending = pending_of(store)
    assert pending["type"] == "verified_without_exit_code"
    assert json.loads(pending["content"])["run_id"] == record.run_id
    assert record_of(store, record.run_id).state is RunState.VERIFIED_WITHOUT_EXIT_CODE
    assert service._done_gate(SESSION_ID) is not None
    assert store.get_session(SESSION_ID)["status"] == "waiting_hitl"


def test_accepting_a_verified_run_without_an_exit_code_is_terminal_and_audited(
    tmp_path: Path,
) -> None:
    _config, store, service, _registry = recovery_session(tmp_path)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record = _verified_without_exit_code(store, plan, work_dir)
    assert run_recovery(service).reason == "verified_without_exit_code"

    service.approve(
        SESSION_ID,
        "verified_without_exit_code",
        {"accept_unverified_exit": True, "run_id": record.run_id},
    )
    service.wait(SESSION_ID, timeout=5)
    try:
        accepted = record_of(store, record.run_id)
        assert accepted.state is RunState.ACCEPTED_WITHOUT_EXIT_CODE
        assert accepted.exit_code is None
        audits = [
            row
            for row in store.list_audit(session_id=SESSION_ID)
            if row["action"] == "accept_without_exit_code"
        ]
        assert audits and audits[-1]["actor"] == service.config.actor
        events = [event["kind"] for event in store.get_events(SESSION_ID)]
        assert "run_accepted_without_exit_code" in events
        assert store.get_pending(SESSION_ID) is None
    finally:
        service.shutdown()


def test_accepting_without_the_explicit_flag_is_refused(tmp_path: Path) -> None:
    _config, store, service, _registry = recovery_session(tmp_path)
    plan = stored_plan(service)
    record = _verified_without_exit_code(store, plan, work_dir_for(service, plan))
    assert run_recovery(service).reason == "verified_without_exit_code"

    try:
        with pytest.raises(ValueError, match="accept_unverified_exit"):
            service.approve(SESSION_ID, "verified_without_exit_code", {})
        assert record_of(store, record.run_id).state is RunState.VERIFIED_WITHOUT_EXIT_CODE
    finally:
        service.shutdown()


# --- cancel and shutdown -------------------------------------------------------


def test_after_adoption_shutdown_stops_a_process_of_the_previous_boot(
    tmp_path: Path, attributed
) -> None:
    pid = spawn_detached(SLEEP)
    _config, store, service, _registry = recovery_session(tmp_path)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record, _dead = running_record(store, plan, work_dir, pid=pid)
    write_launch(work_dir, pid, run_id=record.run_id)
    backdate(store, record.run_id)
    try:
        assert run_recovery(service).reason == "interrupted_run"
        assert record_of(store, record.run_id).owner_instance_id == service._owner_instance_id

        service.shutdown(wait=False)

        assert wait_dead(pid)
        assert record_of(store, record.run_id).state is RunState.CANCELLED
    finally:
        kill_quiet(pid)


def test_shutdown_uses_owned_ledger_rows_not_the_in_memory_run_ids(
    tmp_path: Path, attributed
) -> None:
    """A restart has no live handle: the durable record is what shutdown acts on."""
    pid = spawn_detached(SLEEP)
    _config, store, service, _registry = recovery_session(tmp_path)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record, ledger = running_record(store, plan, work_dir, pid=pid)
    write_launch(work_dir, pid, run_id=record.run_id)
    # The row belongs to THIS process, but no handle was registered (a restart
    # would have none): only the ledger can find it.
    ledger.release_owner(record.run_id)
    assert ledger.claim_owner(record.run_id, service._owner_instance_id, service._boot_id)
    assert service._active_run_ids == {}
    try:
        service.shutdown(wait=False)

        assert wait_dead(pid)
        assert record_of(store, record.run_id).state is RunState.CANCELLED
    finally:
        kill_quiet(pid)


def test_shutdown_never_kills_a_foreign_live_owner(tmp_path: Path, attributed) -> None:
    pid = spawn_detached(SLEEP)
    _config, store, service, _registry = recovery_session(tmp_path)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    foreign = dead_ledger(store, owner="foreign", boot="foreign-boot")
    record = foreign.prepare(plan, plan.steps[0], 1, str(work_dir), InputManifest.empty())
    foreign.mark_launch_lock(record.run_id, str(work_dir / LAUNCH_LOCK))
    foreign.mark_running(record.run_id, pid)
    write_launch(work_dir, pid, run_id=record.run_id)
    assert store.claim_execution(SESSION_ID, "foreign", "foreign-boot", 300) is True
    try:
        assert run_recovery(service).reason == "lease_held"

        service.shutdown(wait=False)

        assert alive(pid)
        assert record_of(store, record.run_id).state is RunState.RUNNING
    finally:
        kill_quiet(pid)


def test_cancel_work_dir_stops_an_owned_orphan_after_a_restart(tmp_path: Path, attributed) -> None:
    """The durable launch record is enough: no in-process handle is needed."""
    pid = spawn_detached(SLEEP)
    _config, store, service, _registry = recovery_session(tmp_path)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record, _dead = running_record(store, plan, work_dir, pid=pid)
    write_launch(work_dir, pid, run_id=record.run_id)
    backdate(store, record.run_id)
    assert run_recovery(service).reason == "interrupted_run"
    try:
        assert service.cancel_run(SESSION_ID, record.run_id, actor="operator") is not None

        assert wait_dead(pid)
        assert not (work_dir / LAUNCH_JSON).exists()
        assert record_of(store, record.run_id).state is RunState.CANCELLED
    finally:
        kill_quiet(pid)
        service.shutdown()


def test_a_refused_session_record_is_not_an_operator_cancel(tmp_path: Path) -> None:
    """6c: a refused session's CANCELLED/session_aborted row is not a cancel."""
    _config, store, service, _registry = recovery_session(tmp_path, status="refused")
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record, ledger = prelaunch_record(store, plan, work_dir)
    ledger.finish(
        record.run_id,
        RunState.CANCELLED,
        result={"error_code": "session_aborted", "error": "the input changed"},
    )

    result = run_recovery(service)

    assert result.resumed is False
    assert result.reason == "terminal"
    assert store.get_pending(SESSION_ID) is None
    assert record_of(store, record.run_id).state is RunState.CANCELLED
    kinds = [event["kind"] for event in store.get_events(SESSION_ID)]
    assert "run_cancelled" not in kinds
    assert "hitl_pending" not in kinds
    assert store.get_session(SESSION_ID)["status"] == "refused"


def test_an_unkillable_timeout_record_is_adopted_and_cancelled(tmp_path: Path, attributed) -> None:
    """The open INTERRUPTED record of a timeout that could not reap is adoptable."""
    pid = spawn_detached(SLEEP)
    _config, store, service, _registry = recovery_session(tmp_path)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record, ledger = running_record(store, plan, work_dir, pid=pid)
    ledger.finish(
        record.run_id,
        RunState.INTERRUPTED,
        result={"error_code": "timeout_unkillable", "error": "the run could not be killed"},
    )
    write_launch(work_dir, pid, run_id=record.run_id)
    backdate(store, record.run_id)
    try:
        result = run_recovery(service)
        assert result.reason == "interrupted_run"
        assert record_of(store, record.run_id).owner_instance_id == service._owner_instance_id

        service.cancel_run(SESSION_ID, record.run_id, actor="operator")

        assert wait_dead(pid)
        assert record_of(store, record.run_id).state is RunState.CANCELLED
    finally:
        kill_quiet(pid)
        service.shutdown()


# --- the transcript is answered from the ledger, before any model call --------


def _succeeded_record(store: SessionStore, plan, work_dir, *, tool_call_id: str | None, step=None):
    step = step or plan.steps[0]
    record, ledger = prelaunch_record(store, plan, work_dir, tool_call_id=tool_call_id, step=step)
    ledger.mark_launch_lock(record.run_id, str(Path(work_dir) / LAUNCH_LOCK))
    ledger.mark_running(record.run_id, 4242)
    materialize_outputs(step, work_dir)
    # Task 9: a verified success must have its trace on disk for provenance.
    (Path(work_dir) / "trace.txt").write_text(
        "task_id\tprocess\tstatus\n1\tSTEP-A\tCOMPLETED\n", encoding="utf-8"
    )
    verification = verify_outputs(step, work_dir)
    ledger.freeze_outputs(record.run_id, verification.hashes)
    ledger.mark_verification(record.run_id, VerificationState.VERIFIED)
    ledger.finish(record.run_id, RunState.SUCCEEDED, exit_code=0)
    return record


def test_recovery_answers_a_missing_tool_answer_of_a_terminal_session(
    tmp_path: Path,
) -> None:
    _config, store, service, _registry = recovery_session(tmp_path, status="done")
    plan = stored_plan(service)
    record = _succeeded_record(store, plan, work_dir_for(service, plan), tool_call_id="call-1")
    TranscriptStore(store).append_many(
        SESSION_ID,
        [
            TranscriptEntry(role="user", content="посчитай QC"),
            TranscriptEntry(
                role="assistant",
                content="запускаю",
                tool_calls=({"id": "call-1", "name": "run_plan", "args": {"proposal": PROPOSAL}},),
            ),
        ],
    )

    result = run_recovery(service)

    assert result.resumed is False
    assert result.reason == "terminal"
    answers = [
        entry
        for entry in TranscriptStore(store).load(SESSION_ID)
        if entry.role == "tool" and entry.tool_call_id == "call-1"
    ]
    assert len(answers) == 1
    assert "reconciled from the run ledger" in answers[0].content
    assert record.run_id in answers[0].content
    assert store.get_session(SESSION_ID)["status"] == "done"


def test_a_resumed_agent_drive_reconciles_the_transcript_without_duplicating_the_run(
    tmp_path: Path,
) -> None:
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    _succeeded_record(store, plan, work_dir_for(service, plan), tool_call_id="call-1")
    TranscriptStore(store).append_many(
        SESSION_ID,
        [
            TranscriptEntry(role="user", content="посчитай QC"),
            TranscriptEntry(
                role="assistant",
                content="запускаю",
                tool_calls=({"id": "call-1", "name": "run_plan", "args": {"proposal": PROPOSAL}},),
            ),
        ],
    )
    service._build_decider = lambda *args: final_decider()  # type: ignore[method-assign]
    try:
        service._execute_inner(SESSION_ID, "resume")
    finally:
        service.shutdown()

    assert runner.calls == []
    answers = [
        entry
        for entry in TranscriptStore(store).load(SESSION_ID)
        if entry.role == "tool" and entry.tool_call_id == "call-1"
    ]
    assert answers and "reconciled from the run ledger" in answers[0].content
    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "done"


# --- the Task 7 carry-over: persist the lineage root BEFORE executing ---------


class _Crash(BaseException):
    """Simulated process death: not an Exception, so no handler swallows it."""


def test_a_crash_between_saving_the_plan_and_launching_it_resumes_without_a_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The root pointer is durable BEFORE the side effect (Task 7 carry-over).

    The drive dies right after PlanStore.save and before the first write-ahead
    record. A resumed drive must project the saved plan from the ledger, launch
    it exactly once and never recompile it.
    """
    registry = write_registry(tmp_path / "pipelines")
    config = agent_config(tmp_path, registry)
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    (data / "s1.fastq.gz").write_bytes(b"")
    store = SessionStore(config.db_path)
    store.create_session(
        SESSION_ID,
        source="interactive",
        task_text="посчитай QC",
        data_dir=str(data),
        mode="explore",
        runtime="agent",
    )
    store.update_status(SESSION_ID, "running")
    # Task 9: a verified run must leave its trace, so the resumed launch writes one.
    runner = FakeStepRunner(trace=True)
    first = SessionRunnerService(
        store,
        config,
        llm=FakeLLM([AIMessage(content="ok")]),
        step_runner=runner,
    )
    model = ScriptedModel(
        [
            AIMessage(
                content="запускаю QC",
                tool_calls=[{"name": "run_plan", "args": {"proposal": PROPOSAL}, "id": "call-1"}],
            ),
            AIMessage(content="QC запущен"),
        ]
    )
    monkeypatch.setattr("loom.llm.factory.get_llm", lambda **kwargs: model)

    def crash(*args, **kwargs):
        raise _Crash("the process died between save and launch")

    monkeypatch.setattr(PlanService, "execute_with_repairs", crash)
    try:
        with pytest.raises(_Crash):
            first._execute_inner(SESSION_ID, "start")
    finally:
        first.shutdown()

    # The plan is stored and its ROOT pointer is durable BEFORE any execution.
    plan = PlanStore(store).active_for_session(SESSION_ID)
    assert plan is not None
    stored = store.get_fact(SESSION_ID, "agent_state") or {}
    assert stored["plan"] == {"plan_id": plan.plan_id, "revision": plan.revision}
    assert RunLedger(store).runs_for_session(SESSION_ID) == []
    assert runner.calls == []

    monkeypatch.undo()
    monkeypatch.setattr("loom.llm.factory.get_llm", lambda **kwargs: model)
    second = SessionRunnerService(store, config, step_runner=runner)
    try:
        second._execute_inner(SESSION_ID, "resume")
    finally:
        second.shutdown()

    # Exactly one launch of the SAME stored plan, and a truthful session outcome.
    assert len(runner.calls) == 1
    records = RunLedger(store).runs_for_session(SESSION_ID)
    assert [(item.plan_id, item.revision) for item in records] == [(plan.plan_id, plan.revision)]
    assert records[0].state is RunState.SUCCEEDED
    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "done"
    answers = [
        entry
        for entry in TranscriptStore(store).load(SESSION_ID)
        if entry.role == "tool" and entry.tool_call_id == "call-1"
    ]
    assert answers and "reconciled from the run ledger" in answers[0].content


class ScriptedModel:
    """A chat model answering a scripted list; every history must be valid."""

    def __init__(self, responses: list[AIMessage]) -> None:
        self.responses = list(responses)
        self.seen: list[list[object]] = []

    def bind_tools(self, tools: list[dict[str, object]]) -> ScriptedModel:
        return self

    def invoke(self, messages: list[object]) -> AIMessage:
        from tests.test_runner_agent import assert_provider_valid

        assert_provider_valid(messages)
        self.seen.append(list(messages))
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


def test_corrupt_launch_metadata_needs_an_explicit_dead_assertion(tmp_path: Path) -> None:
    """Unparseable metadata is HITL: only a human assertion can settle it.

    The durable record cannot attribute the process, so neither approve nor
    cancel may claim it is gone on their own. The operator asserts it, the
    assertion is audited, and the attempt is recorded failed -- never a success.
    """
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    work_dir.mkdir(parents=True)
    (work_dir / LAUNCH_JSON).write_text("{not json", encoding="utf-8")
    record, _dead = running_record(store, plan, work_dir)
    backdate(store, record.run_id)
    assert run_recovery(service).reason == "interrupted_run"
    service._build_decider = lambda *args: final_decider()  # type: ignore[method-assign]
    try:
        with pytest.raises(ValueError, match="may still be alive"):
            service.approve(SESSION_ID, "interrupted_run")

        service.approve(SESSION_ID, "interrupted_run", {"process_dead": True})
        service.wait(SESSION_ID, timeout=5)

        assert record_of(store, record.run_id).state is RunState.FAILED
        assert not (work_dir / LAUNCH_JSON).exists()
        actions = [row["action"] for row in store.list_audit(session_id=SESSION_ID)]
        assert "run.process_dead_asserted" in actions
    finally:
        service.shutdown()


# --- fix round 1: spec 4.6 branches that must not pause -----------------------


def test_a_finished_run_with_unverifiable_outputs_is_resumed_in_the_same_attempt(
    tmp_path: Path, attributed
) -> None:
    """Spec 4.6: known exit code + unverifiable outputs -> -resume, same attempt.

    The process finished (the launch record is dead) and its exit code 0 is
    durable, but a declared output is missing. The same attempt is resumed in the
    same work dir (Nextflow -resume): no new attempt, no new RunRecord and no
    recompile. The resumed attempt produces the output, so the record is settled
    from the verified evidence.
    """
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record, _dead = running_record(store, plan, work_dir, pid=999_999)
    write_launch(work_dir, 999_999, run_id=record.run_id, start_time="start-gone")
    store._conn.execute("UPDATE runs SET exit_code = 0 WHERE run_id = ?", (record.run_id,))
    store._conn.commit()
    backdate(store, record.run_id)
    assert not (work_dir / "results").exists()

    result = run_recovery(service)

    assert result.resumed is True
    assert [(call["run_id"], call["resume"]) for call in runner.calls] == [(record.run_id, True)]
    assert [Path(call["work_dir"]) for call in runner.calls] == [work_dir]
    settled = record_of(store, record.run_id)
    assert settled.attempt == 1
    assert settled.state is RunState.SUCCEEDED
    assert settled.verification_state is VerificationState.VERIFIED
    assert settled.output_hashes_frozen is True
    # One attempt, one record, the same stored plan: nothing was recompiled.
    records = RunLedger(store).runs_for_session(SESSION_ID)
    assert [item.run_id for item in records] == [record.run_id]
    assert PlanStore(store).active_for_session(SESSION_ID).plan_id == plan.plan_id


def test_a_resumed_attempt_that_still_cannot_verify_pauses_for_a_human(
    tmp_path: Path, attributed
) -> None:
    """Still unverifiable after -resume: a human decides, never a stale success."""
    runner = FakeStepRunner(empty=frozenset({"step-a"}))
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record, _dead = running_record(store, plan, work_dir, pid=999_999)
    write_launch(work_dir, 999_999, run_id=record.run_id, start_time="start-gone")
    store._conn.execute("UPDATE runs SET exit_code = 0 WHERE run_id = ?", (record.run_id,))
    store._conn.commit()
    backdate(store, record.run_id)

    result = run_recovery(service)

    assert result.resumed is False
    assert result.reason == "interrupted_run"
    assert [(call["run_id"], call["resume"]) for call in runner.calls] == [(record.run_id, True)]
    assert record_of(store, record.run_id).state is RunState.RUNNING
    pending = pending_of(store)
    assert pending["type"] == "interrupted_run"
    assert json.loads(pending["content"])["run_id"] == record.run_id


def test_a_running_record_without_a_pid_or_lock_is_retried_when_the_dir_is_clean(
    tmp_path: Path,
) -> None:
    """Spec 4.6: running without pid and lock is a safe retry when nothing ran."""
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record, _dead = running_record(store, plan, work_dir, pid=999_999)
    store._conn.execute("UPDATE runs SET pid = NULL WHERE run_id = ?", (record.run_id,))
    store._conn.commit()
    backdate(store, record.run_id)

    result = run_recovery(service)

    assert result.resumed is True
    assert [(call["run_id"], call["resume"]) for call in runner.calls] == [(record.run_id, False)]
    settled = record_of(store, record.run_id)
    assert settled.attempt == 1
    assert settled.state is RunState.SUCCEEDED
    assert [item.run_id for item in RunLedger(store).runs_for_session(SESSION_ID)] == [
        record.run_id
    ]


def test_a_running_record_without_a_pid_or_lock_but_with_artifacts_pauses(
    tmp_path: Path,
) -> None:
    """Leftover artifacts are never a stale success: the human decides."""
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    work_dir.mkdir(parents=True)
    (work_dir / "trace.txt").write_text("stale\n", encoding="utf-8")
    record, _dead = running_record(store, plan, work_dir, pid=999_999)
    store._conn.execute("UPDATE runs SET pid = NULL WHERE run_id = ?", (record.run_id,))
    store._conn.commit()
    backdate(store, record.run_id)

    result = run_recovery(service)

    assert result.resumed is False
    assert result.reason == "interrupted_run"
    assert runner.calls == []
    assert record_of(store, record.run_id).state is RunState.RUNNING


def test_a_terminal_session_without_a_runtime_marker_is_not_paused(tmp_path: Path) -> None:
    """A terminal status wins over a missing marker: never a late HITL pause."""
    _config, store, service, _registry = recovery_session(tmp_path, runtime=None, status="done")

    result = run_recovery(service)

    assert result.resumed is False
    assert result.reason == "terminal"
    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "done"
    assert store.get_pending(SESSION_ID) is None
    assert "hitl_pending" not in [event["kind"] for event in store.get_events(SESSION_ID)]


# --- whole-branch review fix: already-frozen outputs and partially run plans --


def _frozen_running_record(
    store: SessionStore, plan, work_dir, *, tool_call_id=None, exit_code=None
):
    """A RUNNING record whose outputs were frozen before the process died.

    The executor freezes the hashes in one transaction and finishes in another;
    a kill in between leaves exactly this state (spec 4.6 "outputs are ready,
    the record is still running"). The runner already removed its launch files.
    """
    record, ledger = running_record(store, plan, work_dir, tool_call_id=tool_call_id, pid=999_999)
    materialize_outputs(plan.steps[0], work_dir)
    verification = verify_outputs(plan.steps[0], work_dir)
    ledger.freeze_outputs(record.run_id, verification.hashes)
    if exit_code is not None:
        store._conn.execute(
            "UPDATE runs SET exit_code = ? WHERE run_id = ?", (exit_code, record.run_id)
        )
        store._conn.commit()
    backdate(store, record.run_id)
    return record


def test_a_running_record_with_frozen_hashes_settles_without_a_second_freeze(
    tmp_path: Path,
) -> None:
    """A kill between freeze_outputs and finish must not fail the recovery.

    The hashes are already frozen, so freezing them again raises RunStateError
    and the session would fail with the record stuck open forever. Recovery must
    settle it as verified_without_exit_code and pause for a human.
    """
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record = _frozen_running_record(store, plan, work_dir, tool_call_id="call-1")
    TranscriptStore(store).append_many(
        SESSION_ID,
        [
            TranscriptEntry(role="user", content="посчитай QC"),
            TranscriptEntry(
                role="assistant",
                content="запускаю",
                tool_calls=({"id": "call-1", "name": "run_plan", "args": {"proposal": PROPOSAL}},),
            ),
        ],
    )

    result = run_recovery(service)

    assert result.resumed is False
    assert result.reason == "verified_without_exit_code"
    settled = record_of(store, record.run_id)
    assert settled.state is RunState.VERIFIED_WITHOUT_EXIT_CODE
    assert settled.exit_code is None
    assert settled.output_hashes_frozen is True
    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "waiting_hitl"
    assert runner.calls == []
    answers = [
        entry
        for entry in TranscriptStore(store).load(SESSION_ID)
        if entry.role == "tool" and entry.tool_call_id == "call-1"
    ]
    assert answers and "reconciled from the run ledger" in answers[0].content


def test_a_running_record_with_frozen_hashes_and_exit_zero_succeeds_without_a_freeze(
    tmp_path: Path,
) -> None:
    """A recorded exit 0 with frozen, verifying outputs finishes without a freeze."""
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record = _frozen_running_record(store, plan, work_dir, exit_code=0)
    frozen = record_of(store, record.run_id).outputs

    result = run_recovery(service)

    assert result.resumed is True
    settled = record_of(store, record.run_id)
    assert settled.state is RunState.SUCCEEDED
    assert settled.verification_state is VerificationState.VERIFIED
    assert settled.exit_code == 0
    # The frozen hashes were kept: nothing was re-hashed or re-frozen.
    assert settled.outputs == frozen
    assert runner.calls == []


PARTIAL_PROPOSAL = {
    "goal": "two steps",
    "steps": [
        {"id": "step-a", "pipeline": "step-a"},
        {
            "id": "step-b",
            "pipeline": "step-b",
            "needs": ["step-a"],
            "inputs": {"in": "$steps.step-a.out"},
        },
    ],
}


def test_a_partially_executed_plan_is_re_driven_for_its_missing_steps(
    tmp_path: Path,
) -> None:
    """A plan killed between two steps must run the missing one on resume.

    step-a is terminal and verified, step-b has no write-ahead record yet (the
    crash window between hashing step-a's outputs and preparing step-b). The
    resumed drive must re-drive the stored revision, launch step-b exactly once,
    and only then can the session be done with both steps in the ledger.
    """
    runner = FakeStepRunner(trace=True)
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service, proposal=PARTIAL_PROPOSAL)
    _succeeded_record(store, plan, work_dir_for(service, plan, "step-a"), tool_call_id="call-1")
    TranscriptStore(store).append_many(
        SESSION_ID,
        [
            TranscriptEntry(role="user", content="посчитай QC"),
            TranscriptEntry(
                role="assistant",
                content="запускаю",
                tool_calls=(
                    {
                        "id": "call-1",
                        "name": "run_plan",
                        "args": {"proposal": PARTIAL_PROPOSAL},
                    },
                ),
            ),
        ],
    )
    store.set_fact(
        SESSION_ID,
        "agent_state",
        {"plan": {"plan_id": plan.plan_id, "revision": plan.revision}},
    )
    service._build_decider = lambda *args: final_decider()  # type: ignore[method-assign]
    try:
        service._execute_inner(SESSION_ID, "resume")
    finally:
        service.shutdown()

    # Only the missing step launched, once, in its own attempt.
    assert [call["step"] for call in runner.calls] == ["step-b"]
    records = RunLedger(store).runs_for_session(SESSION_ID)
    by_step = {record.step_id: record for record in records}
    assert set(by_step) == {"step-a", "step-b"}
    assert by_step["step-b"].attempt == 1
    assert by_step["step-b"].state is RunState.SUCCEEDED
    assert by_step["step-b"].verification_state is VerificationState.VERIFIED
    # The synthesized answer names every step, not only the recorded one.
    answers = [
        entry
        for entry in TranscriptStore(store).load(SESSION_ID)
        if entry.role == "tool" and entry.tool_call_id == "call-1"
    ]
    assert answers and "step-a" in answers[0].content and "step-b" in answers[0].content
    # Done only with every step terminal and verified.
    assert service._done_gate(SESSION_ID) is None
    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "done"


def test_a_fully_recorded_plan_is_not_re_driven(tmp_path: Path) -> None:
    """Every step terminal: a resume answers from the ledger and launches nothing."""
    runner = FakeStepRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service, proposal=PARTIAL_PROPOSAL)
    _succeeded_record(store, plan, work_dir_for(service, plan, "step-a"), tool_call_id="call-1")
    _succeeded_record(
        store,
        plan,
        work_dir_for(service, plan, "step-b"),
        tool_call_id="call-1",
        step=plan.steps[1],
    )
    TranscriptStore(store).append_many(
        SESSION_ID,
        [
            TranscriptEntry(role="user", content="посчитай QC"),
            TranscriptEntry(
                role="assistant",
                content="запускаю",
                tool_calls=(
                    {
                        "id": "call-1",
                        "name": "run_plan",
                        "args": {"proposal": PARTIAL_PROPOSAL},
                    },
                ),
            ),
        ],
    )
    store.set_fact(
        SESSION_ID,
        "agent_state",
        {"plan": {"plan_id": plan.plan_id, "revision": plan.revision}},
    )
    service._build_decider = lambda *args: final_decider()  # type: ignore[method-assign]
    try:
        service._execute_inner(SESSION_ID, "resume")
    finally:
        service.shutdown()

    assert runner.calls == []
    answers = [
        entry
        for entry in TranscriptStore(store).load(SESSION_ID)
        if entry.role == "tool" and entry.tool_call_id == "call-1"
    ]
    assert answers and "step-a" in answers[0].content and "step-b" in answers[0].content
    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "done"


# --- whole-branch re-review P1-N2: a frozen digest is never a stale success ---


class _RewritingRunner(FakeStepRunner):
    """A resumed attempt writes bytes that differ from the frozen digest."""

    def run(self, step, inputs, token, *, run_id, work_dir, resume: bool = False):
        execution = super().run(
            step, inputs, token, run_id=run_id, work_dir=work_dir, resume=resume
        )
        if resume:
            for contract in step.outputs:
                target = Path(work_dir) / contract.glob
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("rewritten\n", encoding="utf-8")
        return execution


def test_a_frozen_record_whose_outputs_changed_is_invalidated_not_succeeded(
    tmp_path: Path, attributed
) -> None:
    """A one-shot freeze cannot be repaired by -resume: never a stale success.

    The record finished with exit 0 and its outputs were frozen; the disk then
    changed. A resume would write new bytes, but freeze_outputs is one-shot, so
    finishing SUCCEEDED would record the OLD digest next to the NEW bytes. The
    evidence is invalidated (audited) and the attempt is settled failed.
    """
    runner = _RewritingRunner()
    _config, store, service, _registry = recovery_session(tmp_path, runner=runner)
    plan = stored_plan(service)
    work_dir = work_dir_for(service, plan)
    record = _frozen_running_record(store, plan, work_dir, exit_code=0)
    frozen = record_of(store, record.run_id).outputs
    # The disk changes after the freeze: the durable digest no longer describes it.
    for contract in plan.steps[0].outputs:
        (work_dir / contract.glob).write_text("changed\n", encoding="utf-8")

    result = run_recovery(service)

    assert result.resumed is True
    settled = record_of(store, record.run_id)
    assert settled.state is RunState.FAILED
    assert settled.verification_state is VerificationState.INVALID
    assert settled.outputs == frozen  # the durable digest is never rewritten
    assert runner.calls == []  # no -resume over a one-shot freeze
    kinds = [event["kind"] for event in store.get_events(SESSION_ID)]
    assert "run_verification_invalidated" in kinds
    audit = [row["action"] for row in store.list_audit(session_id=SESSION_ID)]
    assert "verification_invalidated" in audit
