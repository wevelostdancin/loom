"""PlanExecutor: the only place a stored plan turns into side effects.

One dependency-ready scheduler, bounded by the plan's limits, turns each step
into a write-ahead RunRecord before the runner is called, verifies the declared
outputs, freezes their hashes once, and refuses every path that could report
success without proof:

* a non-zero exit can never succeed, even when outputs exist;
* a missing exit code becomes verified_without_exit_code, never succeeded;
* a fresh attempt always gets a fresh work directory;
* an existing succeeded record is reused only while its frozen hashes still
  match, and a changed output invalidates it instead of relaunching;
* cancellation never returns while a started runner is still live.

The executor writes no events and no facts: it returns a PlanRun and lets the
session layer (Task 6) project it.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable
from uuid import uuid4

from loom.execution.ledger import (
    InputManifest,
    RunConflict,
    RunLedger,
    RunNotFound,
    RunRecord,
    RunState,
    VerificationState,
    build_input_manifest,
    compute_idempotency_key,
)
from loom.execution.models import (
    ExecutionPlan,
    PlanRun,
    PlanStatus,
    PlanStep,
    StepRun,
    StepStatus,
)
from loom.execution.outputs import OutputVerification, verify_frozen, verify_outputs

__all__ = [
    "CancellationToken",
    "PlanExecutor",
    "StepExecution",
    "StepRunner",
]

#: A runner reported success without the pid the ledger needs to freeze outputs.
MISSING_PID = "missing_pid"
#: An existing RunRecord is still open; recovery (Task 8) must reconcile it.
OPEN_RUN = "open_run"


@dataclass(frozen=True)
class StepExecution:
    """What one StepRunner reports back about a single attempt.

    The state field is the runner's claim, never trusted blindly: the executor
    treats the exit code and the verified outputs as the evidence. A None state
    means the step was never executed (a dependency failed or the plan was
    cancelled before launch). The pid is required for a successful attempt
    because the ledger only freezes outputs of a RUNNING record (spec 4.5); a
    terminal execution without a pid fails closed.
    """

    state: RunState | None
    exit_code: int | None = None
    work_dir: Path | None = None
    outputs: Mapping[str, str] = field(default_factory=dict)
    error_code: str | None = None
    error: str | None = None
    pid: int | None = None


@runtime_checkable
class StepRunner(Protocol):
    """Launch one plan step in its attempt work dir and report the outcome."""

    def run(
        self,
        step: PlanStep,
        inputs: Mapping[str, str],
        token: CancellationToken,
        *,
        run_id: str,
        work_dir: Path,
    ) -> StepExecution: ...


class CancellationToken:
    """Cooperative cancellation shared by the executor and every runner.

    Callbacks fire once, on the cancelling thread, and a callback registered
    after cancellation fires immediately. A failing callback never breaks the
    cancellation of the remaining work.
    """

    def __init__(self) -> None:
        self._cancelled = False
        self._callbacks: list[Callable[[], None]] = []
        self._lock = threading.Lock()

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def cancel(self) -> None:
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
            callbacks = tuple(self._callbacks)
            self._callbacks.clear()
        for callback in callbacks:
            try:
                callback()
            except Exception:  # a broken callback must not stop cancellation
                continue

    def on_cancel(self, callback: Callable[[], None]) -> None:
        with self._lock:
            if not self._cancelled:
                self._callbacks.append(callback)
                return
        callback()


class PlanExecutor:
    """Execute one stored plan through a StepRunner, with write-ahead records.

    Args:
        ledger: The RunLedger that owns ownership and state transitions.
        step_runner: Launches one step attempt in the given work dir.
        base_work_dir: Root of the attempt layout:
            base/agent/session/plan/step/attempt-N.
        owner_instance_id: Execution owner recorded on every RunRecord.
        boot_id: Boot identity recorded on every RunRecord.
        input_roots: Workspace/read roots used to reject input symlink escapes;
            the plan itself does not carry them.

    """

    def __init__(
        self,
        ledger: RunLedger,
        step_runner: StepRunner,
        base_work_dir: str | Path,
        owner_instance_id: str,
        boot_id: str,
        *,
        input_roots: Sequence[str | Path],
    ) -> None:
        self._ledger = ledger
        self._runner = step_runner
        self._base = Path(base_work_dir)
        self._owner = owner_instance_id
        self._boot = boot_id
        self._input_roots = tuple(input_roots)

    # -- public -------------------------------------------------------------

    def execute(
        self,
        plan: ExecutionPlan,
        token: CancellationToken,
        on_step_done: Callable[[int, int, PlanStep, StepExecution], None] | None = None,
    ) -> PlanRun:
        """Run every step whose dependencies succeeded and return the PlanRun."""
        plan.verify_integrity()
        report = on_step_done or (lambda completed, total, step, result: None)
        total = len(plan.steps)
        deps = {step.id: set(step.needs) for step in plan.steps}
        order = [step.id for step in plan.steps]
        by_id = {step.id: step for step in plan.steps}
        statuses: dict[str, StepStatus] = {}
        executions: dict[str, StepExecution] = {}
        run_ids: dict[str, str | None] = {}
        pending = set(order)
        completed = 0
        memory_used = 0.0
        budget = plan.limits.memory_budget_gb
        max_parallel = max(1, plan.limits.max_parallel)
        running: dict[Future[tuple[StepExecution, str | None]], PlanStep] = {}

        def record(step: PlanStep, result: StepExecution, run_id: str | None) -> None:
            nonlocal completed
            executions[step.id] = result
            run_ids[step.id] = run_id
            statuses[step.id] = _step_status(step, result)
            completed += 1
            report(completed, total, step, result)

        def mark_pending_cancelled() -> None:
            for step_id in [sid for sid in order if sid in pending]:
                step = by_id[step_id]
                record(
                    step,
                    StepExecution(state=RunState.CANCELLED, error_code="cancelled"),
                    None,
                )
                pending.discard(step_id)

        with ThreadPoolExecutor(max_workers=max_parallel) as pool:
            while pending or running:
                if token.cancelled:
                    mark_pending_cancelled()
                else:
                    launched = False
                    for step_id in [sid for sid in order if sid in pending]:
                        step = by_id[step_id]
                        if len(deps[step_id]) != len(
                            [dep for dep in deps[step_id] if dep in statuses]
                        ):
                            continue  # a dependency has not finished yet
                        if any(statuses[dep] is not StepStatus.SUCCEEDED for dep in deps[step_id]):
                            record(
                                step,
                                StepExecution(state=None, error_code="dependency_failed"),
                                None,
                            )
                            pending.discard(step_id)
                            continue
                        if len(running) >= max_parallel:
                            continue
                        if memory_used + step.resources.memory_gb > budget:
                            continue
                        future = pool.submit(self._execute_step, plan, step, token)
                        running[future] = step
                        pending.discard(step_id)
                        memory_used += step.resources.memory_gb
                        launched = True
                    if not running:
                        if not launched and pending:
                            # Acyclic plans cannot reach this; fail closed anyway.
                            for step_id in [sid for sid in order if sid in pending]:
                                step = by_id[step_id]
                                record(
                                    step,
                                    StepExecution(
                                        state=None,
                                        error_code="dependency_unsatisfied",
                                    ),
                                    None,
                                )
                                pending.discard(step_id)
                        continue

                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in done:
                    step = running.pop(future)
                    memory_used -= step.resources.memory_gb
                    try:
                        result, run_id = future.result()
                    except Exception as exc:  # a runner must not take the plan down
                        result = StepExecution(
                            state=RunState.FAILED,
                            error_code="executor_error",
                            error=str(exc),
                        )
                        run_id = None
                    record(step, result, run_id)

        return PlanRun(
            run_id="planrun-" + uuid4().hex,
            plan_id=plan.plan_id,
            revision=plan.revision,
            session_id=plan.session_id,
            status=_plan_status(order, statuses, token),
            steps=tuple(
                StepRun(
                    step_id=step_id,
                    status=statuses[step_id],
                    run_id=run_ids.get(step_id),
                    work_dir=(
                        str(executions[step_id].work_dir)
                        if executions[step_id].work_dir is not None
                        else None
                    ),
                    exit_code=executions[step_id].exit_code,
                    error_code=executions[step_id].error_code,
                    error=executions[step_id].error,
                )
                for step_id in order
            ),
        )

    # -- one step -----------------------------------------------------------

    def _execute_step(
        self, plan: ExecutionPlan, step: PlanStep, token: CancellationToken
    ) -> tuple[StepExecution, str | None]:
        """Run one step with bounded retries; each attempt has its own work dir."""
        attempt = 1
        while True:
            result, run_id = self._attempt(plan, step, attempt, token)
            if result.state is not RunState.FAILED:
                return result, run_id
            if token.cancelled or attempt >= step.retry_policy.max_attempts:
                return result, run_id
            attempt += 1

    def _attempt(
        self, plan: ExecutionPlan, step: PlanStep, attempt: int, token: CancellationToken
    ) -> tuple[StepExecution, str | None]:
        work_dir = self._work_dir(plan, step, attempt)
        try:
            manifest = (
                build_input_manifest(step.inputs.values(), roots=self._input_roots)
                if step.inputs
                else InputManifest.empty()
            )
        except ValueError as exc:
            # An input escaped its roots or vanished: fail before any side effect.
            return (
                StepExecution(
                    state=RunState.FAILED,
                    work_dir=work_dir,
                    error_code="invalid_inputs",
                    error=str(exc),
                ),
                None,
            )
        key = compute_idempotency_key(plan, step, attempt, manifest)
        existing = self._ledger.find(idempotency_key=key)
        if existing is not None:
            return self._reuse(step, existing)

        try:
            record = self._ledger.prepare(
                plan,
                step,
                attempt,
                work_dir,
                manifest,
                idempotency_key=key,
                request={"inputs": dict(step.inputs), "params": dict(step.params)},
            )
        except (RunConflict, RunNotFound) as exc:
            return (
                StepExecution(
                    state=RunState.FAILED,
                    work_dir=work_dir,
                    error_code="run_conflict",
                    error=str(exc),
                ),
                None,
            )
        work_dir.mkdir(parents=True, exist_ok=True)
        execution = self._runner.run(
            step, dict(step.inputs), token, run_id=record.run_id, work_dir=work_dir
        )
        return self._finish(record, step, execution), record.run_id

    def _reuse(self, step: PlanStep, record: RunRecord) -> tuple[StepExecution, str | None]:
        work_dir = Path(record.work_dir) if record.work_dir else None
        state = record.state
        if state is RunState.SUCCEEDED:
            if not record.output_hashes_frozen:
                return (
                    StepExecution(
                        state=RunState.FAILED,
                        work_dir=work_dir,
                        error_code="unverified_success",
                        error="a succeeded record without frozen hashes cannot be reused",
                    ),
                    record.run_id,
                )
            check = verify_frozen(step, Path(record.work_dir), record.outputs or {})
            if check.ok:
                return (
                    StepExecution(
                        state=RunState.SUCCEEDED,
                        exit_code=record.exit_code,
                        work_dir=work_dir,
                        outputs=dict(check.hashes),
                    ),
                    record.run_id,
                )
            self._ledger.mark_verification(
                record.run_id, VerificationState.INVALID, actor=self._owner
            )
            return (
                StepExecution(
                    state=RunState.FAILED,
                    work_dir=work_dir,
                    error_code=check.error_code or "output_changed",
                    error=check.error,
                ),
                record.run_id,
            )
        if state is RunState.ACCEPTED_WITHOUT_EXIT_CODE:
            return (
                StepExecution(
                    state=RunState.ACCEPTED_WITHOUT_EXIT_CODE,
                    exit_code=record.exit_code,
                    work_dir=work_dir,
                    error_code="accepted_without_exit_code",
                    error=record.error,
                ),
                record.run_id,
            )
        if state in (RunState.INTERRUPTED, RunState.VERIFIED_WITHOUT_EXIT_CODE):
            return (
                StepExecution(
                    state=RunState.INTERRUPTED,
                    exit_code=record.exit_code,
                    work_dir=work_dir,
                    error_code=state.value,
                    error=record.error,
                ),
                record.run_id,
            )
        if state is RunState.CANCELLED:
            return (
                StepExecution(state=RunState.CANCELLED, work_dir=work_dir, error_code="cancelled"),
                record.run_id,
            )
        if state in (RunState.PRELAUNCH, RunState.RUNNING):
            return (
                StepExecution(
                    state=RunState.INTERRUPTED,
                    exit_code=record.exit_code,
                    work_dir=work_dir,
                    error_code=OPEN_RUN,
                    error=f"run {record.run_id} is {state.value}; recovery must reconcile it",
                ),
                record.run_id,
            )
        # FAILED (or any future terminal state): report it, never relaunch it.
        return (
            StepExecution(
                state=RunState.FAILED,
                exit_code=record.exit_code,
                work_dir=work_dir,
                error_code=record.state.value,
                error=record.error,
            ),
            record.run_id,
        )

    def _finish(self, record: RunRecord, step: PlanStep, execution: StepExecution) -> StepExecution:
        run_id = record.run_id
        work_dir = Path(record.work_dir)
        if execution.state is RunState.CANCELLED:
            self._ledger.finish(run_id, RunState.CANCELLED, exit_code=execution.exit_code)
            return StepExecution(
                state=RunState.CANCELLED,
                exit_code=execution.exit_code,
                work_dir=work_dir,
                error_code="cancelled",
                error=execution.error,
            )
        if execution.state is RunState.INTERRUPTED:
            self._ledger.finish(run_id, RunState.INTERRUPTED, exit_code=execution.exit_code)
            return StepExecution(
                state=RunState.INTERRUPTED,
                exit_code=execution.exit_code,
                work_dir=work_dir,
                error_code=execution.error_code or "interrupted",
                error=execution.error,
            )
        if execution.state is not RunState.SUCCEEDED:
            self._ledger.finish(
                run_id,
                RunState.FAILED,
                exit_code=execution.exit_code,
                result={"error_code": execution.error_code, "error": execution.error},
            )
            return StepExecution(
                state=RunState.FAILED,
                exit_code=execution.exit_code,
                work_dir=work_dir,
                error_code=execution.error_code,
                error=execution.error,
            )

        # The runner claims success: only the exit code and the outputs count.
        if execution.pid is not None:
            self._ledger.mark_running(run_id, execution.pid)
        verification: OutputVerification = verify_outputs(step, work_dir)
        if not verification.ok:
            self._ledger.finish(
                run_id,
                RunState.FAILED,
                exit_code=execution.exit_code,
                result={"error_code": verification.error_code, "error": verification.error},
            )
            return StepExecution(
                state=RunState.FAILED,
                exit_code=execution.exit_code,
                work_dir=work_dir,
                error_code=verification.error_code,
                error=verification.error,
            )
        if execution.pid is None:
            # The ledger only freezes outputs of a RUNNING record; without a pid
            # there is no proof the side effect ran, so success is impossible.
            self._ledger.finish(
                run_id,
                RunState.FAILED,
                exit_code=execution.exit_code,
                result={"error_code": MISSING_PID},
            )
            return StepExecution(
                state=RunState.FAILED,
                exit_code=execution.exit_code,
                work_dir=work_dir,
                error_code=MISSING_PID,
                error="the runner reported success without a pid",
            )
        self._ledger.freeze_outputs(run_id, verification.hashes)
        self._ledger.mark_verification(run_id, VerificationState.VERIFIED)
        if execution.exit_code is None:
            self._ledger.finish(run_id, RunState.VERIFIED_WITHOUT_EXIT_CODE)
            return StepExecution(
                state=RunState.INTERRUPTED,
                exit_code=None,
                work_dir=work_dir,
                error_code="verified_without_exit_code",
                error="the exit code was lost; a human must accept or cancel",
            )
        if execution.exit_code != 0:
            self._ledger.finish(
                run_id,
                RunState.FAILED,
                exit_code=execution.exit_code,
                result={"error_code": "runner_failed"},
            )
            return StepExecution(
                state=RunState.FAILED,
                exit_code=execution.exit_code,
                work_dir=work_dir,
                error_code="runner_failed",
                error=f"the runner exited with {execution.exit_code}",
            )
        self._ledger.finish(
            run_id,
            RunState.SUCCEEDED,
            exit_code=0,
            result={"artifacts": list(verification.artifacts)},
        )
        return StepExecution(
            state=RunState.SUCCEEDED,
            exit_code=0,
            work_dir=work_dir,
            outputs=dict(verification.hashes),
        )

    def _work_dir(self, plan: ExecutionPlan, step: PlanStep, attempt: int) -> Path:
        return (
            self._base / "agent" / plan.session_id / plan.plan_id / step.id / f"attempt-{attempt}"
        )


def _step_status(step: PlanStep, result: StepExecution) -> StepStatus:
    if result.state is RunState.FAILED:
        return StepStatus.FAILED_OPTIONAL if step.optional else StepStatus.FAILED
    if result.state is RunState.SUCCEEDED:
        return StepStatus.SUCCEEDED
    if result.state is RunState.CANCELLED:
        return StepStatus.CANCELLED
    if result.state is RunState.INTERRUPTED:
        return StepStatus.INTERRUPTED
    if result.state is None:
        return StepStatus.SKIPPED
    if result.state is RunState.ACCEPTED_WITHOUT_EXIT_CODE:
        return StepStatus.SUCCEEDED_WITH_WARNINGS
    return StepStatus.FAILED


def _plan_status(
    order: Sequence[str], statuses: Mapping[str, StepStatus], token: CancellationToken
) -> PlanStatus:
    observed = [statuses[step_id] for step_id in order]
    if token.cancelled or StepStatus.CANCELLED in observed:
        return PlanStatus.CANCELLED
    if StepStatus.INTERRUPTED in observed:
        return PlanStatus.INTERRUPTED
    if StepStatus.FAILED in observed:
        return PlanStatus.FAILED
    if any(
        status
        in (StepStatus.FAILED_OPTIONAL, StepStatus.SKIPPED, StepStatus.SUCCEEDED_WITH_WARNINGS)
        for status in observed
    ):
        return PlanStatus.SUCCEEDED_WITH_WARNINGS
    return PlanStatus.SUCCEEDED
