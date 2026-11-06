"""Write-ahead RunLedger: idempotency, ownership and terminal immutability (spec §4.5).

The ledger is the only record of a side effect. Every transition is guarded by
the owning instance/boot and every terminal state is final; output verification
may only be invalidated, with an audit event, never rewritten.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from loom.execution.ledger import (
    InputManifest,
    RunConflict,
    RunLedger,
    RunNotFound,
    RunOwnershipError,
    RunState,
    RunStateError,
    VerificationState,
    build_input_manifest,
    compute_idempotency_key,
)
from loom.execution.models import ExecutionPlan, PlanLimits, PlanStep, seal_plan
from loom.execution.plan_store import PlanStore
from loom.server.store import SessionStore


@pytest.fixture()
def store(tmp_path: Path) -> Generator[SessionStore, None, None]:
    s = SessionStore(str(tmp_path / "loom.db"))
    yield s
    s.close()


@pytest.fixture()
def plans(store: SessionStore) -> PlanStore:
    return PlanStore(store)


@pytest.fixture()
def ledger(store: SessionStore) -> RunLedger:
    return RunLedger(store, owner_instance_id="owner-a", boot_id="boot-a")


def make_plan(
    session_id: str = "s1",
    revision: int = 1,
    *,
    params: dict[str, Any] | None = None,
    goal: str = "assemble the genome",
) -> ExecutionPlan:
    step = PlanStep(
        id="step1",
        pipeline="demo",
        params=params if params is not None else {"min_quality": 20},
        pipeline_content_hash="0" * 64,
    )
    return seal_plan(
        session_id=session_id,
        goal=goal,
        steps=(step,),
        limits=PlanLimits(),
        revision=revision,
    )


def prepare(
    ledger: RunLedger,
    plan: ExecutionPlan,
    work_dir: Path,
    *,
    attempt: int = 1,
    idempotency_key: str | None = None,
    request: dict[str, Any] | None = None,
    tool_call_id: str | None = None,
) -> Any:
    return ledger.prepare(
        plan,
        plan.steps[0],
        attempt,
        str(work_dir),
        InputManifest.empty(),
        idempotency_key,
        request,
        tool_call_id=tool_call_id,
    )


def h(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def run_to_success(ledger: RunLedger, record: Any) -> Any:
    ledger.mark_launch_lock(record.run_id, f"{record.work_dir}/launch.lock")
    ledger.mark_running(record.run_id, 1234)
    ledger.freeze_outputs(record.run_id, {"summary": {"sha256": h("out"), "size": 5}})
    ledger.mark_verification(record.run_id, VerificationState.VERIFIED)
    return ledger.finish(record.run_id, RunState.SUCCEEDED, {"steps": ["step1"]}, 0)


def run_to_verified_without_exit(ledger: RunLedger, record: Any) -> Any:
    ledger.mark_launch_lock(record.run_id, f"{record.work_dir}/launch.lock")
    ledger.mark_running(record.run_id, 1234)
    ledger.freeze_outputs(record.run_id, {"summary": {"sha256": h("out"), "size": 5}})
    ledger.mark_verification(record.run_id, VerificationState.VERIFIED)
    return ledger.finish(record.run_id, RunState.VERIFIED_WITHOUT_EXIT_CODE, {"outputs": []}, None)


def test_prepare_is_idempotent_for_the_same_key(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)

    first = prepare(ledger, plan, tmp_path / "attempt-1")
    second = prepare(ledger, plan, tmp_path / "attempt-1")

    assert second.run_id == first.run_id
    assert second.idempotency_key == first.idempotency_key
    assert store._conn.execute("SELECT COUNT(*) AS n FROM runs").fetchone()["n"] == 1
    assert ledger.find(first.idempotency_key) == first


def test_tool_call_id_is_persisted(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)

    record = prepare(
        ledger,
        plan,
        tmp_path / "attempt-1",
        request={"tool": "run_plan"},
        tool_call_id="call-42",
    )

    assert record.tool_call_id == "call-42"
    assert ledger.get(record.run_id).tool_call_id == "call-42"
    assert json.loads(
        store._conn.execute(
            "SELECT request_json FROM runs WHERE run_id = ?", (record.run_id,)
        ).fetchone()["request_json"]
    ) == {"tool": "run_plan"}


def test_retry_with_attempt_two_keeps_attempt_one_as_history(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)

    first = prepare(ledger, plan, tmp_path / "attempt-1")
    second = prepare(ledger, plan, tmp_path / "attempt-2", attempt=2)

    assert second.run_id != first.run_id
    assert second.attempt == 2
    assert second.work_dir != first.work_dir
    assert second.idempotency_key != first.idempotency_key
    assert ledger.get(first.run_id).attempt == 1
    assert ledger.get(first.run_id).state == RunState.PRELAUNCH


def test_same_attempt_with_a_different_key_is_a_conflict(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    prepare(ledger, plan, tmp_path / "attempt-1")

    with pytest.raises(RunConflict, match="attempt"):
        prepare(ledger, plan, tmp_path / "attempt-1", idempotency_key=h("other"))


def test_recompiling_identical_logic_reuses_plan_id_and_idempotency_key(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    recompiled = make_plan()
    assert recompiled.plan_id == plan.plan_id
    manifest = InputManifest.empty()

    key = compute_idempotency_key(plan, plan.steps[0], 1, manifest)
    assert compute_idempotency_key(recompiled, recompiled.steps[0], 1, manifest) == key

    first = prepare(ledger, plan, tmp_path / "attempt-1", idempotency_key=key)
    second = ledger.prepare(
        recompiled,
        recompiled.steps[0],
        1,
        str(tmp_path / "attempt-1"),
        manifest,
        key,
        None,
    )

    assert second.run_id == first.run_id
    assert store._conn.execute("SELECT COUNT(*) AS n FROM runs").fetchone()["n"] == 1


def test_run_requires_a_saved_plan(store: SessionStore, ledger: RunLedger, tmp_path: Path) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()

    with pytest.raises(RunNotFound, match="plan"):
        prepare(ledger, plan, tmp_path / "attempt-1")
    assert store._conn.execute("SELECT COUNT(*) AS n FROM runs").fetchone()["n"] == 0


def test_work_dir_is_fixed_at_prepare(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    work_dir = tmp_path / "step1" / "attempt-1"

    record = prepare(ledger, plan, work_dir)
    ledger.mark_launch_lock(record.run_id, f"{work_dir}/launch.lock")
    ledger.mark_running(record.run_id, 99)

    assert ledger.get(record.run_id).work_dir == str(work_dir)
    # An idempotent retry cannot move the already-fixed work dir.
    again = prepare(ledger, plan, tmp_path / "elsewhere")
    assert again.work_dir == str(work_dir)


def test_foreign_owner_cannot_transition_or_finish_the_row(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    record = prepare(ledger, plan, tmp_path / "attempt-1")
    foreign = RunLedger(store, owner_instance_id="owner-b", boot_id="boot-b")

    with pytest.raises(RunOwnershipError):
        foreign.mark_launch_lock(record.run_id, f"{record.work_dir}/launch.lock")
    with pytest.raises(RunOwnershipError):
        foreign.mark_running(record.run_id, 555)
    with pytest.raises(RunOwnershipError):
        foreign.finish(record.run_id, RunState.FAILED, {"error": "no"}, 1)

    unchanged = ledger.get(record.run_id)
    assert unchanged.state == RunState.PRELAUNCH
    assert unchanged.pid is None
    assert unchanged.launch_lock is None
    # A foreign idempotent prepare returns the existing row without mutating it.
    foreign_copy = prepare(foreign, plan, tmp_path / "attempt-1")
    assert foreign_copy.run_id == record.run_id
    assert foreign_copy.owner_instance_id == "owner-a"
    assert ledger.get(record.run_id).owner_instance_id == "owner-a"


def test_terminal_row_cannot_be_overwritten_by_a_stale_prepare(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    record = prepare(ledger, plan, tmp_path / "attempt-1")
    ledger.finish(record.run_id, RunState.FAILED, {"error": "runner_failed"}, 1)
    finished_at = ledger.get(record.run_id).finished_at

    again = prepare(ledger, plan, tmp_path / "attempt-1")

    assert again.state == RunState.FAILED
    assert again.exit_code == 1
    assert again.result == {"error": "runner_failed"}
    assert again.finished_at == finished_at


def test_started_at_and_pid_are_recorded_on_running(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    record = prepare(ledger, plan, tmp_path / "attempt-1")
    assert record.started_at is None

    ledger.mark_launch_lock(record.run_id, f"{record.work_dir}/launch.lock")
    running = ledger.mark_running(record.run_id, 777)

    assert running.state == RunState.RUNNING
    assert running.pid == 777
    assert running.started_at is not None
    assert running.heartbeat_at is not None
    with pytest.raises(RunStateError, match="running"):
        ledger.mark_running(record.run_id, 778)


def test_success_requires_frozen_verified_outputs_and_exit_zero(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    record = prepare(ledger, plan, tmp_path / "attempt-1")
    ledger.mark_launch_lock(record.run_id, f"{record.work_dir}/launch.lock")
    ledger.mark_running(record.run_id, 1)

    with pytest.raises(RunStateError, match="verif"):
        ledger.finish(record.run_id, RunState.SUCCEEDED, {"ok": True}, 0)

    ledger.freeze_outputs(record.run_id, {"summary": {"sha256": h("out"), "size": 1}})
    ledger.mark_verification(record.run_id, VerificationState.VERIFIED)
    with pytest.raises(RunStateError, match="exit"):
        ledger.finish(record.run_id, RunState.SUCCEEDED, {"ok": True}, None)

    finished = ledger.finish(record.run_id, RunState.SUCCEEDED, {"ok": True}, 0)
    assert finished.state == RunState.SUCCEEDED
    assert finished.finished_at is not None
    assert finished.output_hashes_frozen is True
    assert finished.verification_state == VerificationState.VERIFIED


def test_output_hashes_are_frozen_once(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    record = prepare(ledger, plan, tmp_path / "attempt-1")
    ledger.mark_launch_lock(record.run_id, f"{record.work_dir}/launch.lock")
    ledger.mark_running(record.run_id, 1)
    ledger.freeze_outputs(record.run_id, {"summary": {"sha256": h("out"), "size": 1}})

    with pytest.raises(RunStateError, match="frozen"):
        ledger.freeze_outputs(record.run_id, {"summary": {"sha256": h("other"), "size": 1}})

    assert ledger.get(record.run_id).outputs == {"summary": {"sha256": h("out"), "size": 1}}


def test_terminal_execution_history_is_immutable(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    record = prepare(ledger, plan, tmp_path / "attempt-1")
    finished = run_to_success(ledger, record)

    for state in (RunState.FAILED, RunState.CANCELLED, RunState.SUCCEEDED):
        with pytest.raises(RunStateError, match="terminal"):
            ledger.finish(finished.run_id, state, {"late": True}, 1)
    with pytest.raises(RunStateError, match=r"terminal|running"):
        ledger.mark_running(finished.run_id, 321)
    with pytest.raises(RunStateError, match="terminal"):
        ledger.mark_launch_lock(finished.run_id, "late.lock")

    assert ledger.get(finished.run_id) == finished


def test_verification_can_be_invalidated_without_rewriting_execution_history(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    record = prepare(ledger, plan, tmp_path / "attempt-1")
    finished = run_to_success(ledger, record)
    operator = RunLedger(store)

    invalidated = operator.mark_verification(
        finished.run_id, VerificationState.INVALID, actor="recovery-1"
    )

    assert invalidated.verification_state == VerificationState.INVALID
    assert invalidated.state == RunState.SUCCEEDED
    assert invalidated.result == finished.result
    assert invalidated.exit_code == 0
    assert invalidated.finished_at == finished.finished_at
    assert invalidated.outputs == finished.outputs
    events = [e for e in store.get_events("s1") if e["kind"] == "run_verification_invalidated"]
    assert len(events) == 1
    payload = json.loads(events[0]["payload"])
    assert payload["run_id"] == finished.run_id
    assert payload["previous_verification"] == "verified"
    assert payload["actor"] == "recovery-1"
    audit = store.list_audit(session_id="s1")
    assert any(
        row["actor"] == "recovery-1" and row["action"] == "verification_invalidated"
        for row in audit
    )
    # Invalid verification cannot be resurrected.
    with pytest.raises(RunStateError, match="verification"):
        operator.mark_verification(finished.run_id, VerificationState.VERIFIED)


def test_accept_without_exit_code_is_the_only_unknown_exit_terminal_transition(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    record = prepare(ledger, plan, tmp_path / "attempt-1")

    with pytest.raises(RunStateError, match="verified_without_exit_code"):
        RunLedger(store).accept_without_exit_code(record.run_id, "operator-1")
    with pytest.raises(RunStateError, match="verified_without_exit_code"):
        ledger.finish(record.run_id, RunState.ACCEPTED_WITHOUT_EXIT_CODE, {"ok": True}, None)

    verified = run_to_verified_without_exit(ledger, record)
    assert verified.state == RunState.VERIFIED_WITHOUT_EXIT_CODE
    assert verified.exit_code is None

    accepted = RunLedger(store).accept_without_exit_code(verified.run_id, "operator-1")

    assert accepted.state == RunState.ACCEPTED_WITHOUT_EXIT_CODE
    assert accepted.exit_code is None
    assert accepted.result == verified.result
    assert accepted.finished_at is not None
    audit = store.list_audit(session_id="s1")
    assert any(
        row["actor"] == "operator-1" and row["action"] == "accept_without_exit_code"
        for row in audit
    )
    events = [e for e in store.get_events("s1") if e["kind"] == "run_accepted_without_exit_code"]
    assert json.loads(events[0]["payload"])["actor"] == "operator-1"


def test_open_runs_returns_only_non_terminal_states(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)

    prelaunch = prepare(ledger, plan, tmp_path / "a1")
    running = prepare(ledger, plan, tmp_path / "a2", attempt=2)
    ledger.mark_launch_lock(running.run_id, f"{running.work_dir}/launch.lock")
    ledger.mark_running(running.run_id, 1)
    interrupted = prepare(ledger, plan, tmp_path / "a3", attempt=3)
    ledger.finish(interrupted.run_id, RunState.INTERRUPTED, {"reason": "unknown"}, None)
    verified = prepare(ledger, plan, tmp_path / "a4", attempt=4)
    run_to_verified_without_exit(ledger, verified)
    failed = prepare(ledger, plan, tmp_path / "a5", attempt=5)
    ledger.finish(failed.run_id, RunState.FAILED, {"error": "x"}, 1)
    cancelled = prepare(ledger, plan, tmp_path / "a6", attempt=6)
    ledger.finish(cancelled.run_id, RunState.CANCELLED, {"reason": "operator"}, None)
    succeeded = prepare(ledger, plan, tmp_path / "a7", attempt=7)
    run_to_success(ledger, succeeded)
    accepted = prepare(ledger, plan, tmp_path / "a8", attempt=8)
    run_to_verified_without_exit(ledger, accepted)
    ledger.accept_without_exit_code(accepted.run_id, "operator-1")

    open_ids = {record.run_id for record in ledger.open_runs("s1")}
    assert open_ids == {prelaunch.run_id, running.run_id, interrupted.run_id, verified.run_id}
    assert ledger.open_runs("unknown") == []


def test_get_and_find_report_missing_rows(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    record = prepare(ledger, plan, tmp_path / "attempt-1")

    with pytest.raises(RunNotFound):
        ledger.get("run-missing")
    assert ledger.find("missing-key") is None
    assert ledger.find(run_id=record.run_id) == record
    with pytest.raises(ValueError, match="filter"):
        ledger.find()


def test_delete_session_removes_plans_runs_facts_and_leases(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    record = prepare(ledger, plan, tmp_path / "attempt-1")
    store.set_fact("s1", "decision", {"action": "auto"})
    assert store.claim_execution("s1", "owner-a", "boot-a", 60) is True

    with pytest.raises(ValueError, match="open RunRecord"):
        store.delete_session("s1")

    ledger.finish(record.run_id, RunState.FAILED, {"error": "x"}, 1)
    with pytest.raises(ValueError, match="lease"):
        store.delete_session("s1")

    assert store.release_execution("s1", "owner-a", "boot-a") is True
    assert store.delete_session("s1") is True

    for table in ("plans", "runs", "session_facts", "execution_leases"):
        count = store._conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        assert count == 0, table


def test_input_manifest_is_deterministic_and_survives_reopen(tmp_path: Path) -> None:
    db = str(tmp_path / "loom.db")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "reads.R1.fastq").write_bytes(b"ACGT")
    (workspace / "reads.R2.fastq").write_bytes(b"TGCA")
    store = SessionStore(db)
    try:
        store.create_session("s1", source="interactive")
        plan = make_plan()
        PlanStore(store).save(plan)
        ledger = RunLedger(store, owner_instance_id="owner-a", boot_id="boot-a")
        manifest = build_input_manifest(
            [workspace / "reads.R2.fastq", workspace / "reads.R1.fastq"],
            roots=[workspace],
            base=workspace,
        )
        assert [entry.path for entry in manifest.entries] == [
            "reads.R1.fastq",
            "reads.R2.fastq",
        ]
        first = manifest.entries[0]
        assert first.size == 4
        assert first.sha256 == hashlib.sha256(b"ACGT").hexdigest()

        record = ledger.prepare(plan, plan.steps[0], 1, str(tmp_path / "attempt-1"), manifest)
        assert record.inputs_hash == manifest.aggregate
        store.close()
        store = SessionStore(db)
        reopened = RunLedger(store).get(record.run_id)
        assert reopened.input_manifest == manifest.entries
        assert reopened.inputs_hash == manifest.aggregate
    finally:
        store.close()


def test_directory_manifest_is_deterministic_and_content_addressed(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    inputs = workspace / "sample"
    inputs.mkdir(parents=True)
    (inputs / "b.txt").write_bytes(b"b")
    (inputs / "a.txt").write_bytes(b"aa")

    manifest = build_input_manifest([inputs], roots=[workspace], base=workspace)
    assert [entry.path for entry in manifest.entries] == ["sample/a.txt", "sample/b.txt"]

    (inputs / "a.txt").write_bytes(b"changed")
    changed = build_input_manifest([inputs], roots=[workspace], base=workspace)
    assert changed != manifest
    assert changed.aggregate != manifest.aggregate


def test_changing_input_bytes_changes_the_idempotency_key(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    source = workspace / "reads.fastq"
    source.write_bytes(b"AAAA")
    plan = make_plan()
    step = plan.steps[0]

    first = build_input_manifest([source], roots=[workspace], base=workspace)
    first_key = compute_idempotency_key(plan, step, 1, first)
    source.write_bytes(b"AAAB")
    second = build_input_manifest([source], roots=[workspace], base=workspace)
    second_key = compute_idempotency_key(plan, step, 1, second)

    assert first.entries[0].sha256 != second.entries[0].sha256
    assert first_key != second_key


def test_symlink_escaping_the_workspace_is_rejected(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_bytes(b"secret")
    link = workspace / "link.txt"
    link.symlink_to(secret)
    linked_dir = workspace / "linked"
    linked_dir.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="outside"):
        build_input_manifest([link], roots=[workspace], base=workspace)
    with pytest.raises(ValueError, match="outside"):
        build_input_manifest([linked_dir / "secret.txt"], roots=[workspace], base=workspace)


def test_release_owner_allows_a_new_claim(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    record = prepare(ledger, plan, tmp_path / "attempt-1")

    assert ledger.release_owner(record.run_id) is True
    other = RunLedger(store, owner_instance_id="owner-b", boot_id="boot-b")
    assert other.claim_owner(record.run_id, "owner-b", "boot-b") is True
    assert other.mark_running(record.run_id, 12).owner_instance_id == "owner-b"


def test_operator_cancel_can_stop_a_foreign_live_run(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    record = prepare(ledger, plan, tmp_path / "attempt-1")
    ledger.mark_launch_lock(record.run_id, f"{record.work_dir}/launch.lock")
    ledger.mark_running(record.run_id, 4242)
    operator = RunLedger(store)

    cancelled = operator.cancel(record.run_id, "operator-1")

    assert cancelled.state == RunState.CANCELLED
    assert cancelled.finished_at is not None
    # Provenance keeps the original owner/pid; cancellation is attributed.
    assert cancelled.owner_instance_id == "owner-a"
    assert cancelled.pid == 4242
    audit = store.list_audit(session_id="s1")
    assert any(row["actor"] == "operator-1" and row["action"] == "cancel_run" for row in audit)
    events = [e for e in store.get_events("s1") if e["kind"] == "run_cancelled"]
    assert len(events) == 1
    payload = json.loads(events[0]["payload"])
    assert payload["actor"] == "operator-1"
    assert payload["previous_state"] == "running"

    with pytest.raises(RunStateError, match="terminal"):
        operator.cancel(record.run_id, "operator-1")
    with pytest.raises(ValueError, match="actor"):
        operator.cancel(record.run_id, "")


def test_release_owner_never_clears_a_terminal_row(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    record = prepare(ledger, plan, tmp_path / "attempt-1")
    ledger.finish(record.run_id, RunState.FAILED, {"error": "x"}, 1)

    assert ledger.release_owner(record.run_id) is False
    assert ledger.get(record.run_id).owner_instance_id == "owner-a"


def test_find_filters_by_owner_and_boot(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    record = prepare(ledger, plan, tmp_path / "attempt-1")

    assert ledger.find(owner_instance_id="owner-a") == record
    assert ledger.find(boot_id="boot-a") == record
    assert ledger.find(owner_instance_id="other") is None


def test_mark_verification_verified_rejects_an_interrupted_run(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    record = prepare(ledger, plan, tmp_path / "attempt-1")
    ledger.finish(record.run_id, RunState.INTERRUPTED, {"reason": "live pid"}, None)

    with pytest.raises(RunStateError, match="interrupted"):
        ledger.mark_verification(record.run_id, VerificationState.VERIFIED)
    assert ledger.get(record.run_id).verification_state == VerificationState.UNVERIFIED


def test_supplied_idempotency_key_cannot_be_reused_for_another_attempt(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    first = prepare(ledger, plan, tmp_path / "attempt-1")

    with pytest.raises(RunConflict, match="key"):
        prepare(
            ledger,
            plan,
            tmp_path / "attempt-2",
            attempt=2,
            idempotency_key=first.idempotency_key,
        )
    second = prepare(ledger, plan, tmp_path / "attempt-2", attempt=2)
    assert second.run_id != first.run_id


def test_prepare_rejects_a_superseded_plan_revision(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    first = prepare(ledger, plan, tmp_path / "attempt-1")
    run_to_success(ledger, first)
    replan = make_plan(revision=2, params={"min_quality": 30})
    plans.save(replan)

    with pytest.raises(RunConflict, match="active"):
        prepare(ledger, plan, tmp_path / "attempt-2", attempt=2)

    replayed = ledger.prepare(
        plan,
        plan.steps[0],
        2,
        str(tmp_path / "attempt-2"),
        InputManifest.empty(),
        allow_superseded=True,
    )
    assert replayed.plan_id == plan.plan_id
    assert replayed.attempt == 2
    assert replayed.state == RunState.PRELAUNCH


def test_new_boot_id_is_fresh_per_call() -> None:
    from loom.execution.ledger import new_boot_id

    first = new_boot_id()
    assert first
    assert first != new_boot_id()


def test_adoption_parses_stale_before_with_timezone_offsets(
    store: SessionStore, plans: PlanStore, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    dead = RunLedger(store, owner_instance_id="owner-a", boot_id="boot-a")
    record = prepare(dead, plan, tmp_path / "attempt-1")
    dead.mark_launch_lock(record.run_id, f"{record.work_dir}/launch.lock")
    dead.mark_running(record.run_id, 4242)
    store._conn.execute(
        "UPDATE runs SET heartbeat_at = ? WHERE run_id = ?",
        ("2026-11-05T11:00:00+00:00", record.run_id),
    )
    store._conn.commit()
    assert store.claim_execution("s1", "owner-b", "boot-b", 3600) is True
    fresh = RunLedger(store, owner_instance_id="owner-b", boot_id="boot-b")

    # 12:00+02:00 == 10:00Z is before the 11:00Z heartbeat: it may still be live.
    with pytest.raises(RunOwnershipError, match="live"):
        fresh.adopt_stale_runs("s1", "owner-b", "boot-b", stale_before="2026-11-05T12:00:00+02:00")
    # 12:00Z is after 11:00Z, so the same heartbeat is stale by this cutoff.
    adopted = fresh.adopt_stale_runs("s1", "owner-b", "boot-b", stale_before="2026-11-05T12:00:00Z")
    assert [item.run_id for item in adopted] == [record.run_id]


def test_adoption_rejects_naive_or_invalid_stale_before(
    store: SessionStore, plans: PlanStore, tmp_path: Path
) -> None:
    store.create_session("s1", source="interactive")
    plan = make_plan()
    plans.save(plan)
    dead = RunLedger(store, owner_instance_id="owner-a", boot_id="boot-a")
    record = prepare(dead, plan, tmp_path / "attempt-1")
    dead.mark_launch_lock(record.run_id, f"{record.work_dir}/launch.lock")
    dead.mark_running(record.run_id, 4242)
    assert store.claim_execution("s1", "owner-b", "boot-b", 3600) is True
    fresh = RunLedger(store, owner_instance_id="owner-b", boot_id="boot-b")

    with pytest.raises(ValueError, match="timezone-aware"):
        fresh.adopt_stale_runs("s1", "owner-b", "boot-b", stale_before="2026-11-05T12:00:00")
    with pytest.raises(ValueError, match="ISO-8601"):
        fresh.adopt_stale_runs("s1", "owner-b", "boot-b", stale_before="not-a-time")
    assert fresh.get(record.run_id).owner_instance_id == "owner-a"


def test_sessions_with_open_runs_reports_only_this_owner(
    store: SessionStore, plans: PlanStore, ledger: RunLedger, tmp_path: Path
) -> None:
    """Shutdown finds its runs by the ledger, never by the in-memory handles."""
    store.create_session("s1", source="interactive")
    store.create_session("s2", source="interactive")
    plan = make_plan()
    plans.save(plan)
    mine = prepare(ledger, plan, tmp_path / "attempt-1")
    foreign = RunLedger(store, owner_instance_id="owner-b", boot_id="boot-b")
    foreign_run = foreign.prepare(
        plan, plan.steps[0], 2, tmp_path / "attempt-2", InputManifest.empty()
    )

    assert store.sessions_with_open_runs(owner="owner-a", boot_id="boot-a") == ["s1"]
    assert store.sessions_with_open_runs(owner="owner-b", boot_id="boot-b") == ["s1"]
    assert store.sessions_with_open_runs(owner="owner-a", boot_id="boot-z") == []

    ledger.finish(mine.run_id, RunState.FAILED, {"error": "x"}, 1)
    assert store.sessions_with_open_runs(owner="owner-a", boot_id="boot-a") == []
    # A foreign open run is never in this process's shutdown set.
    assert foreign.get(foreign_run.run_id).state is RunState.PRELAUNCH
    with pytest.raises(ValueError, match="owner"):
        store.sessions_with_open_runs(owner="", boot_id="boot-a")
