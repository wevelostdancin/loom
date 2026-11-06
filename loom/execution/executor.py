"""PlanExecutor: the only place a stored plan turns into side effects.

One dependency-ready scheduler, bounded by the plan's limits, turns each step
into a write-ahead RunRecord before the runner is called, verifies the declared
outputs, freezes their hashes once, and refuses every path that could report
success without proof:

* a non-zero exit can never succeed, even when outputs exist, and it is never
  verified or frozen;
* a missing exit code becomes verified_without_exit_code, never succeeded;
* a fresh attempt always gets a fresh work directory;
* only the caller that created the RunRecord may launch it, so two executors
  racing on one plan cannot duplicate a side effect;
* an existing succeeded record is reused only while its frozen hashes still
  match and its verification was never invalidated;
* a retry happens only for an attempt that actually ran and failed, never for a
  reuse verdict, a missing pid or a conflicting key;
* cancellation never returns while a started runner is still live.

The executor writes no events and no facts: it returns a PlanRun and lets the
session layer (Task 6) project it.
"""

from __future__ import annotations

import contextlib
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
    OutputEscapeError,
    PlanRun,
    PlanStatus,
    PlanStep,
    StepRun,
    StepStatus,
    step_reference,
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
#: A step that can never fit the plan memory budget.
MEMORY_BUDGET_EXCEEDED = "memory_budget_exceeded"
#: Attempts this process is launching right now, keyed by run_id. The ledger's
#: created flag separates processes; this set separates threads of one process
#: (they share the same owner and boot identity), so an adopted prelaunch record
#: cannot be launched twice by two executors of the same process.
_IN_FLIGHT: set[str] = set()
_IN_FLIGHT_LOCK = threading.Lock()


def _claim_attempt(run_id: str) -> bool:
    """Reserve the launch of one attempt in this process; False if in flight."""
    with _IN_FLIGHT_LOCK:
        if run_id in _IN_FLIGHT:
            return False
        _IN_FLIGHT.add(run_id)
        return True


def _release_attempt(run_id: str) -> None:
    with _IN_FLIGHT_LOCK:
        _IN_FLIGHT.discard(run_id)


#: Failures of a freshly launched attempt that the retry policy may repeat.
_RETRYABLE_ERROR_CODES = frozenset(
    {
        "runner_failed",
        "missing_required_output",
        "empty_output",
        "unreadable_output",
        "output_escaped",
    }
)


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
        resume: bool = False,
    ) -> StepExecution: ...


class CancellationToken:
    """Cooperative cancellation shared by the executor and every runner.

    Callbacks fire once, on the cancelling thread, and a callback registered
    after cancellation fires immediately. A failing callback never breaks the
    cancellation of the remaining work. execute() clears the callback list
    before it returns, so nothing fires after the execution it belonged to.
    A token belongs to one execution: sharing one token between concurrent
    execute() calls is unsupported, because the first return clears the other
    execution's pending callbacks.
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

    def remove_callback(self, callback: Callable[[], None]) -> None:
        with self._lock:
            if callback in self._callbacks:
                self._callbacks.remove(callback)

    def clear(self) -> None:
        """Drop every pending callback; a finished execution must not fire later."""
        with self._lock:
            self._callbacks.clear()


class _InputError(Exception):
    """An input reference cannot be resolved to a real artifact."""


class PlanExecutor:
    """Execute one stored plan through a StepRunner, with write-ahead records.

    Args:
        ledger: The RunLedger that owns ownership and state transitions. The
            records are owned by the ledger's owner/boot pair.
        step_runner: Launches one step attempt in the given work dir.
        base_work_dir: Root of the attempt layout:
            base/agent/session/plan/step/attempt-N.
        owner_instance_id: Audit actor for verification invalidation and
            attribution (ownership itself belongs to the ledger).
        boot_id: Boot identity of this executor, kept for attribution.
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
        *,
        allow_superseded: bool = False,
        tool_call_id: str | None = None,
    ) -> PlanRun:
        """Run every step whose dependencies succeeded and return the PlanRun.

        allow_superseded is the explicit replay of a stored revision that is no
        longer the session active one (the QC preflight is activated before the
        main plan). It never weakens the guard for the main lineage: only the
        caller that owns such a revision passes it.
        """
        plan.verify_integrity()
        report = on_step_done or (lambda completed, total, step, result: None)
        total = len(plan.steps)
        deps = _dependencies(plan)
        order = [step.id for step in plan.steps]
        by_id = {step.id: step for step in plan.steps}
        statuses: dict[str, StepStatus] = {}
        executions: dict[str, StepExecution] = {}
        run_ids: dict[str, str | None] = {}
        work_dirs: dict[str, Path] = {}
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

        try:
            with ThreadPoolExecutor(max_workers=max_parallel) as pool:
                while pending or running:
                    if token.cancelled:
                        mark_pending_cancelled()
                    else:
                        progress = False
                        for step_id in [sid for sid in order if sid in pending]:
                            step = by_id[step_id]
                            if step.resources.memory_gb > budget:
                                # It can never be scheduled; a skipped required
                                # step must never read as success with warnings.
                                record(
                                    step,
                                    StepExecution(
                                        state=RunState.FAILED,
                                        error_code=MEMORY_BUDGET_EXCEEDED,
                                        error=(
                                            f"step {step.id!r} needs"
                                            f" {step.resources.memory_gb} GB, above the"
                                            f" plan budget of {budget} GB"
                                        ),
                                    ),
                                    None,
                                )
                                pending.discard(step_id)
                                progress = True
                                continue
                            if len(deps[step_id]) != len(
                                [dep for dep in deps[step_id] if dep in statuses]
                            ):
                                continue  # a dependency has not finished yet
                            if any(
                                statuses[dep] is not StepStatus.SUCCEEDED for dep in deps[step_id]
                            ):
                                record(
                                    step,
                                    StepExecution(state=None, error_code="dependency_failed"),
                                    None,
                                )
                                pending.discard(step_id)
                                progress = True
                                continue
                            if len(running) >= max_parallel:
                                continue
                            if memory_used + step.resources.memory_gb > budget:
                                continue
                            future = pool.submit(
                                self._execute_step,
                                plan,
                                step,
                                token,
                                work_dirs,
                                allow_superseded,
                                tool_call_id,
                            )
                            running[future] = step
                            pending.discard(step_id)
                            memory_used += step.resources.memory_gb
                            progress = True
                        if not running:
                            if not progress and pending:
                                # A full pass that neither launched nor recorded
                                # anything can never make progress; fail closed.
                                for step_id in [sid for sid in order if sid in pending]:
                                    step = by_id[step_id]
                                    record(
                                        step,
                                        StepExecution(
                                            state=RunState.FAILED,
                                            error_code="unschedulable",
                                            error="no dependency can be satisfied",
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
        finally:
            token.clear()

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
        self,
        plan: ExecutionPlan,
        step: PlanStep,
        token: CancellationToken,
        work_dirs: Mapping[str, Path],
        allow_superseded: bool = False,
        tool_call_id: str | None = None,
    ) -> tuple[StepExecution, str | None]:
        """Run one step with bounded retries; each attempt has its own work dir."""
        attempt = 1
        while True:
            result, run_id, retryable = self._attempt(
                plan, step, attempt, token, work_dirs, allow_superseded, tool_call_id
            )
            if result.state is RunState.SUCCEEDED and result.work_dir is not None:
                work_dirs[step.id] = result.work_dir  # type: ignore[index]
            if not retryable or token.cancelled or attempt >= step.retry_policy.max_attempts:
                return result, run_id
            attempt += 1

    def _attempt(
        self,
        plan: ExecutionPlan,
        step: PlanStep,
        attempt: int,
        token: CancellationToken,
        work_dirs: Mapping[str, Path],
        allow_superseded: bool = False,
        tool_call_id: str | None = None,
    ) -> tuple[StepExecution, str | None, bool]:
        try:
            work_dir = self._work_dir(plan, step, attempt)
        except ValueError as exc:
            return (
                StepExecution(state=RunState.FAILED, error_code="invalid_work_dir", error=str(exc)),
                None,
                False,
            )
        try:
            inputs, referenced = self._resolve_inputs(plan, step, work_dirs)
        except _InputError as exc:
            # An input escaped its roots or references a missing artifact:
            # fail before any side effect.
            return (
                StepExecution(
                    state=RunState.FAILED,
                    work_dir=work_dir,
                    error_code="invalid_inputs",
                    error=str(exc),
                ),
                None,
                False,
            )
        # Literal inputs may only come from the workspace/read roots; the base
        # work dir is a root exclusively for artifacts resolved from $steps, so
        # a directory literal cannot pull another session's artifacts in.
        literal_paths = [value for name, value in inputs.items() if name not in referenced]
        reference_paths = [value for name, value in inputs.items() if name in referenced]
        try:
            manifests: list[InputManifest] = []
            if literal_paths:
                manifests.append(build_input_manifest(literal_paths, roots=self._input_roots))
            if reference_paths:
                manifests.append(build_input_manifest(reference_paths, roots=(self._base,)))
            manifest = InputManifest.combined(*manifests) if manifests else InputManifest.empty()
        except ValueError as exc:
            return (
                StepExecution(
                    state=RunState.FAILED,
                    work_dir=work_dir,
                    error_code="invalid_inputs",
                    error=str(exc),
                ),
                None,
                False,
            )
        key = compute_idempotency_key(plan, step, attempt, manifest)
        try:
            record, created = self._ledger.prepare_for_launch(
                plan,
                step,
                attempt,
                work_dir,
                manifest,
                idempotency_key=key,
                request={"inputs": dict(inputs), "params": dict(step.params)},
                allow_superseded=allow_superseded,
                # The agent tool call that asked for this plan: reconciliation
                # matches an unanswered call to the runs it produced.
                tool_call_id=tool_call_id,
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
                False,
            )
        if not created:
            if not self._relaunchable_prelaunch(record, step):
                # Another executor or process owns this attempt: it must not be
                # launched twice, whatever the record currently says.
                result, run_id = self._reuse(step, record)
                return result, run_id, False
            # Recovery adopted this attempt and nothing ran: the record's work
            # dir is the one the attempt owns, and launching it is that same
            # attempt, not a duplicate side effect.
            work_dir = Path(record.work_dir)
        if not _claim_attempt(record.run_id):
            # This process is already launching this attempt on another thread
            # (two executors share the same owner and boot identity).
            result, run_id = self._reuse(step, record)
            return result, run_id, False
        work_dir.mkdir(parents=True, exist_ok=True)
        try:
            try:
                execution = self._runner.run(
                    step, inputs, token, run_id=record.run_id, work_dir=work_dir
                )
            except Exception as exc:  # the runner must not take the plan down
                with contextlib.suppress(Exception):  # the record stays open; Task 8 owns it
                    self._ledger.finish(
                        record.run_id,
                        RunState.INTERRUPTED,
                        result={"error_code": "runner_error", "error": str(exc)},
                    )
                return (
                    StepExecution(
                        state=RunState.INTERRUPTED,
                        work_dir=work_dir,
                        error_code="executor_error",
                        error=str(exc),
                    ),
                    record.run_id,
                    False,
                )
            except BaseException as exc:
                # A session-level abort (a BaseException outside Exception, e.g. a
                # refusal or a cancel) is not a plan outcome: close the write-ahead
                # record and let the session handler decide, never a step result.
                with contextlib.suppress(Exception):
                    self._ledger.finish(
                        record.run_id,
                        RunState.CANCELLED,
                        result={"error_code": "session_aborted", "error": str(exc)},
                    )
                raise
            result = self._finish(record, step, execution)
            retryable = (
                result.state is RunState.FAILED
                and (result.error_code or "") in _RETRYABLE_ERROR_CODES
            )
            return result, record.run_id, retryable
        finally:
            _release_attempt(record.run_id)

    def _relaunchable_prelaunch(self, record: RunRecord, step: PlanStep) -> bool:
        """An adopted prelaunch record with no trace of a side effect.

        The write-ahead record precedes the launch, so a PRELAUNCH row with no
        launch lock, no launch record, no pid and no work artifacts means the
        side effect never started. When this process owns the row (recovery
        adopted it after proving the previous owner dead), retrying it is the
        same attempt, not a second side effect. A row owned by anyone else is
        never launched: the executor cannot prove that owner is gone.
        """
        # The launch record names live in the runner module, which imports this
        # one: the check is the only place the executor needs them.
        from loom.execution.nextflow_runner import LAUNCH_JSON, LAUNCH_LOCK

        if record.state is not RunState.PRELAUNCH:
            return False
        if record.pid is not None or record.launch_lock:
            return False
        if (record.owner_instance_id, record.boot_id) != (self._owner, self._boot):
            return False
        work_dir = Path(record.work_dir)
        for name in (LAUNCH_JSON, LAUNCH_LOCK, "trace.txt", ".nextflow.log", "runner.log"):
            if (work_dir / name).exists():
                return False
        for contract in step.outputs:
            try:
                if contract.resolve_matches(work_dir):
                    return False
            except (OSError, RuntimeError, ValueError):
                return False
        return True

    def _resolve_inputs(
        self,
        plan: ExecutionPlan,
        step: PlanStep,
        work_dirs: Mapping[str, Path],
    ) -> tuple[dict[str, str], set[str]]:
        """Resolve step references; also return the names that were references."""
        resolved: dict[str, str] = {}
        referenced: set[str] = set()
        for name, raw in step.inputs.items():
            try:
                reference = step_reference(raw)
            except ValueError as exc:
                raise _InputError(str(exc)) from exc
            if reference is None:
                # A literal path must already live in the workspace/read roots;
                # only resolved $steps artifacts may come from the base dir.
                if not _is_allowed(Path(raw), self._input_roots):
                    raise _InputError(
                        f"step {step.id!r} input {name!r} is outside the workspace"
                        f" and read roots: {raw!r}"
                    )
                resolved[name] = raw
                continue
            dependency_id, output_name = reference
            dependency = next(
                (candidate for candidate in plan.steps if candidate.id == dependency_id),
                None,
            )
            if dependency is None:
                raise _InputError(
                    f"step {step.id!r} input {name!r} references unknown step {dependency_id!r}"
                )
            work_dir = work_dirs.get(dependency_id)
            if work_dir is None:
                raise _InputError(
                    f"step {step.id!r} input {name!r} references step {dependency_id!r},"
                    " which has not produced outputs"
                )
            contract = next(
                (output for output in dependency.outputs if output.name == output_name),
                None,
            )
            if contract is None:
                raise _InputError(
                    f"step {step.id!r} input {name!r} references unknown output"
                    f" {output_name!r} of step {dependency_id!r}"
                )
            try:
                matches = contract.resolve_matches(work_dir)
            except (OutputEscapeError, OSError, RuntimeError, ValueError) as exc:
                raise _InputError(
                    f"step {step.id!r} input {name!r} cannot resolve {raw!r}: {exc}"
                ) from exc
            if not matches:
                raise _InputError(
                    f"step {step.id!r} input {name!r} references {raw!r},"
                    " but that artifact does not exist"
                )
            referenced.add(name)
            resolved[name] = str(matches[0])
        return resolved, referenced

    def _reuse(self, step: PlanStep, record: RunRecord) -> tuple[StepExecution, str | None]:
        work_dir = Path(record.work_dir) if record.work_dir else None
        state = record.state
        if record.verification_state is VerificationState.INVALID:
            # The ledger makes invalid final; disk bytes must never resurrect it.
            return (
                StepExecution(
                    state=RunState.FAILED,
                    work_dir=work_dir,
                    error_code="output_changed",
                    error="the recorded verification is invalid; the result can never be reused",
                ),
                record.run_id,
            )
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
        # FAILED: report the original failure, never relaunch it here.
        detail = record.result if isinstance(record.result, Mapping) else {}
        recorded_error = detail.get("error")
        return (
            StepExecution(
                state=RunState.FAILED,
                exit_code=record.exit_code,
                work_dir=work_dir,
                error_code=str(detail.get("error_code") or record.state.value),
                error=record.error or (str(recorded_error) if recorded_error else None),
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
        if execution.exit_code is not None and execution.exit_code != 0:
            # A failed attempt is never verified or frozen.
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
        """The attempt's work dir, scoped by session, plan, revision and attempt.

        The revision segment mirrors the ledger's uniqueness: (plan_id,
        revision, step_id, attempt) is one side effect, so an identical
        re-proposal at revision N+1 gets its own directory. Sharing the parent
        would put revision N's outputs and launch record in front of revision
        N+1 -- a real runner would refuse with "existing_run", and a runner
        without that guard could verify stale outputs as the new revision.
        """
        base = self._base.resolve()
        work = (
            base
            / "agent"
            / plan.session_id
            / plan.plan_id
            / f"r{plan.revision}"
            / step.id
            / f"attempt-{attempt}"
        ).resolve()
        if work != base and base not in work.parents:
            raise ValueError(f"work dir {work} escapes the base dir {base}")
        return work


def _dependencies(plan: ExecutionPlan) -> dict[str, set[str]]:
    """Explicit needs plus the implicit dependency of every $steps reference."""
    deps: dict[str, set[str]] = {}
    for step in plan.steps:
        referenced: set[str] = set()
        for raw in step.inputs.values():
            reference = step_reference(raw)
            if reference is not None:
                referenced.add(reference[0])
        deps[step.id] = set(step.needs) | referenced
    return deps


def _is_allowed(path: Path, roots: Sequence[str | Path]) -> bool:
    """True when the path resolves inside one of the workspace/read roots."""
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return False
    for root in roots:
        try:
            root_path = Path(root).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if resolved == root_path or root_path in resolved.parents:
            return True
    return False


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
