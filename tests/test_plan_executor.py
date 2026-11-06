"""PlanExecutor: the only place a stored plan turns into side effects.

The executor is the false-success boundary: it creates a write-ahead RunRecord
before any side effect, verifies the declared outputs, freezes their hashes
once, and never lets a missing exit code or a stale attempt look like success.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from loom.execution import (
    ExecutionPlan,
    OutputContract,
    PlanLimits,
    PlanStatus,
    PlanStep,
    PlanStore,
    ResourceRequest,
    RetryPolicy,
    RunLedger,
    RunState,
    StepStatus,
    seal_plan,
)
from loom.execution.executor import CancellationToken, PlanExecutor, StepExecution
from loom.execution.ledger import InputManifest, compute_idempotency_key
from loom.server.store import SessionStore

CONTENT_HASH = "a" * 64


def contract(
    glob: str = "results/out.txt", *, name: str = "out", kind: str = "file"
) -> OutputContract:
    return OutputContract(name=name, glob=glob, kind=kind)  # type: ignore[arg-type]


def step(
    step_id: str,
    *,
    needs: tuple[str, ...] = (),
    inputs: dict[str, str] | None = None,
    outputs: tuple[OutputContract, ...] | None = None,
    optional: bool = False,
    memory_gb: float = 1.0,
    max_attempts: int = 1,
) -> PlanStep:
    return PlanStep(
        id=step_id,
        pipeline="demo",
        needs=needs,
        inputs=inputs or {},
        outputs=outputs if outputs is not None else (contract(),),
        optional=optional,
        resources=ResourceRequest(memory_gb=memory_gb),
        retry_policy=RetryPolicy(max_attempts=max_attempts),
        pipeline_content_hash=CONTENT_HASH,
    )


def plan_for(
    *steps: PlanStep, session_id: str = "s1", limits: PlanLimits | None = None
) -> ExecutionPlan:
    return seal_plan(
        session_id=session_id,
        goal="demo goal",
        steps=steps,
        limits=limits or PlanLimits(max_parallel=2, memory_budget_gb=8.0),
    )


@dataclass
class Env:
    store: SessionStore
    plan_store: PlanStore
    ledger: RunLedger
    base: Path
    data: Path


@pytest.fixture
def env(tmp_path: Path) -> Env:
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("s1", source="interactive")
    data = tmp_path / "data"
    data.mkdir()
    try:
        yield Env(
            store=store,
            plan_store=PlanStore(store),
            ledger=RunLedger(store, owner_instance_id="owner-a", boot_id="boot-a"),
            base=tmp_path / "work",
            data=data,
        )
    finally:
        store.close()


def make_executor(env: Env, runner) -> PlanExecutor:
    return PlanExecutor(
        env.ledger,
        runner,
        env.base,
        owner_instance_id="owner-a",
        boot_id="boot-a",
        input_roots=[env.data],
    )


class FakeRunner:
    """A synchronous step runner: writes the declared outputs, records calls."""

    def __init__(self, behaviour=None) -> None:
        self.calls: list[dict] = []
        self._behaviour = behaviour
        self._lock = threading.Lock()

    def run(self, step, inputs, token, *, run_id: str, work_dir: Path) -> StepExecution:
        with self._lock:
            self.calls.append(
                {
                    "step": step.id,
                    "run_id": run_id,
                    "work_dir": Path(work_dir),
                    "inputs": dict(inputs),
                }
            )
        if self._behaviour is not None:
            return self._behaviour(step, inputs, token, run_id=run_id, work_dir=Path(work_dir))
        return self._succeed(step, Path(work_dir))

    @staticmethod
    def _succeed(step, work_dir: Path, *, exit_code: int | None = 0) -> StepExecution:
        work_dir.mkdir(parents=True, exist_ok=True)
        for output in step.outputs:
            if output.kind == "dir":
                target = work_dir / output.glob / "result.txt"
            else:
                target = work_dir / output.glob
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("output\n", encoding="utf-8")
        return StepExecution(
            state=RunState.SUCCEEDED,
            exit_code=exit_code,
            work_dir=work_dir,
            outputs={},
            pid=4242,
        )


def execute(env: Env, plan: ExecutionPlan, runner, *, token: CancellationToken | None = None):
    env.plan_store.save(plan)
    return make_executor(env, runner).execute(plan, token or CancellationToken())


def step_run(plan_run, step_id: str):
    return next(item for item in plan_run.steps if item.step_id == step_id)


def test_a_dependent_step_waits_for_its_dependency(env: Env) -> None:
    runner = FakeRunner()
    plan = plan_for(step("a"), step("b", needs=("a",)))

    result = execute(env, plan, runner)

    assert result.status is PlanStatus.SUCCEEDED
    assert [call["step"] for call in runner.calls] == ["a", "b"]
    assert [item.status for item in result.steps] == [StepStatus.SUCCEEDED, StepStatus.SUCCEEDED]


def test_independent_steps_can_start_concurrently(env: Env) -> None:
    barrier = threading.Barrier(2, timeout=5)

    def both_wait(step, inputs, token, *, run_id, work_dir):
        barrier.wait()
        return FakeRunner._succeed(step, work_dir)

    plan = plan_for(step("a"), step("b"), limits=PlanLimits(max_parallel=2, memory_budget_gb=8.0))
    result = execute(env, plan, FakeRunner(both_wait))

    assert result.status is PlanStatus.SUCCEEDED
    assert [item.status for item in result.steps] == [StepStatus.SUCCEEDED, StepStatus.SUCCEEDED]


def test_a_missing_required_output_fails_the_step_and_skips_dependents(env: Env) -> None:
    def writes_nothing(step, inputs, token, *, run_id, work_dir):
        work_dir.mkdir(parents=True, exist_ok=True)
        return StepExecution(
            state=RunState.SUCCEEDED, exit_code=0, work_dir=work_dir, outputs={}, pid=4242
        )

    plan = plan_for(step("a"), step("b", needs=("a",)))
    result = execute(env, plan, FakeRunner(writes_nothing))

    assert result.status is PlanStatus.FAILED
    assert step_run(result, "a").status is StepStatus.FAILED
    assert step_run(result, "a").error_code == "missing_required_output"
    assert step_run(result, "b").status is StepStatus.SKIPPED
    record = env.ledger.find(session_id="s1", step_id="a")
    assert record is not None and record.state is RunState.FAILED


def test_a_non_zero_exit_cannot_succeed_even_with_outputs(env: Env) -> None:
    def writes_then_fails(step, inputs, token, *, run_id, work_dir):
        return FakeRunner._succeed(step, work_dir, exit_code=1)

    plan = plan_for(step("a"))
    result = execute(env, plan, FakeRunner(writes_then_fails))

    assert result.status is PlanStatus.FAILED
    assert step_run(result, "a").status is StepStatus.FAILED
    assert step_run(result, "a").exit_code == 1
    record = env.ledger.find(session_id="s1", step_id="a")
    assert record is not None and record.state is RunState.FAILED


def test_an_optional_failure_yields_succeeded_with_warnings(env: Env) -> None:
    def fail_optional(step, inputs, token, *, run_id, work_dir):
        work_dir.mkdir(parents=True, exist_ok=True)
        return StepExecution(
            state=RunState.FAILED,
            exit_code=1,
            work_dir=work_dir,
            outputs={},
            error_code="runner_failed",
            error="boom",
            pid=4242,
        )

    plan = plan_for(step("a", optional=True), step("b", needs=("a",)))
    result = execute(env, plan, FakeRunner(fail_optional))

    assert result.status is PlanStatus.SUCCEEDED_WITH_WARNINGS
    assert step_run(result, "a").status is StepStatus.FAILED_OPTIONAL
    assert step_run(result, "a").error_code == "runner_failed"
    assert step_run(result, "b").status is StepStatus.SKIPPED


def test_a_directory_output_is_verified_and_frozen(env: Env) -> None:
    def writes_tree(step, inputs, token, *, run_id, work_dir):
        target = Path(work_dir) / "results" / "trim" / "a.txt"
        target.parent.mkdir(parents=True)
        target.write_text("a", encoding="utf-8")
        return StepExecution(
            state=RunState.SUCCEEDED, exit_code=0, work_dir=Path(work_dir), outputs={}, pid=4242
        )

    plan = plan_for(step("trim", outputs=(contract("results/trim", kind="dir"),)))
    result = execute(env, plan, FakeRunner(writes_tree))

    assert result.status is PlanStatus.SUCCEEDED
    record = env.ledger.find(session_id="s1", step_id="trim")
    assert record is not None
    assert record.output_hashes_frozen is True
    assert set(record.outputs or {}) == {"results/trim"}
    assert len((record.outputs or {})["results/trim"]) == 64


def test_a_missing_exit_code_never_becomes_succeeded(env: Env) -> None:
    def lost_exit(step, inputs, token, *, run_id, work_dir):
        return FakeRunner._succeed(step, work_dir, exit_code=None)

    plan = plan_for(step("a"))
    result = execute(env, plan, FakeRunner(lost_exit))

    record = env.ledger.find(session_id="s1", step_id="a")
    assert record is not None and record.state is RunState.VERIFIED_WITHOUT_EXIT_CODE
    assert result.status is not PlanStatus.SUCCEEDED
    assert step_run(result, "a").status is StepStatus.INTERRUPTED
    assert step_run(result, "a").error_code == "verified_without_exit_code"


def test_a_succeeded_record_with_matching_hashes_is_reused(env: Env) -> None:
    plan = plan_for(step("a"))
    first = execute(env, plan, FakeRunner())
    assert first.status is PlanStatus.SUCCEEDED

    def must_not_run(step, inputs, token, *, run_id, work_dir):
        raise AssertionError("a verified succeeded step must not be relaunched")

    second = execute(env, plan, FakeRunner(must_not_run))

    assert second.status is PlanStatus.SUCCEEDED
    assert step_run(second, "a").status is StepStatus.SUCCEEDED


def test_changed_outputs_invalidate_the_record_and_fail_closed(env: Env) -> None:
    plan = plan_for(step("a"))
    execute(env, plan, FakeRunner())
    record = env.ledger.find(session_id="s1", step_id="a")
    assert record is not None
    target = (
        env.base / "agent" / "s1" / plan.plan_id / "r1" / "a" / "attempt-1" / "results" / "out.txt"
    )
    target.write_text("tampered", encoding="utf-8")

    def must_not_run(step, inputs, token, *, run_id, work_dir):
        raise AssertionError("changed outputs must never trigger a relaunch")

    result = execute(env, plan, FakeRunner(must_not_run))

    assert result.status is PlanStatus.FAILED
    assert step_run(result, "a").status is StepStatus.FAILED
    assert step_run(result, "a").error_code == "output_changed"
    refreshed = env.ledger.get(record.run_id)
    assert refreshed.verification_state.value == "invalid"


def test_cancellation_stops_new_steps_and_joins_started_ones(env: Env) -> None:
    started = threading.Event()

    def blocks_until_cancelled(step, inputs, token, *, run_id, work_dir):
        started.set()
        deadline = threading.Event()
        token.on_cancel(lambda: deadline.set())
        assert deadline.wait(timeout=5), "the token never fired"
        return StepExecution(
            state=RunState.CANCELLED,
            exit_code=None,
            work_dir=Path(work_dir),
            outputs={},
            error_code="cancelled",
        )

    token = CancellationToken()
    plan = plan_for(step("a"), step("b", needs=("a",)))
    env.plan_store.save(plan)
    executor = make_executor(env, FakeRunner(blocks_until_cancelled))

    def cancel_when_started() -> None:
        assert started.wait(timeout=5)
        token.cancel()

    canceller = threading.Thread(target=cancel_when_started)
    canceller.start()
    result = executor.execute(plan, token)
    canceller.join(timeout=5)

    assert result.status is PlanStatus.CANCELLED
    assert step_run(result, "a").status is StepStatus.CANCELLED
    assert step_run(result, "b").status is StepStatus.CANCELLED


def test_a_retry_gets_a_fresh_attempt_work_dir(env: Env) -> None:
    def fail_with_valid_outputs(step, inputs, token, *, run_id, work_dir):
        target = work_dir / "results" / "out.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        if work_dir.name == "attempt-1":
            target.write_text("attempt-1", encoding="utf-8")
            return StepExecution(
                state=RunState.FAILED,
                exit_code=1,
                work_dir=work_dir,
                error_code="runner_failed",
                pid=111,
            )
        assert not target.exists(), "attempt 2 saw attempt 1 outputs"
        target.write_text("attempt-2", encoding="utf-8")
        return StepExecution(state=RunState.SUCCEEDED, exit_code=0, work_dir=work_dir, pid=222)

    runner = FakeRunner(fail_with_valid_outputs)
    plan = plan_for(step("a", max_attempts=2))

    result = execute(env, plan, runner)

    assert result.status is PlanStatus.SUCCEEDED
    assert [call["work_dir"].name for call in runner.calls] == ["attempt-1", "attempt-2"]
    records = env.ledger.open_runs("s1")
    assert records == []
    first = env.ledger.find(session_id="s1", step_id="a", attempt=1)
    second = env.ledger.find(session_id="s1", step_id="a", attempt=2)
    assert first is not None and first.state is RunState.FAILED
    assert second is not None and second.state is RunState.SUCCEEDED
    assert first.idempotency_key != second.idempotency_key


def test_max_parallel_bounds_concurrency(env: Env) -> None:
    live = {"now": 0, "peak": 0}
    lock = threading.Lock()

    def track(step, inputs, token, *, run_id, work_dir):
        with lock:
            live["now"] += 1
            live["peak"] = max(live["peak"], live["now"])
        try:
            time.sleep(0.02)
            return FakeRunner._succeed(step, work_dir)
        finally:
            with lock:
                live["now"] -= 1

    plan = plan_for(step("a"), step("b"), limits=PlanLimits(max_parallel=1, memory_budget_gb=8.0))
    result = execute(env, plan, FakeRunner(track))

    assert result.status is PlanStatus.SUCCEEDED
    assert live["peak"] == 1


def test_the_memory_budget_serializes_large_steps(env: Env) -> None:
    live = {"now": 0.0, "peak": 0.0}
    lock = threading.Lock()

    def track(step, inputs, token, *, run_id, work_dir):
        with lock:
            live["now"] += step.resources.memory_gb
            live["peak"] = max(live["peak"], live["now"])
        try:
            time.sleep(0.02)
            return FakeRunner._succeed(step, work_dir)
        finally:
            with lock:
                live["now"] -= step.resources.memory_gb

    plan = plan_for(
        step("a", memory_gb=3.0),
        step("b", memory_gb=3.0),
        limits=PlanLimits(max_parallel=2, memory_budget_gb=4.0),
    )
    result = execute(env, plan, FakeRunner(track))

    assert result.status is PlanStatus.SUCCEEDED
    assert live["peak"] <= 4.0


def test_results_keep_plan_order_regardless_of_completion_order(env: Env) -> None:
    def slow_first(step, inputs, token, *, run_id, work_dir):
        if step.id == "a":
            time.sleep(0.05)
        return FakeRunner._succeed(step, work_dir)

    plan = plan_for(step("a"), step("b"))
    result = execute(env, plan, FakeRunner(slow_first))

    assert [item.step_id for item in result.steps] == ["a", "b"]


def test_two_sessions_with_identical_steps_get_distinct_keys_and_dirs(env: Env) -> None:
    env.store.create_session("s2", source="interactive")
    runner = FakeRunner()

    execute(env, plan_for(step("a"), session_id="s1"), runner)
    execute(env, plan_for(step("a"), session_id="s2"), runner)

    first = env.ledger.find(session_id="s1", step_id="a")
    second = env.ledger.find(session_id="s2", step_id="a")
    assert first is not None and second is not None
    assert first.idempotency_key != second.idempotency_key
    assert first.work_dir != second.work_dir
    assert first.run_id != second.run_id


def test_changed_inputs_on_the_same_attempt_fail_closed(env: Env) -> None:
    source = env.data / "sample.fastq"
    source.write_text("ACGT", encoding="utf-8")
    plan = plan_for(step("a", inputs={"in": str(source)}))
    runner = FakeRunner()
    assert execute(env, plan, runner).status is PlanStatus.SUCCEEDED

    source.write_text("ACGTACGT", encoding="utf-8")
    result = execute(env, plan, runner)

    assert result.status is PlanStatus.FAILED
    assert step_run(result, "a").error_code == "run_conflict"
    assert len(runner.calls) == 1  # changed inputs never relaunch the same attempt


def test_a_prelaunch_record_is_never_duplicated(env: Env) -> None:
    """An attempt another owner holds is reconciled, never launched again.

    Task 8 made the sibling case explicit: a prelaunch record this process
    ADOPTED (owner = this boot) with a clean work dir is the same attempt
    retried (see test_an_adopted_prelaunch_record_is_retried_in_the_same_attempt).
    A record of another owner is the boundary this test pins: the executor
    cannot prove that owner is gone, so it must not launch.
    """
    plan = plan_for(step("a"))
    env.plan_store.save(plan)
    work_dir = env.base / "agent" / "s1" / plan.plan_id / "r1" / "a" / "attempt-1"
    key = compute_idempotency_key(plan, plan.steps[0], 1, InputManifest.empty())
    foreign = RunLedger(env.store, owner_instance_id="owner-b", boot_id="boot-b")
    record = foreign.prepare(plan, "a", 1, work_dir, idempotency_key=key)
    runner = FakeRunner()

    result = make_executor(env, runner).execute(plan, CancellationToken())

    assert runner.calls == []
    assert result.status is PlanStatus.INTERRUPTED
    assert step_run(result, "a").error_code == "open_run"
    assert [run.run_id for run in env.ledger.open_runs("s1")] == [record.run_id]


def test_an_adopted_prelaunch_record_is_retried_in_the_same_attempt(env: Env) -> None:
    """Recovery adopted the attempt and nothing ran: the same attempt launches.

    The write-ahead record precedes the launch, so a PRELAUNCH row with no lock,
    no launch record, no pid and no work artifacts proves the side effect never
    started. Retrying it is not a duplicate: it is the one launch the attempt
    was always meant to have.
    """
    plan = plan_for(step("a"))
    env.plan_store.save(plan)
    work_dir = env.base / "agent" / "s1" / plan.plan_id / "r1" / "a" / "attempt-1"
    key = compute_idempotency_key(plan, plan.steps[0], 1, InputManifest.empty())
    record = env.ledger.prepare(plan, "a", 1, work_dir, idempotency_key=key)
    runner = FakeRunner()

    result = make_executor(env, runner).execute(plan, CancellationToken())

    assert [call["run_id"] for call in runner.calls] == [record.run_id]
    assert [Path(call["work_dir"]) for call in runner.calls] == [work_dir]
    assert result.status is PlanStatus.SUCCEEDED
    assert env.ledger.get(record.run_id).attempt == 1


def test_two_executors_racing_on_one_plan_launch_once(env: Env) -> None:
    plan = plan_for(step("a"))
    env.plan_store.save(plan)
    calls: list[str] = []
    lock = threading.Lock()
    started = threading.Event()
    release = threading.Event()

    def blocking(step, inputs, token, *, run_id, work_dir):
        with lock:
            calls.append(run_id)
        started.set()
        release.wait(timeout=5)
        return FakeRunner._succeed(step, work_dir)

    results: list = []

    def run(executor: PlanExecutor) -> None:
        results.append(executor.execute(plan, CancellationToken()))

    first = threading.Thread(target=run, args=(make_executor(env, FakeRunner(blocking)),))
    first.start()
    assert started.wait(timeout=5), "the first executor never launched"
    second = threading.Thread(target=run, args=(make_executor(env, FakeRunner(blocking)),))
    second.start()
    second.join(timeout=10)
    release.set()
    first.join(timeout=10)

    assert len(calls) == 1, "the same attempt was launched twice"
    assert sorted(result.status for result in results) == sorted(
        [PlanStatus.SUCCEEDED, PlanStatus.INTERRUPTED]
    )


def test_a_step_above_the_memory_budget_fails_closed(env: Env) -> None:
    runner = FakeRunner()
    plan = plan_for(
        step("a", memory_gb=2.0),
        limits=PlanLimits(max_parallel=1, memory_budget_gb=1.0),
    )

    result = execute(env, plan, runner)

    assert result.status is PlanStatus.FAILED
    assert step_run(result, "a").status is StepStatus.FAILED
    assert step_run(result, "a").error_code == "memory_budget_exceeded"
    assert runner.calls == []


def test_a_changed_output_is_never_retried(env: Env) -> None:
    plan = plan_for(step("a", max_attempts=2))
    runner = FakeRunner()
    execute(env, plan, runner)
    target = (
        env.base / "agent" / "s1" / plan.plan_id / "r1" / "a" / "attempt-1" / "results" / "out.txt"
    )
    target.write_text("tampered", encoding="utf-8")

    result = execute(env, plan, runner)

    assert result.status is PlanStatus.FAILED
    assert step_run(result, "a").error_code == "output_changed"
    assert len(runner.calls) == 1


def test_a_success_without_a_pid_is_not_retried(env: Env) -> None:
    def no_pid(step, inputs, token, *, run_id, work_dir):
        work_dir.mkdir(parents=True, exist_ok=True)
        for output in step.outputs:
            target = work_dir / output.glob
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("output\n", encoding="utf-8")
        return StepExecution(state=RunState.SUCCEEDED, exit_code=0, work_dir=work_dir, pid=None)

    plan = plan_for(step("a", max_attempts=3))
    runner = FakeRunner(no_pid)

    result = execute(env, plan, runner)

    assert result.status is PlanStatus.FAILED
    assert step_run(result, "a").error_code == "missing_pid"
    assert len(runner.calls) == 1


def test_an_invalidated_record_cannot_be_resurrected(env: Env) -> None:
    plan = plan_for(step("a"))
    runner = FakeRunner()
    execute(env, plan, runner)
    target = (
        env.base / "agent" / "s1" / plan.plan_id / "r1" / "a" / "attempt-1" / "results" / "out.txt"
    )
    original = target.read_text(encoding="utf-8")
    target.write_text("tampered", encoding="utf-8")
    assert execute(env, plan, runner).status is PlanStatus.FAILED

    target.write_text(original, encoding="utf-8")
    result = execute(env, plan, runner)

    assert result.status is PlanStatus.FAILED
    assert step_run(result, "a").error_code == "output_changed"
    assert len(runner.calls) == 1


def test_a_step_reference_resolves_to_the_dependency_output(env: Env) -> None:
    plan = plan_for(
        step("a", outputs=(contract("results/a.txt", name="out"),)),
        step(
            "b",
            needs=("a",),
            inputs={"in": "$steps.a.out"},
            outputs=(contract("results/b.txt", name="out"),),
        ),
    )
    runner = FakeRunner()

    result = execute(env, plan, runner)

    assert result.status is PlanStatus.SUCCEEDED
    expected = (
        env.base / "agent" / "s1" / plan.plan_id / "r1" / "a" / "attempt-1" / "results" / "a.txt"
    ).resolve()
    assert runner.calls[1]["inputs"]["in"] == str(expected)


def test_a_runner_exception_finishes_the_record(env: Env) -> None:
    def boom(step, inputs, token, *, run_id, work_dir):
        raise RuntimeError("kaput")

    plan = plan_for(step("a", max_attempts=2))
    result = execute(env, plan, FakeRunner(boom))

    assert result.status is PlanStatus.INTERRUPTED
    assert step_run(result, "a").error_code == "executor_error"
    record = env.ledger.find(session_id="s1", step_id="a")
    assert record is not None and record.state is RunState.INTERRUPTED
    # An interrupted record stays open for Task 8 reconciliation, never prelaunch.
    assert [run.run_id for run in env.ledger.open_runs("s1")] == [record.run_id]


def test_on_step_done_reports_every_step(env: Env) -> None:
    plan = plan_for(step("a"), step("b", needs=("a",)))
    env.plan_store.save(plan)
    seen: list[tuple[int, int, str]] = []

    make_executor(env, FakeRunner()).execute(
        plan,
        CancellationToken(),
        on_step_done=lambda completed, total, step, result: seen.append(
            (completed, total, step.id)
        ),
    )

    assert seen == [(1, 2, "a"), (2, 2, "b")]


def test_an_implicit_step_reference_orders_the_dependency(env: Env) -> None:
    # The documented chain shape: the consumer names $steps.<producer>.<output>
    # without an explicit needs, and must still wait for the producer.
    plan = plan_for(
        step(
            "consumer",
            inputs={"in": "$steps.producer.out"},
            outputs=(contract("results/consumer.txt", name="out"),),
        ),
        step("producer", outputs=(contract("results/producer.txt", name="out"),)),
        limits=PlanLimits(max_parallel=2, memory_budget_gb=8.0),
    )
    runner = FakeRunner()

    result = execute(env, plan, runner)

    assert result.status is PlanStatus.SUCCEEDED
    assert [call["step"] for call in runner.calls] == ["producer", "consumer"]


def test_a_dotted_output_name_can_be_referenced(env: Env) -> None:
    plan = plan_for(
        step("a", outputs=(contract("results/a.txt", name="out.v1"),)),
        step(
            "b",
            needs=("a",),
            inputs={"in": "$steps.a.out.v1"},
            outputs=(contract("results/b.txt", name="out"),),
        ),
    )

    result = execute(env, plan, FakeRunner())

    assert result.status is PlanStatus.SUCCEEDED


def test_a_reference_to_a_failed_step_is_skipped(env: Env) -> None:
    def fail(step, inputs, token, *, run_id, work_dir):
        work_dir.mkdir(parents=True, exist_ok=True)
        return StepExecution(state=RunState.FAILED, exit_code=1, work_dir=work_dir, pid=111)

    plan = plan_for(
        step("a", outputs=(contract("results/a.txt", name="out"),)),
        step(
            "b",
            inputs={"in": "$steps.a.out"},
            outputs=(contract("results/b.txt", name="out"),),
        ),
    )

    result = execute(env, plan, FakeRunner(fail))

    assert result.status is PlanStatus.FAILED
    assert step_run(result, "a").status is StepStatus.FAILED
    assert step_run(result, "b").status is StepStatus.SKIPPED
    assert step_run(result, "b").error_code == "dependency_failed"


def test_a_dependent_of_an_oversized_step_is_skipped(env: Env) -> None:
    plan = plan_for(
        step("a", memory_gb=2.0),
        step("b", needs=("a",)),
        limits=PlanLimits(max_parallel=2, memory_budget_gb=1.0),
    )

    result = execute(env, plan, FakeRunner())

    assert result.status is PlanStatus.FAILED
    assert step_run(result, "a").error_code == "memory_budget_exceeded"
    assert step_run(result, "b").status is StepStatus.SKIPPED


def test_a_consumer_first_of_an_oversized_step_is_skipped(env: Env) -> None:
    plan = plan_for(
        step("consumer", needs=("producer",)),
        step("producer", memory_gb=2.0),
        limits=PlanLimits(max_parallel=2, memory_budget_gb=1.0),
    )

    result = execute(env, plan, FakeRunner())

    assert result.status is PlanStatus.FAILED
    assert step_run(result, "producer").error_code == "memory_budget_exceeded"
    assert step_run(result, "consumer").status is StepStatus.SKIPPED
    assert step_run(result, "consumer").error_code == "dependency_failed"


def test_an_optional_oversized_root_keeps_the_plan_warning_only(env: Env) -> None:
    plan = plan_for(
        step("consumer", needs=("producer",)),
        step("producer", optional=True, memory_gb=2.0),
        limits=PlanLimits(max_parallel=2, memory_budget_gb=1.0),
    )

    result = execute(env, plan, FakeRunner())

    assert result.status is PlanStatus.SUCCEEDED_WITH_WARNINGS
    assert step_run(result, "producer").status is StepStatus.FAILED_OPTIONAL
    assert step_run(result, "consumer").status is StepStatus.SKIPPED


def test_a_directory_literal_cannot_smuggle_base_artifacts(env: Env) -> None:
    secret = env.base / "agent" / "s1" / "other" / "secret.txt"
    secret.parent.mkdir(parents=True)
    secret.write_text("secret", encoding="utf-8")
    directory = env.data / "dir"
    directory.mkdir()
    (directory / "ok.txt").write_text("ok", encoding="utf-8")
    (directory / "leak.txt").symlink_to(secret)
    plan = plan_for(step("a", inputs={"in": str(directory)}))
    runner = FakeRunner()

    result = execute(env, plan, runner)

    assert result.status is PlanStatus.FAILED
    assert step_run(result, "a").error_code == "invalid_inputs"
    assert runner.calls == []


def test_a_nul_literal_input_fails_as_invalid_inputs(env: Env) -> None:
    plan = plan_for(step("a", inputs={"in": "bad\x00path"}))
    runner = FakeRunner()

    result = execute(env, plan, runner)

    assert result.status is PlanStatus.FAILED
    assert step_run(result, "a").error_code == "invalid_inputs"
    assert runner.calls == []


# --- the attempt work dir is revision-scoped (whole-branch review P1-C) ------


def test_two_revisions_of_the_same_plan_get_distinct_work_dirs(env: Env) -> None:
    """Ledger uniqueness is revision-scoped; the work dir must be too."""
    first_plan = plan_for(step("a"))
    first = execute(env, first_plan, FakeRunner())
    second_plan = seal_plan(
        session_id="s1",
        goal="demo goal",
        steps=(step("a"),),
        limits=PlanLimits(max_parallel=2, memory_budget_gb=8.0),
        revision=2,
    )
    assert second_plan.plan_id == first_plan.plan_id
    runner = FakeRunner()
    second = execute(env, second_plan, runner)

    first_dir = Path(step_run(first, "a").work_dir)
    second_dir = Path(step_run(second, "a").work_dir)
    assert first_dir != second_dir
    assert first_dir.parent.parent.name == "r1"
    assert second_dir.parent.parent.name == "r2"
    assert [call["work_dir"] for call in runner.calls] == [second_dir]


def test_a_reproposal_after_a_partial_run_launches_in_a_fresh_dir(env: Env) -> None:
    """Revision N+1 must not inherit revision N's outputs or launch record."""
    first_plan = plan_for(step("a"))
    first = execute(env, first_plan, FakeRunner())
    first_dir = Path(step_run(first, "a").work_dir)
    # A crashed attempt leaves its durable launch record behind. Revision N+1
    # must not find it (a real runner would refuse with "existing_run").
    (first_dir / "launch.json").write_text(
        '{"run_id": "old", "pid": null, "start_time": "", "cmdline": ""}',
        encoding="utf-8",
    )
    seen_at_launch: list[bool] = []

    def behaviour(step, inputs, token, *, run_id, work_dir):
        seen_at_launch.append((Path(work_dir) / "results" / "out.txt").exists())
        return FakeRunner._succeed(step, Path(work_dir))

    second_plan = seal_plan(
        session_id="s1",
        goal="demo goal",
        steps=(step("a"),),
        limits=PlanLimits(max_parallel=2, memory_budget_gb=8.0),
        revision=2,
    )
    second = execute(env, second_plan, FakeRunner(behaviour))

    assert second.status is PlanStatus.SUCCEEDED
    second_dir = Path(step_run(second, "a").work_dir)
    assert second_dir != first_dir
    # Nothing from the previous revision was visible to the new attempt.
    assert seen_at_launch == [False]
    assert (first_dir / "launch.json").is_file()
