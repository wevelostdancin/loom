"""The agent's plan tools: run_plan and read_run (spec section 6).

A model proposal is compiled by the server into an immutable ExecutionPlan,
saved through PlanStore and executed by the one PlanExecutor; the tool never
launches a process itself. Identity, limits and policy are server-owned, so a
proposal cannot inject them (extra="forbid" refuses the attempt outright).

read_run is the read side of the same ledger: the status, the per-step exit
codes, the frozen outputs and a bounded log tail of a run the session owns.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import Field, ValidationError

from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.execution.executor import StepExecution
from loom.execution.ledger import RunNotFound, RunRecord
from loom.execution.models import (
    ExecutionPlan,
    PlanProposal,
    PlanRun,
    PlanStatus,
    PlanStep,
    StepRun,
    StepStatus,
)
from loom.execution.plan_store import PlanConflict
from loom.execution.service import PlanService
from loom.healing.patterns import failure_facts

__all__ = [
    "INVALID_PLAN",
    "MAX_LOG_CHARS",
    "PLAN_CONFLICT",
    "PLAN_FAILED",
    "PLAN_HAS_NO_RUNS",
    "UNKNOWN_RUN",
    "PipelineTools",
    "ReadRunArgs",
    "RunPlanArgs",
]

#: The proposal cannot become a plan (unknown pipeline, bad params, bad graph).
INVALID_PLAN = "invalid_plan"
#: The session already has an open RunRecord: a new revision must wait.
PLAN_CONFLICT = "plan_conflict"
#: The plan ran but did not succeed; the per-step detail travels in data.
PLAN_FAILED = "plan_failed"
#: No RunRecord with this id belongs to this session.
UNKNOWN_RUN = "unknown_run"
#: The plan id belongs to this session, but the plan has not produced a run.
PLAN_HAS_NO_RUNS = "plan_has_no_runs"

#: How much of a run log the model sees (the file itself stays on disk).
MAX_LOG_CHARS = 4_000

#: (completed, total, step, execution) of one finished step attempt.
StepDone = Callable[[int, int, PlanStep, StepExecution], None]
#: One repair revision published to the session.
Intervention = Callable[[dict], None]
#: The plan a run_plan call just stored, called BEFORE it executes.
PlanSaved = Callable[[ExecutionPlan], None]


class RunPlanArgs(ToolArgs):
    """The only thing the model may send: a declarative plan proposal."""

    proposal: PlanProposal = Field(
        description=(
            "Plan to run: {goal, steps: [{id, pipeline, inputs, params, needs, "
            "optional, reference}]}. Inputs are paths (the data dir or an earlier "
            "run's output); params are manifest parameters. A step of a "
            "reference-required pipeline names reference {organism, assembly, "
            "source_release?}; the compiler resolves it against the registry. "
            "A step may instead name your own Nextflow script with script "
            "(workspace-relative .nf) plus outputs [{name, glob, kind}]: the run "
            "is verified against those outputs exactly like a registry pipeline, "
            "and promote can then turn it into a registry entry."
        )
    )


class ReadRunArgs(ToolArgs):
    """A run id or plan id the session owns (both come from run_plan)."""

    run_id: str = Field(
        min_length=1,
        description="Run id from run_plan, one of its steps, or the plan id.",
    )


#: Recall a failure: facts in, the closest remembered patterns out.
FailureMemory = Callable[[dict[str, Any]], list[dict[str, Any]]]


def _proposal_error(exc: ValidationError) -> str:
    """Compact, model-readable rendering of a proposal validation failure."""
    details = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"]) or "proposal"
        details.append(f"{location}: {error['msg']}")
    return f"invalid proposal ({'; '.join(details)})"


def _record_detail(record: RunRecord) -> tuple[str | None, str | None]:
    """The failure detail a RunRecord carries (the executor stores it in result)."""
    detail = record.result if isinstance(record.result, Mapping) else {}
    error_code = detail.get("error_code")
    error = record.error or detail.get("error")
    return (
        str(error_code) if error_code else None,
        str(error) if error else None,
    )


def _log_tail(work_dir: str | None) -> str:
    """The last MAX_LOG_CHARS characters of the attempt's runner.log, or ''."""
    if not work_dir:
        return ""
    path = Path(work_dir) / "runner.log"
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - MAX_LOG_CHARS))
            raw = handle.read()
    except OSError:
        return ""
    return raw.decode("utf-8", errors="replace")[-MAX_LOG_CHARS:]


def _plan_state(records: Sequence[RunRecord]) -> str:
    """Aggregate state of a plan's latest per-step RunRecords.

    Failure dominates (a plan is not a success while one step failed); an open
    or interrupted step is reported as itself; otherwise the plan succeeded.
    """
    states = {record.state.value for record in records}
    for state in ("cancelled", "failed", "interrupted", "verified_without_exit_code"):
        if state in states:
            return state
    for state in ("running", "prelaunch"):
        if state in states:
            return state
    if states <= {"succeeded", "accepted_without_exit_code"}:
        return "succeeded"
    return "unknown"


class PipelineTools:
    """run_plan/read_run bound to one session's PlanService."""

    def __init__(
        self,
        *,
        plan_service: PlanService,
        on_step_done: StepDone | None = None,
        on_intervention: Intervention | None = None,
        on_plan_saved: PlanSaved | None = None,
        on_failure: FailureMemory | None = None,
    ) -> None:
        self._service = plan_service
        self._on_step_done = on_step_done
        self._on_intervention = on_intervention
        # A failed plan is remembered and answered with the closest past
        # failures (loom.healing.patterns): the agent recalls instead of
        # rediscovering the same incompatibility on every dataset.
        self._on_failure = on_failure
        # The durable lineage-root pointer is written here, between save and
        # execute: a crash inside the execution must not lose the plan the
        # ledger records belong to (Task 7 carry-over).
        self._on_plan_saved = on_plan_saved
        # The provider id of the call the loop is executing right now (set by
        # the loop's before_tool hook): it is persisted on the RunRecord, so a
        # resumed session matches an unanswered call to the runs it produced.
        self._tool_call_id: str | None = None

    def begin_call(self, tool_call_id: str | None) -> None:
        """Record the tool call the loop is about to execute."""
        self._tool_call_id = tool_call_id

    # -- run_plan -------------------------------------------------------------

    def run_plan(self, args: Mapping[str, Any]) -> ToolResult:
        """Compile, save and execute a proposal through the one executor."""
        try:
            proposal = PlanProposal.model_validate(args.get("proposal"))
        except ValidationError as exc:  # the dispatcher validates first: defense in depth
            return ToolResult(ok=False, error_code=INVALID_PLAN, error=_proposal_error(exc))
        try:
            plan = self._service.compile_proposal(proposal)
        except (KeyError, ValueError) as exc:
            return ToolResult(ok=False, error_code=INVALID_PLAN, error=f"invalid plan: {exc}")
        try:
            self._service.save(plan)
        except PlanConflict as exc:
            # An open RunRecord of this session blocks a new revision: the
            # model must read the run, not start a second side effect.
            return ToolResult(ok=False, error_code=PLAN_CONFLICT, error=str(exc))
        if self._on_plan_saved is not None:
            self._on_plan_saved(plan)
        try:
            run, interventions = self._service.execute_with_repairs(
                plan,
                on_step_done=self._on_step_done,
                on_intervention=self._on_intervention,
                tool_call_id=self._tool_call_id,
            )
        except Exception as exc:  # a refused execution is a result, not a crash
            return ToolResult(
                ok=False, error_code=PLAN_FAILED, error=f"plan execution failed: {exc}"
            )
        return self._plan_result(run, interventions)

    def _plan_result(self, run: PlanRun, interventions: Sequence[dict]) -> ToolResult:
        """Project one PlanRun into the model-facing result."""
        steps = [
            {
                "id": step.step_id,
                "status": step.status.value,
                "run_id": step.run_id,
                "work_dir": step.work_dir,
                "exit_code": step.exit_code,
                "error_code": step.error_code,
                "error": step.error,
            }
            for step in run.steps
        ]
        run_id = next((step.run_id for step in run.steps if step.run_id), None)
        data: dict[str, Any] = {
            "plan_id": run.plan_id,
            "revision": run.revision,
            "run_id": run_id,
            "status": run.status.value,
            "steps": steps,
            "interventions": list(interventions),
        }
        summary = f"plan {run.plan_id} rev {run.revision}: {run.status.value}"
        if steps:
            summary += "; steps: " + ", ".join(f"{step['id']}={step['status']}" for step in steps)
        succeeded = run.status in (PlanStatus.SUCCEEDED, PlanStatus.SUCCEEDED_WITH_WARNINGS)
        if succeeded:
            return ToolResult(ok=True, output=summary, summary=summary, data=data, run_id=run_id)
        failed = next(
            (
                step
                for step in run.steps
                if step.status in (StepStatus.FAILED, StepStatus.FAILED_OPTIONAL)
            ),
            None,
        )
        if failed is not None:
            error = (
                f"plan failed at step {failed.step_id!r}"
                f" ({failed.error_code or failed.status.value})"
                + (f": {failed.error}" if failed.error else "")
            )
            similar = self._remember_failure(failed, run, interventions)
            repaired = any(
                isinstance(item.get("before"), Mapping)
                and item["before"].get("run_id") == failed.run_id
                for item in interventions
            )
            if not repaired:
                # No deterministic strategy matched: the agent must diagnose
                # before re-running, or it will spend the next attempt on the
                # same failure. The work dir is the evidence it needs.
                error += (
                    "; no automatic repair matched this failure: inspect the work dir"
                    " (read_run or a subagent) before re-running the step"
                )
            if similar:
                # The model reads the error text, not the structured data: the
                # hint must be in the sentence, not in a payload nobody renders.
                error += "; seen before: " + "; ".join(
                    f"{item.get('error_class') or 'unknown'}"
                    f" (fix: {', '.join(item.get('fix') or []) or 'none recorded'})"
                    for item in similar
                )
        else:
            error = f"plan {run.status.value}"
        return ToolResult(
            ok=False,
            error_code=PLAN_FAILED,
            error=error,
            summary=summary,
            data=data,
            run_id=run_id,
        )

    def _remember_failure(
        self,
        failed: StepRun,
        run: PlanRun,
        interventions: Sequence[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Recall similar past failures, then remember this one.

        The recall happens first: the current failure must not answer itself.
        The strategies that already ran on THIS attempt are passed on, so the
        remembered pattern says what was tried, not only what broke.
        Everything is best-effort — a memory backend that is down costs the
        hint, never the run.
        """
        if self._on_failure is None:
            return []
        facts = failure_facts(
            pipeline=self._pipeline_of(run, failed.step_id),
            error_class=str(failed.error_code or failed.status.value),
            exit_code=failed.exit_code,
            error=str(failed.error or ""),
            log_tail=_log_tail(failed.work_dir),
        )
        applied = [
            item
            for item in interventions
            if isinstance(item.get("before"), Mapping)
            and item["before"].get("run_id") == failed.run_id
        ]
        try:
            return self._on_failure({**facts, "interventions": applied})
        except Exception:  # a hint that cannot be built never fails the tool
            return []

    def _pipeline_of(self, run: PlanRun, step_id: str) -> str | None:
        """The pipeline name of one step of this run, when the plan is loadable.

        PlanRun carries no pipeline name, and a recall without it loses the
        token that separates two assays failing the same way.
        """
        try:
            plan = self._service.load(run.plan_id, run.revision)
        except Exception:  # a plan that cannot be loaded costs a token, not the run
            return None
        return next((step.pipeline for step in plan.steps if step.id == step_id), None)

    # -- read_run -------------------------------------------------------------

    def read_run(self, args: Mapping[str, Any]) -> ToolResult:
        """Status, exit codes, outputs and a bounded log tail of one run or plan."""
        run_id = str(args.get("run_id") or "")
        if run_id.startswith("plan-"):
            return self._read_plan(run_id)
        try:
            record = self._service.record(run_id)
        except RunNotFound:
            return ToolResult(ok=False, error_code=UNKNOWN_RUN, error=f"unknown run id {run_id!r}")
        steps = [self._record_entry(item) for item in self._revision_records(record)]
        error_code, error = _record_detail(record)
        data: dict[str, Any] = {
            "run_id": record.run_id,
            "session_id": record.session_id,
            "plan_id": record.plan_id,
            "revision": record.revision,
            "step_id": record.step_id,
            "attempt": record.attempt,
            "state": record.state.value,
            "verification": record.verification_state.value,
            "exit_code": record.exit_code,
            "work_dir": record.work_dir,
            "error_code": error_code,
            "error": error,
            "outputs": self._outputs(record),
            "steps": steps,
            "log_tail": _log_tail(record.work_dir),
        }
        summary = f"run {run_id}: {record.state.value}"
        if record.exit_code is not None:
            summary += f" (exit code {record.exit_code})"
        if steps:
            summary += "; steps: " + ", ".join(
                f"{step['step_id']}={step['state']}" for step in steps
            )
        if error:
            summary += f"; error: {error}"
        return ToolResult(ok=True, output=summary, summary=summary, data=data, run_id=run_id)

    def _read_plan(self, plan_id: str) -> ToolResult:
        """Project a plan id onto the run records of its latest revision.

        run_plan returns plan-<hex> next to the per-step run ids; a model that
        echoes the plan id back must get the plan's runs, not "unknown run".
        """
        records = [record for record in self._service.records() if record.plan_id == plan_id]
        if not records:
            if not self._service.plan_revisions(plan_id):
                return ToolResult(
                    ok=False,
                    error_code=UNKNOWN_RUN,
                    error=f"unknown run or plan id {plan_id!r}",
                )
            return ToolResult(
                ok=False,
                error_code=PLAN_HAS_NO_RUNS,
                error=f"plan {plan_id!r} has no runs yet: execute it with run_plan first",
            )
        revision = max(record.revision for record in records)
        latest: dict[str, RunRecord] = {}
        for record in records:
            if record.revision != revision:
                continue
            current = latest.get(record.step_id)
            if current is None or record.attempt >= current.attempt:
                latest[record.step_id] = record
        ordered = sorted(latest.values(), key=lambda item: item.step_id)
        steps = [self._record_entry(record) for record in ordered]
        outputs = [output for step in steps for output in step["outputs"]]
        state = _plan_state(ordered)
        first = ordered[0]
        data: dict[str, Any] = {
            "run_id": first.run_id,
            "session_id": first.session_id,
            "plan_id": plan_id,
            "revision": revision,
            "state": state,
            "steps": steps,
            "outputs": outputs,
            "log_tail": _log_tail(first.work_dir),
        }
        summary = f"plan {plan_id} rev {revision}: {state}"
        if steps:
            summary += "; steps: " + ", ".join(
                f"{step['step_id']}={step['state']}" for step in steps
            )
        return ToolResult(ok=True, output=summary, summary=summary, data=data, run_id=first.run_id)

    def _revision_records(self, record: RunRecord) -> list[RunRecord]:
        """Latest record per step of the run's plan revision (the plan lineage)."""
        latest: dict[str, RunRecord] = {}
        for item in self._service.records():
            if item.plan_id != record.plan_id or item.revision != record.revision:
                continue
            latest[item.step_id] = item
        return list(latest.values())

    def _record_entry(self, record: RunRecord) -> dict[str, Any]:
        error_code, error = _record_detail(record)
        return {
            "step_id": record.step_id,
            "attempt": record.attempt,
            "state": record.state.value,
            "verification": record.verification_state.value,
            "exit_code": record.exit_code,
            "work_dir": record.work_dir,
            "outputs": self._outputs(record),
            "error_code": error_code,
            "error": error,
        }

    @staticmethod
    def _outputs(record: RunRecord) -> list[dict[str, str]]:
        """The frozen outputs as absolute paths (what a chained step can consume)."""
        if not record.outputs:
            return []
        return [
            {"path": str(Path(record.work_dir) / relative), "sha256": str(digest)}
            for relative, digest in sorted(record.outputs.items())
        ]

    # -- registry -------------------------------------------------------------

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="run_plan",
                description=(
                    "Compile and run a plan on workspace inputs; returns the plan "
                    "id, a run id and every step's status/exit code/work dir. "
                    "Inputs are paths: the data directory or a previous run's "
                    "output path from read_run."
                ),
                effect=ToolEffect.COMPUTE,
                args_model=RunPlanArgs,
                run=self.run_plan,
            )
        )
        registry.register(
            ToolSpec(
                name="read_run",
                description=(
                    "Read a run or a whole plan: status, per-step exit codes and "
                    "output paths, plus the log tail. Accepts a run id or the "
                    "plan id from run_plan. Use the output paths to chain the "
                    "next step."
                ),
                effect=ToolEffect.READ,
                args_model=ReadRunArgs,
                run=self.read_run,
            )
        )
