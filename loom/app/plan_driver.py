"""Deterministic session driver: explicit manifests and chains, no graph.

A session whose durable manifest names an explicit pipeline or a chain has
nothing to decide: the plan is a function of the manifest. This driver owns that
run end to end on the one executor —

    select -> plan -> params -> prepare -> execute -> interpret

— and turns the manifest's HITL gates (``hitl.approve_plan``,
``hitl.approve_params``, ``hitl.approve_conclusion``) into pauses of its own
durable state instead of LangGraph checkpoints. The state is one JSON-safe
mapping persisted as the ``planned_state`` fact, so a restart resumes the same
revision instead of recompiling it.

Interactive sessions never come here: they run the agent loop
([loom/agent/loop.py](loom/agent/loop.py)), which is the only other runtime.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loom.core.config import NextflowConfig
from loom.execution.executor import CancellationToken, StepExecution
from loom.execution.models import (
    ExecutionPlan,
    PlanRun,
    PlanStatus,
    PlanStep,
    RunState,
    StepStatus,
)
from loom.execution.service import PlanService
from loom.explore.models import ChainSpec
from loom.healing.strategies import build_failure_context, build_failure_payload
from loom.provenance.outputs import extract_metric_outputs
from loom.provenance.report import render_interpretation_report
from loom.provenance.verdict import Verdict, compute_qc_verdict
from loom.registry.enums import AnalysisType
from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec, PipelineSpec
from loom.registry.references import ReferenceEntry

logger = logging.getLogger(__name__)

__all__ = [
    "STATE_FACT",
    "DriverOutcome",
    "Gates",
    "PlanDriver",
    "progress_payload",
]

#: Session fact holding the driver's durable state (phase, plans, run result).
STATE_FACT = "planned_state"

#: Marker in the ``check_reference`` ValueError raised when a pipeline requires
#: a reference whose ``sha256`` is still ``PLACEHOLDER`` (see
#: [loom/runner/params.py](loom/runner/params.py) ``check_reference``). Only
#: this specific ValueError becomes a manual-review pause.
_UNPINNED_REFERENCE_MARKER = "reference hash not pinned"

#: Message surfaced to the API/UI when a run pauses for manual review because
#: the reference is unpinned (``sha256 == PLACEHOLDER``).
_UNPINNED_REFERENCE_MESSAGE = "reference unpinned — заполните sha256 или выберите agent-only путь"

#: PlanRun/StepStatus values mapped onto the legacy ``run_result`` step statuses
#: the UI and the provenance report already understand.
_LEGACY_STEP_STATUS: dict[StepStatus, str] = {
    StepStatus.SUCCEEDED: "ok",
    StepStatus.SUCCEEDED_WITH_WARNINGS: "ok",
    StepStatus.FAILED: "failed",
    StepStatus.FAILED_OPTIONAL: "failed",
    StepStatus.SKIPPED: "skipped",
    StepStatus.CANCELLED: "cancelled",
    StepStatus.INTERRUPTED: "interrupted",
    StepStatus.PLANNED: "planned",
    StepStatus.RUNNING: "running",
}


def _progress_status(execution: StepExecution) -> str:
    """Legacy progress status of one finished step attempt (UI contract).

    A step that never ran because a dependency failed has no execution state:
    it reports ``skipped`` and still counts as completed, so the progress bar
    reaches 100 even when the plan failed.
    """
    if execution.state is None:
        return "skipped"
    if execution.state is RunState.SUCCEEDED:
        return "ok"
    if execution.state is RunState.ACCEPTED_WITHOUT_EXIT_CODE:
        return "ok"
    if execution.state is RunState.CANCELLED:
        return "cancelled"
    if execution.state is RunState.INTERRUPTED:
        return "interrupted"
    return "failed"


def progress_payload(
    step: PlanStep, execution: StepExecution, completed: int, total: int
) -> dict[str, Any]:
    """One ``pipeline_progress`` payload — the existing UI field contract.

    Public because both runtimes project it: the deterministic driver and the
    agent's run_plan step callback publish the same fields (step, status,
    completed_steps, total_steps, percent).
    """
    return {
        "step": step.id,
        "status": _progress_status(execution),
        "completed_steps": completed,
        "total_steps": total,
        "percent": 100 if completed >= total else (completed * 100) // total,
    }


def _project_plan_steps(run: PlanRun) -> list[dict[str, Any]]:
    """Every root step of a plan lineage in the legacy ``run_result`` shape.

    The keys are the ones the UI, the report and the provenance finalizer
    already read (``id``, ``status``, ``run_id``, ``work_dir``,
    ``exit_code``); nothing is renamed.
    """
    return [
        {
            "id": step.step_id,
            "status": _LEGACY_STEP_STATUS[step.status],
            "run_id": step.run_id,
            "work_dir": step.work_dir,
            "exit_code": step.exit_code,
        }
        for step in run.steps
    ]


def _plan_exit_code(run: PlanRun) -> int:
    """The exit code a failing plan reports: the step's own code when known.

    A lost or missing code is never 0: a plan that did not succeed is a
    failure with an unknown code, reported as 1.
    """
    for step in run.steps:
        if step.exit_code:
            return int(step.exit_code)
    return 1


@dataclass(frozen=True)
class Gates:
    """Which HITL pauses the manifest asks for."""

    approve_plan: bool = False
    approve_params: bool = False
    approve_conclusion: bool = False


@dataclass
class DriverOutcome:
    """One drive's outcome: the projected state, a pause, or the terminal state."""

    values: dict[str, Any]
    pending: dict[str, Any] | None = None
    finished: bool = False
    stages: list[str] = field(default_factory=list)


class PlanDriver:
    """Run one explicit manifest (single pipeline or chain) deterministically.

    Args:
        session_id: Session the plan belongs to.
        analysis: Validated manifest (``pipeline`` or ``chain`` is set).
        pipeline: Resolved pipeline spec (the chain's first step for a chain).
        reference: Resolved reference entry, or ``None``.
        registry: The session's registry index.
        chain: The chain the manifest names, or ``None``.
        nextflow_config: Nextflow settings (the work dir root).
        plan_service: The session's compile -> save -> execute path.
        gates: The manifest's HITL pauses.
        preflight_qc: Run the qc-fastq gate before the main pipeline.
        data_dir: Session data directory the chain inputs resolve against.
        state: The durable state of a previous drive (resume), or ``None``.
        on_progress: One ``pipeline_progress`` payload per finished plan step.
        on_intervention: One self-healing record (SSE ``intervention``).
        on_plan_saved: One saved plan revision (SSE ``plan_compiled``): the
            inspector draws the macro plan from it, and the deterministic
            runtime must publish the same shape as the agent runtime.
        on_state: Persist the state mapping after every durable transition.
    """

    def __init__(
        self,
        *,
        session_id: str,
        analysis: AnalysisSpec,
        pipeline: PipelineSpec | None,
        reference: ReferenceEntry | None,
        registry: RegistryIndex,
        chain: ChainSpec | None,
        nextflow_config: NextflowConfig,
        plan_service: PlanService,
        gates: Gates | None = None,
        preflight_qc: bool = False,
        data_dir: str | None = None,
        state: Mapping[str, Any] | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        on_intervention: Callable[[dict], None] | None = None,
        on_plan_saved: Callable[[ExecutionPlan], None] | None = None,
        on_state: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._session_id = session_id
        self._analysis = analysis
        self._pipeline = pipeline
        self._reference = reference
        self._registry = registry
        self._chain = chain
        self._nextflow = nextflow_config
        self._service = plan_service
        self._gates = gates or Gates()
        self._preflight_qc = preflight_qc
        self._data_dir = data_dir or ""
        self._state: dict[str, Any] = dict(state or {})
        self._on_progress = on_progress
        self._on_intervention = on_intervention
        self._on_plan_saved = on_plan_saved
        self._on_state = on_state
        self._stages: list[str] = []

    # -- public -----------------------------------------------------------------

    def run(
        self,
        *,
        reject_comment: str | None = None,
        approved_type: str | None = None,
        qc_approved: bool = False,
    ) -> DriverOutcome:
        """Advance the run until it finishes or pauses at a gate."""
        self._stages = []
        if qc_approved:
            self._state["qc_approved"] = True
        if approved_type:
            self._approve(approved_type)
        if reject_comment is not None:
            self._reject(reject_comment)
        while True:
            phase = str(self._state.get("phase") or "start")
            if phase == "done":
                return DriverOutcome(values=self._state, finished=True, stages=self._stages)
            if phase == "start":
                self._select()
                self._plan()
                self._state["phase"] = "plan_ready"
                continue
            if phase == "plan_ready":
                if self._gates.approve_plan and not self._state.get("plan_approved"):
                    return self._pause("plan", {"plan": self._state.get("plan")})
                self._state["phase"] = "params_ready"
                continue
            if phase == "params_ready":
                self._prepare_params()
                self._state["phase"] = "params_validated"
                continue
            if phase == "params_validated":
                if self._gates.approve_params and not self._state.get("params_approved"):
                    return self._pause("params", {"params": self._state.get("params")})
                self._state["phase"] = "prepared"
                continue
            if phase == "prepared":
                self._prepare_run()
                self._state["phase"] = "qc"
                continue
            if phase == "qc":
                self._state["phase"] = self._qc_phase()
                continue
            if phase == "qc_gate":
                if self._state.get("qc_approved"):
                    self._state["phase"] = "run"
                    continue
                return self._pause("qc_gate", dict(self._state.get("qc_preflight") or {}))
            if phase == "run":
                self._run_phase()
                continue
            if phase == "review_gate":
                if self._state.get("review_approved"):
                    self._state["phase"] = "executed" if self._state.get("skip_run") else "run"
                    continue
                return self._pause("manual_review", dict(self._state.get("review") or {}))
            if phase == "executed":
                if self._needs_review() and not self._state.get("review_approved"):
                    if not isinstance(self._state.get("review"), Mapping):
                        self._state["review"] = self._review_content()
                    self._state["phase"] = "review_gate"
                    continue
                self._state["phase"] = "interpret"
                continue
            if phase == "interpret":
                self._interpret()
                self._state["phase"] = "interpreted"
                continue
            if phase == "interpreted":
                if self._gates.approve_conclusion and not self._state.get("conclusion_approved"):
                    return self._pause("conclusion", {"report": self._state.get("report")})
                self._state["phase"] = "done"
                self._persist()
                return DriverOutcome(values=self._state, finished=True, stages=self._stages)
            raise ValueError(f"planned session {self._session_id}: unknown phase {phase!r}")

    # -- stages -----------------------------------------------------------------

    def _pipeline_of(self) -> PipelineSpec:
        """The pipeline this stage runs: explicit, or the chain's first step."""
        if self._pipeline is not None:
            return self._pipeline
        name = self._state.get("pipeline")
        if not name:
            raise ValueError("no pipeline in state: the manifest must name one")
        return self._registry.get(str(name))

    def _select(self) -> None:
        """Fix the pipeline name: the chain id, or the manifest's pipeline."""
        if self._chain is not None:
            self._state["pipeline"] = self._chain.id
        elif self._analysis.pipeline is not None:
            self._state["pipeline"] = self._analysis.pipeline
        else:
            raise ValueError(
                "a planned session needs an explicit pipeline or chain in analysis.yaml"
            )
        self._stage("select_pipeline")

    def _plan(self) -> None:
        """Render the plan: a chain's steps, or the pipeline's fixed 3 steps."""
        if self._chain is not None:
            plan_text = f"Plan for chain '{self._chain.id}':\n" + "\n".join(
                f"{index}. {step.id}: {step.pipeline}"
                for index, step in enumerate(self._chain.steps, start=1)
            )
        else:
            spec = self._pipeline_of()
            plan_text = (
                f"Plan for pipeline '{spec.name}' {spec.version}:\n"
                f"1. Validate inputs and parameters against the pipeline schema.\n"
                f"2. Launch {spec.nextflow.pipeline}@{spec.nextflow.revision} "
                f"via the runner (profile: {self._nextflow.profile}).\n"
                f"3. Interpret the outputs against the expected outputs."
            )
        feedback = self._state.get("plan_feedback")
        if feedback:
            # A rejected plan is re-rendered with the operator's feedback, so
            # the human approves exactly what they asked for.
            plan_text = f"{plan_text}\n\nUser feedback: {feedback}"
        self._state["plan"] = plan_text
        self._stage("plan")

    def _prepare_params(self) -> None:
        """Validate the manifest parameters (each chain step validates its own)."""
        if self._chain is not None:
            self._state["params"] = dict(self._analysis.parameters)
        else:
            from loom.runner.params import validate_params

            self._state["params"] = validate_params(
                self._pipeline_of(), dict(self._analysis.parameters)
            )
        self._stage("prepare_params")

    def _prepare_run(self) -> None:
        """Fix run_id/work_dir and the plan revisions BEFORE the run blocks.

        The state is persisted here: a restart resumes this revision instead of
        compiling a second one, and the write-ahead RunRecords of the plan are
        what a resumed attempt is reconciled against.
        """
        if self._state.get("active_plan"):
            return
        timestamp = time.strftime("%Y%m%dT%H%M%S")
        run_id = f"{self._session_id}-{timestamp}-{uuid.uuid4().hex[:8]}"
        self._state["run_id"] = run_id
        self._state["work_dir"] = str(Path(self._nextflow.work_dir) / run_id)
        qc_plan = self._compile_qc_plan()
        if qc_plan is not None:
            self._service.save(qc_plan)
            # Deliberately not announced: the QC plan is superseded by the main
            # one before it reports progress, and the client REPLACES its macro
            # plan on every plan_compiled — announcing both would leave a plan
            # whose steps never move.
            self._state["qc_plan"] = {"plan_id": qc_plan.plan_id, "revision": qc_plan.revision}
        if self._chain is not None:
            plan = self._service.compile_chain(self._chain, inputs=self._chain_base_inputs())
        else:
            name = (
                self._pipeline.name if self._pipeline is not None else self._state.get("pipeline")
            )
            if not name:
                raise ValueError("no pipeline to compile for this planned session")
            plan = self._service.compile_single(
                str(name),
                inputs=dict(self._analysis.inputs),
                params=dict(self._state.get("params") or self._analysis.parameters),
            )
        self._service.save(plan)
        self._announce_plan(plan)
        self._state["active_plan"] = {"plan_id": plan.plan_id, "revision": plan.revision}
        self._stage("prepare_run")
        self._persist()

    def _announce_plan(self, plan: ExecutionPlan) -> None:
        """Report one saved revision; a broken sink never fails the drive."""
        if self._on_plan_saved is None:
            return
        try:
            self._on_plan_saved(plan)
        except Exception:  # an observer must not stop the run it observes
            logger.exception("session %s: plan_compiled sink failed", self._session_id)

    def _chain_base_inputs(self) -> dict[str, str]:
        """The manifest inputs as the chain compiler resolves them."""
        return {
            key: value.replace("{data_dir}", self._data_dir)
            for key, value in self._analysis.inputs.items()
        }

    def _compile_qc_plan(self) -> ExecutionPlan | None:
        """The QC preflight as its own one-step plan, or None when not gated."""
        if not self._preflight_qc or self._registry is None:
            return None
        if self._pipeline_of().analysis_type == AnalysisType.QC_ASSESSMENT:
            return None
        try:
            qc_spec = self._registry.get("qc-fastq")
        except KeyError:
            # The preflight reports qc_unverifiable with the actionable reason;
            # prepare_run must not fail the session over it.
            return None
        params = {
            parameter.name: parameter.default
            for parameter in qc_spec.parameters
            if parameter.default is not None
        }
        return self._service.compile_preflight(
            "qc-fastq", inputs=dict(self._analysis.inputs), params=params
        )

    # -- QC preflight -----------------------------------------------------------

    def _qc_phase(self) -> str:
        """Run the QC gate once; return the phase that follows it."""
        if not self._preflight_qc:
            return "run"
        if self._pipeline_of().analysis_type == AnalysisType.QC_ASSESSMENT:
            return "run"
        if self._state.get("qc_approved"):
            return "run"
        content = self._state.get("qc_preflight")
        if not isinstance(content, Mapping):
            content = self._run_qc()
            if content is None:
                return "run"
            self._state["qc_preflight"] = content
        if content.get("verdict") == Verdict.QC_PASS.value:
            return "run"
        return "qc_gate"

    def _run_qc(self) -> dict[str, Any] | None:
        """Execute the preflight plan and turn its metrics into the gate content."""
        if self._registry is None:
            raise ValueError("QC preflight requires a pipeline registry")
        try:
            qc_spec = self._registry.get("qc-fastq")
        except KeyError:
            return {
                "verdict": "qc_unverifiable",
                "reason": "qc-fastq pipeline is not in the registry",
            }
        work_dir_raw = self._state.get("work_dir")
        if work_dir_raw is None:
            raise ValueError("work_dir missing from state: prepare_run must run first")
        plan_ref = self._state.get("qc_plan")
        if not isinstance(plan_ref, Mapping):
            raise ValueError(
                "QC preflight requires a compiled plan: prepare_run must compile it first"
            )
        qc_plan = self._service.load(str(plan_ref["plan_id"]), int(plan_ref["revision"]))
        # The preflight revision is activated before the main plan, so it is
        # superseded by design: replay it explicitly instead of bypassing the
        # ledger. The main lineage keeps the active-pointer guard.
        plan_run = self._service.execute(qc_plan, allow_superseded=True)
        step_run = plan_run.steps[0] if plan_run.steps else None
        qc_work_dir = (
            Path(step_run.work_dir)
            if step_run is not None and step_run.work_dir
            else Path(str(work_dir_raw)) / "qc_preflight"
        )
        outputs: dict[str, Any] = {}
        qc_error: str | None = None
        if plan_run.status in (PlanStatus.SUCCEEDED, PlanStatus.SUCCEEDED_WITH_WARNINGS):
            outputs = extract_metric_outputs(qc_spec, qc_work_dir)
        elif step_run is not None:
            # A zero-byte summary is an empty_output failure: the step never
            # counts as a passing preflight, whatever exit code it reported.
            qc_error = step_run.error or f"QC step {step_run.status.value}"
        else:
            qc_error = "QC plan produced no step result"
        verdict = compute_qc_verdict(outputs, qc_spec.thresholds)
        content: dict[str, Any] = {
            "verdict": verdict.verdict.value,
            "category": verdict.category.value,
            "metrics": [
                {
                    "name": item.name,
                    "value": item.value,
                    "threshold": item.threshold,
                    "passed": item.passed,
                    "direction": item.direction,
                }
                for item in verdict.metrics
            ],
            "outputs": {
                key: value
                for key, value in outputs.items()
                if isinstance(value, (bool, int, float, str))
            },
            "work_dir": str(qc_work_dir),
        }
        if qc_error:
            content["error"] = qc_error
        self._stage("qc_preflight")
        return content

    # -- run --------------------------------------------------------------------

    def _run_phase(self) -> None:
        """Check the reference policy, then execute the stored plan."""
        pause = self._reference_pause()
        if pause is not None:
            self._state["review"] = pause
            self._state["skip_run"] = True
            self._state["phase"] = "review_gate"
            return
        self._execute()
        self._state["phase"] = "executed"

    def _reference_pause(self) -> dict[str, Any] | None:
        """The manual-review content for an unpinned reference, or None.

        An unpinned reference is a policy pause, not a launch: the runner would
        refuse it (check_reference) and the plan would fail, so the driver
        pauses before the first side effect (unchanged legacy contract).
        """
        if self._chain is not None:
            return None
        from loom.runner.params import check_reference

        try:
            check_reference(self._pipeline_of(), self._reference)
        except ValueError as exc:
            if _UNPINNED_REFERENCE_MARKER not in str(exc):
                raise
            return {
                "reason": "reference_unpinned",
                "message": _UNPINNED_REFERENCE_MESSAGE,
                "run_id": self._state.get("run_id"),
            }
        return None

    def _execute(self) -> None:
        """Execute the stored plan and project its PlanRun into the state."""
        plan_ref = self._state.get("active_plan")
        if not isinstance(plan_ref, Mapping):
            raise ValueError("no active plan in state: prepare_run must compile it first")
        plan = self._service.load(str(plan_ref["plan_id"]), int(plan_ref["revision"]))
        run, interventions = self._service.execute_with_repairs(
            plan,
            token=CancellationToken(),
            on_step_done=self._report_step,
            interventions=self._state.get("interventions") or [],
            on_intervention=self._on_intervention,
        )
        self._state["interventions"] = interventions
        steps = _project_plan_steps(run)
        succeeded = run.status in (PlanStatus.SUCCEEDED, PlanStatus.SUCCEEDED_WITH_WARNINGS)
        if self._chain is not None:
            exit_code = 0 if succeeded else 1
            chain_root = Path(str(self._state.get("work_dir")))
            steps = [
                {
                    **step,
                    "work_dir": step["work_dir"] or str(chain_root / str(step["id"])),
                }
                for step in steps
            ]
            self._state["run_result"] = {
                "run_id": self._state.get("run_id"),
                "work_dir": str(chain_root),
                "exit_code": exit_code,
                "chain": self._chain.id,
                "steps": steps,
                "plan_id": run.plan_id,
                "plan_revision": run.revision,
                "plan_status": run.status.value,
            }
        else:
            exit_code = 0 if succeeded else _plan_exit_code(run)
            # The attempt work dir holds params.yaml, runner.log, the trace and
            # the declared outputs: the run result points at the real run.
            root_work_dir = (
                steps[0]["work_dir"]
                if steps and steps[0]["work_dir"]
                else self._state.get("work_dir")
            )
            self._state["run_result"] = {
                "run_id": self._state.get("run_id"),
                "work_dir": root_work_dir,
                "exit_code": exit_code,
                "resumed": False,
                "steps": steps,
                "plan_id": run.plan_id,
                "plan_revision": run.revision,
                "plan_status": run.status.value,
            }
        if succeeded:
            # Audit №5: a successful run resolves the previous failures.
            self._state["error_count"] = 0
        if run.status is PlanStatus.INTERRUPTED:
            # A restart left an open RunRecord owned by a dead boot: recovery
            # owns adoption, so the session pauses instead of relaunching.
            self._state["review"] = {
                "reason": "run_interrupted",
                "run_id": self._state.get("run_id"),
                "plan_id": run.plan_id,
                "revision": run.revision,
                "steps": [{"id": step.step_id, "status": step.status.value} for step in run.steps],
            }
            self._state["skip_run"] = True
        self._stage("run_pipeline")
        self._persist()

    def _report_step(
        self, completed: int, total: int, step: PlanStep, execution: StepExecution
    ) -> None:
        """Publish the finished-step percent (the progress contract)."""
        if self._on_progress is None:
            return
        self._on_progress(progress_payload(step, execution, completed, total))

    def _needs_review(self) -> bool:
        """Whether a failed run exhausted its repairs and needs a human."""
        run_result = self._state.get("run_result") or {}
        if run_result.get("exit_code") in (None, 0):
            return False
        if self._state.get("skip_run"):
            return True
        return bool(self._state.get("interventions"))

    def _review_content(self) -> dict[str, Any]:
        """The manual-review payload of a failed run (log tail + interventions)."""
        stored = self._state.get("review")
        if isinstance(stored, Mapping):
            return dict(stored)
        run_result = self._state.get("run_result") or {}
        steps = run_result.get("steps") or []
        failed = next(
            (
                step
                for step in steps
                if isinstance(step, Mapping) and step.get("status") == "failed"
            ),
            None,
        )
        content: dict[str, Any] = {
            "run_id": run_result.get("run_id"),
            "exit_code": run_result.get("exit_code"),
            "interventions": list(self._state.get("interventions") or []),
        }
        work_dir = (failed or {}).get("work_dir")
        if work_dir:
            failure = build_failure_context(Path(str(work_dir)), (failed or {}).get("exit_code"))
            content["log_tail"] = failure.stderr_tail
            content["failure"] = build_failure_payload(
                failure, str(work_dir), list(self._state.get("interventions") or [])
            )
        return content

    # -- interpret --------------------------------------------------------------

    def _interpret(self) -> None:
        """Extract the metric outputs and render the deterministic report."""
        run_result = self._state.get("run_result") or {}
        has_pipeline = self._pipeline is not None or self._state.get("pipeline") is not None
        outputs: dict[str, Any] = {}
        # A chain keeps its outputs under each step's work dir: there is no
        # single output set to compare against one pipeline's globs. A
        # single-pipeline plan records its step too, but its run_result work_dir
        # is that step's attempt dir, so its declared outputs are there.
        if (
            has_pipeline
            # No default: a missing exit code is unknown, not a success.
            and run_result.get("exit_code") == 0
            and run_result.get("work_dir")
            and not run_result.get("chain")
        ):
            try:
                outputs = extract_metric_outputs(
                    self._pipeline_of(), Path(str(run_result["work_dir"]))
                )
            except Exception:
                # Best-effort extraction: a malformed produced file must not
                # fail the session — the verdict then honestly reports the
                # missing metrics.
                logger.exception("session %s: metric output extraction failed", self._session_id)
        self._state["outputs"] = outputs
        interpretation = self._interpretation(run_result, outputs)
        self._state["verdict_hint"] = interpretation["verdict_hint"]
        self._state["key_findings"] = list(interpretation["key_findings"])
        # The Markdown report is rendered OUTSIDE any model: a pure
        # deterministic renderer turns the facts into the report.
        self._state["report"] = render_interpretation_report(
            interpretation,
            pipeline=self._state.get("pipeline"),
            run_id=run_result.get("run_id"),
            exit_code=run_result.get("exit_code"),
            resumed=run_result.get("resumed"),
            # Only a planned chain has steps to report; a single-pipeline plan
            # records its one step in run_result for the UI, but its report
            # keeps the single-run shape (no "Chain steps" section).
            steps=run_result.get("steps") if run_result.get("chain") else None,
        )
        self._stage("interpret")

    def _interpretation(
        self, run_result: Mapping[str, Any], outputs: Mapping[str, Any]
    ) -> dict[str, Any]:
        """The deterministic interpretation payload of this run."""
        exit_code = run_result.get("exit_code")
        if run_result.get("chain"):
            steps = run_result.get("steps") or []
            findings = [
                f"step {step.get('id')}: {step.get('status')} (exit {step.get('exit_code')})"
                for step in steps
                if isinstance(step, Mapping)
            ]
            hint = "chain completed" if exit_code == 0 else f"chain failed (exit {exit_code})"
            return {
                "verdict_hint": hint,
                "key_findings": findings,
                "caveats": ["Deterministic chain run: no model interpretation was requested."],
            }
        if exit_code is None:
            return {
                "verdict_hint": "no pipeline run",
                "key_findings": [],
                "caveats": ["The session paused before a pipeline could run."],
            }
        if exit_code != 0:
            return {
                "verdict_hint": f"pipeline failed (exit {exit_code})",
                "key_findings": [],
                "caveats": ["The pipeline did not complete; no metric was evaluated."],
            }
        findings = [
            f"{name} = {value}"
            if isinstance(value, (bool, int, float, str))
            else f"{name}: {len(value)} entries"
            for name, value in sorted(outputs.items())
        ]
        return {
            "verdict_hint": "run completed (exit 0)",
            "key_findings": findings,
            "caveats": ["Deterministic run: no model interpretation was requested."],
        }

    # -- gates ------------------------------------------------------------------

    def _approve(self, hitl_type: str) -> None:
        """Mark the gate the operator approved (the service passes its type)."""
        flag = {
            "plan": "plan_approved",
            "params": "params_approved",
            "conclusion": "conclusion_approved",
            "manual_review": "review_approved",
            "qc_gate": "qc_approved",
        }.get(hitl_type)
        if flag is not None:
            self._state[flag] = True
        self._state.pop("pending_gate", None)

    def _reject(self, comment: str) -> None:
        """Re-run the rejected stage with the operator's feedback."""
        hitl_type = str(self._state.pop("pending_gate", "") or "")
        if hitl_type == "plan":
            self._state["plan_feedback"] = comment
            self._state["phase"] = "start"
        elif hitl_type == "params":
            self._state["phase"] = "params_ready"
        elif hitl_type == "conclusion":
            self._state["phase"] = "interpret"
        elif hitl_type == "qc_gate":
            # Declining the gate is not a refusal of the session: the operator
            # acknowledged the QC result and the run proceeds.
            self._state["qc_approved"] = True
        elif hitl_type == "manual_review":
            self._state["review_approved"] = True

    def _pause(self, hitl_type: str, content: Mapping[str, Any]) -> DriverOutcome:
        """Persist the pending gate and return the pause to the service."""
        self._state["pending_gate"] = hitl_type
        self._persist()
        return DriverOutcome(
            values=self._state,
            pending={"type": hitl_type, "content": dict(content)},
            stages=self._stages,
        )

    # -- plumbing ---------------------------------------------------------------

    def _stage(self, node: str) -> None:
        self._stages.append(node)

    def _persist(self) -> None:
        if self._on_state is not None:
            self._on_state(self._state)
