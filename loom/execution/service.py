"""PlanService: compile -> save -> execute for one session (spec section 4).

The service is the only place a session graph turns an analysis into side
effects. It owns the three steps that must never be split:

* compile an immutable ExecutionPlan (the compilers do the policy work);
* save it through PlanStore, which switches the session active pointer and
  refuses a new revision while any RunRecord of the session is still open;
* execute it through the one PlanExecutor, which writes the write-ahead
  RunRecords, verifies the declared outputs and returns a PlanRun.

Healing is a new immutable revision, never a mutation: after a PlanRun
returns with every RunRecord terminal, :meth:`PlanService.compose_repair`
derives a revision that contains only the failed steps as kind="repair"
steps with parent_run_id. Succeeded steps are never re-executed and their
artifacts are resolved to concrete paths, so the repair plan has no
dependency outside itself.

The graph receives a configured service (the server builds it from the
session store, registry, limits and step runner); the graph never constructs
a plan, a RunRecord or a process by itself.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from loom.execution.compiler import (
    compile_chain,
    compile_single_pipeline,
    validate_plan,
)
from loom.execution.executor import CancellationToken, PlanExecutor, StepRunner
from loom.execution.ledger import RunLedger, RunRecord
from loom.execution.models import (
    ExecutionPlan,
    PlanLimits,
    PlanRun,
    PlanStatus,
    PlanStep,
    StepRun,
    StepStatus,
    seal_plan,
    step_reference,
)
from loom.execution.plan_store import PlanConflict, PlanStore
from loom.healing.interventions import Intervention
from loom.healing.strategies import build_failure_context, match_strategy
from loom.registry.index import RegistryIndex
from loom.server.store import SessionStore

logger = logging.getLogger(__name__)

__all__ = ["MAX_REPAIRS_PER_RUN", "PlanService"]

#: Repairs attempted after one failed plan run (the WP4 intervention budget).
MAX_REPAIRS_PER_RUN = 2


class PlanService:
    """Compile, save and execute the plans of one session.

    Args:
        store: The durable SessionStore owning plans and RunRecords.
        registry: Registry used to compile and to re-validate a stored plan.
        session_id: The session whose plans this service owns.
        workspace: Directory relative plan inputs resolve against.
        read_roots: Additional roots a plan may read (data, registry, ...).
        limits: PlanLimits every compiled plan is sealed with.
        step_runner: The StepRunner the executor launches steps through.
        base_work_dir: Root of the executor attempt layout
            (base/agent/session/plan/step/attempt-N).
        owner_instance_id: Audit actor of the RunRecords this service writes.
        boot_id: Boot identity of this process (ownership attribution).
        input_roots: Roots literal step inputs may come from; defaults to the
            workspace, the read roots and the executor attempt space (a repair
            consumes the artifacts of a succeeded step).

    """

    def __init__(
        self,
        store: SessionStore,
        registry: RegistryIndex,
        *,
        session_id: str,
        workspace: str | Path,
        read_roots: Sequence[str | Path],
        limits: PlanLimits,
        step_runner: StepRunner,
        base_work_dir: str | Path,
        owner_instance_id: str,
        boot_id: str,
        input_roots: Sequence[str | Path] | None = None,
    ) -> None:
        self.store = store
        self._registry = registry
        self._session_id = session_id
        self._workspace = Path(workspace)
        self._read_roots = tuple(Path(root) for root in read_roots)
        self._base = Path(base_work_dir)
        # The attempt space is created once here: it is the executor's work-dir
        # root and a read root for repair inputs, so an input manifest must be
        # able to resolve it before the first step exists.
        self._base.mkdir(parents=True, exist_ok=True)
        self._limits = limits
        self._runner = step_runner
        self._owner = owner_instance_id
        self._boot = boot_id
        self._plans = PlanStore(store)
        self._ledger = RunLedger(store, owner_instance_id=owner_instance_id, boot_id=boot_id)
        # The attempt space is a root for literal inputs so a repair revision
        # can consume a succeeded step artifact without re-running that step.
        self._input_roots = tuple(
            input_roots
            if input_roots is not None
            else (*self._read_roots, self._workspace, self._base)
        )

    # -- reads ---------------------------------------------------------------

    @property
    def session_id(self) -> str:
        """The session whose plans and runs this service owns."""
        return self._session_id

    def active(self) -> ExecutionPlan | None:
        """The activated plan revision of the session, or None."""
        return self._plans.active_for_session(self._session_id)

    def load(self, plan_id: str, revision: int) -> ExecutionPlan:
        """Load one stored revision; resume never recompiles."""
        return self._plans.load(plan_id, revision)

    def open_runs(self) -> list[RunRecord]:
        """RunRecords of this session that still need reconciliation."""
        return self._ledger.open_runs(self._session_id)

    def next_revision(self) -> int:
        """The revision a new plan activation must carry."""
        active = self.active()
        return 1 if active is None else active.revision + 1

    # -- compile -------------------------------------------------------------

    def compile_chain(
        self, chain: Any, *, inputs: Mapping[str, str] | None = None
    ) -> ExecutionPlan:
        """Compile an explicit chain into this session next revision."""
        plan = compile_chain(
            chain,
            self._registry,
            self._session_id,
            self._workspace,
            self._read_roots,
            self._limits,
            inputs=inputs,
        )
        return self._at_revision(plan, self.next_revision())

    def compile_single(
        self,
        pipeline: str,
        *,
        inputs: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> ExecutionPlan:
        """Compile one registry pipeline as a one-step plan."""
        plan = compile_single_pipeline(
            pipeline,
            self._registry,
            self._session_id,
            self._workspace,
            self._read_roots,
            self._limits,
            inputs=inputs,
            params=params,
        )
        return self._at_revision(plan, self.next_revision())

    def compile_preflight(
        self,
        pipeline: str,
        *,
        inputs: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> ExecutionPlan:
        """Compile the QC preflight as a one-step plan of its own revision."""
        plan = self.compile_single(pipeline, inputs=inputs, params=params)
        return self._at_revision(
            plan,
            plan.revision,
            goal=f"QC preflight: run pipeline {pipeline!r}",
            created_by="preflight",
        )

    def _at_revision(
        self,
        plan: ExecutionPlan,
        revision: int,
        *,
        goal: str | None = None,
        created_by: str | None = None,
    ) -> ExecutionPlan:
        """Re-mint a compiled plan with the session next revision.

        The compilers mint revision 1; the service assigns the session
        revision. plan_id excludes the revision, so the identity of the
        logic is unchanged and only the activation slot moves.
        """
        return seal_plan(
            session_id=plan.session_id,
            goal=goal or plan.goal,
            steps=plan.steps,
            limits=plan.limits,
            created_by=created_by or plan.created_by,
            revision=revision,
        )

    def save(self, plan: ExecutionPlan) -> str:
        """Activate a compiled revision (refused while a RunRecord is open)."""
        return self._plans.save(plan)

    # -- execute -------------------------------------------------------------

    def execute(
        self,
        plan: ExecutionPlan,
        *,
        token: CancellationToken | None = None,
        on_step_done: Callable[[int, int, PlanStep, Any], None] | None = None,
    ) -> PlanRun:
        """Re-validate and execute one stored plan revision."""
        validate_plan(plan, self._registry, self._workspace, self._input_roots)
        executor = PlanExecutor(
            self._ledger,
            self._runner,
            self._base,
            self._owner,
            self._boot,
            input_roots=self._input_roots,
        )
        return executor.execute(plan, token or CancellationToken(), on_step_done)

    def execute_with_repairs(
        self,
        plan: ExecutionPlan,
        *,
        token: CancellationToken | None = None,
        on_step_done: Callable[[int, int, PlanStep, Any], None] | None = None,
        interventions: Sequence[dict] | None = None,
        on_intervention: Callable[[dict], None] | None = None,
        max_repairs: int = MAX_REPAIRS_PER_RUN,
    ) -> tuple[PlanRun, list[dict]]:
        """Execute a plan, repairing matched failures in new revisions.

        A repair revision is activated only after the previous PlanRun returned
        (every step terminal). PlanStore refuses the activation while any
        RunRecord of the session is still open; the refusal stops healing with
        no new revision and no published intervention.
        """
        log = list(interventions or [])
        original = plan
        latest: dict[str, StepRun] = {}
        run = self.execute(plan, token=token, on_step_done=on_step_done)
        latest.update({step.step_id: step for step in run.steps})
        repairs = 0
        while run.status is PlanStatus.FAILED and repairs < max_repairs:
            repair = self.compose_repair(plan, run)
            if repair is None:
                break
            records = self._intervention_records(plan, run, repair)
            try:
                self.save(repair)
            except PlanConflict as exc:
                logger.warning("session %s: repair not activated: %s", self._session_id, exc)
                break
            log.extend(records)
            if on_intervention is not None:
                for record in records:
                    on_intervention(record)
            plan = repair
            run = self.execute(repair, token=token, on_step_done=on_step_done)
            latest.update({step.step_id: step for step in run.steps})
            repairs += 1
        if repairs:
            # A repair revision contains only the failed steps; the session
            # projection keeps every original step with its latest outcome and
            # reports the identity of the revision that finished the lineage.
            run = PlanRun(
                run_id=run.run_id,
                plan_id=run.plan_id,
                revision=run.revision,
                session_id=run.session_id,
                status=run.status,
                steps=tuple(latest[step.id] for step in original.steps if step.id in latest),
            )
        return run, log

    # -- repair composition --------------------------------------------------

    def compose_repair(self, plan: ExecutionPlan, run: PlanRun) -> ExecutionPlan | None:
        """Derive the repair revision of a failed plan run, or None.

        Pure: no plan is stored and no intervention is published here. Only
        failed steps whose failure a healing strategy recognises become repair
        steps; a step whose inputs cannot be resolved from the succeeded runs
        (a missing producer artifact) is left out rather than re-run against a
        stale path.
        """
        if run.plan_id != plan.plan_id:
            raise ValueError(f"run {run.run_id} belongs to plan {run.plan_id}, not {plan.plan_id}")
        by_id = {step.id: step for step in plan.steps}
        runs = {step.step_id: step for step in run.steps}
        failed = [
            step
            for step in plan.steps
            if runs.get(step.id) is not None
            and runs[step.id].status in (StepStatus.FAILED, StepStatus.FAILED_OPTIONAL)
            and runs[step.id].run_id is not None
            and self._matched_strategy(runs[step.id]) is not None
        ]
        if not failed:
            return None
        # Repair steps are built in plan order: a dependent step may only keep a
        # $steps reference to a producer that is itself in the repair revision.
        repair_ids: set[str] = set()
        steps: list[PlanStep] = []
        for step in failed:
            repaired = self._repair_step(step, by_id, runs, repair_ids)
            if repaired is not None:
                steps.append(repaired)
                repair_ids.add(step.id)
        if not steps:
            return None
        return seal_plan(
            session_id=plan.session_id,
            goal=f"Repair {len(steps)} failed step(s) of {plan.goal}",
            steps=tuple(steps),
            limits=plan.limits,
            created_by="repair",
            revision=self.next_revision(),
        )

    def _repair_step(
        self,
        step: PlanStep,
        by_id: Mapping[str, PlanStep],
        runs: Mapping[str, StepRun],
        repair_ids: set[str],
    ) -> PlanStep | None:
        """One failed step as a repair step with resolved cross-revision inputs."""
        inputs: dict[str, str] = {}
        for name, raw in step.inputs.items():
            reference = step_reference(raw)
            if reference is None:
                inputs[name] = raw
                continue
            producer_id, output_name = reference
            if producer_id in repair_ids:
                inputs[name] = raw
                continue
            producer = by_id.get(producer_id)
            producer_run = runs.get(producer_id)
            contract = (
                next((item for item in producer.outputs if item.name == output_name), None)
                if producer is not None
                else None
            )
            if contract is None or producer_run is None or not producer_run.work_dir:
                return None
            try:
                matches = contract.resolve_matches(producer_run.work_dir)
            except (OSError, RuntimeError, ValueError):
                return None
            if not matches:
                return None
            inputs[name] = str(matches[0])
        failed = runs[step.id]
        return step.model_copy(
            update={
                "kind": "repair",
                "parent_run_id": failed.run_id,
                "needs": tuple(dep for dep in step.needs if dep in repair_ids),
                "inputs": inputs,
            }
        )

    def _matched_strategy(self, step_run: StepRun) -> Any:
        """The healing strategy recognising this failed run, if any."""
        if not step_run.work_dir:
            return None
        failure = build_failure_context(Path(step_run.work_dir), step_run.exit_code)
        return match_strategy(failure)

    def _intervention_records(
        self, plan: ExecutionPlan, run: PlanRun, repair: ExecutionPlan
    ) -> list[dict]:
        """One intervention record per repair step, describing the new revision."""
        runs = {step.step_id: step for step in run.steps}
        records: list[dict] = []
        for step in repair.steps:
            failed = runs[step.id]
            strategy = self._matched_strategy(failed)
            if strategy is None:
                continue
            records.append(
                Intervention(
                    type=strategy.intervention_type,
                    strategy=strategy.name,
                    before={
                        "pipeline": step.pipeline,
                        "params": dict(step.params),
                        "resources": {"memory_gb": step.resources.memory_gb},
                        "run_id": failed.run_id,
                        "work_dir": failed.work_dir,
                        "exit_code": failed.exit_code,
                        "error": failed.error,
                    },
                    after={
                        "plan_id": repair.plan_id,
                        "revision": repair.revision,
                        "step": step.id,
                        "kind": step.kind,
                        "parent_run_id": step.parent_run_id,
                        "params": dict(step.params),
                        "resources": {"memory_gb": step.resources.memory_gb},
                    },
                ).as_dict()
            )
        return records
