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
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from loom.execution.compiler import (
    _validated_params,
    compile_agent_proposal,
    compile_chain,
    compile_single_pipeline,
    validate_plan,
)
from loom.execution.executor import CancellationToken, PlanExecutor, StepExecution, StepRunner
from loom.execution.ledger import RunLedger, RunNotFound, RunRecord
from loom.execution.models import (
    ExecutionPlan,
    PlanLimits,
    PlanProposal,
    PlanRun,
    PlanStatus,
    PlanStep,
    ResourceRequest,
    RunState,
    ScalarParam,
    StepRun,
    StepStatus,
    VerificationState,
    seal_plan,
    step_reference,
)
from loom.execution.outputs import verify_frozen
from loom.execution.plan_store import PlanConflict, PlanNotFound, PlanStore
from loom.healing.interventions import Intervention
from loom.healing.strategies import (
    build_failure_context,
    intended_request_change,
    match_strategy,
)
from loom.registry.index import RegistryIndex
from loom.registry.loader import PipelineSpec, load_pipeline
from loom.registry.references import (
    ReferenceEntry,
    load_reference_entries,
    reference_registry_file,
    same_reference_identity,
)
from loom.server.store import SessionStore

logger = logging.getLogger(__name__)

__all__ = ["MAX_REPAIRS_PER_RUN", "PlanService", "load_reference_entries"]

#: Repairs attempted after one failed plan run (the WP4 intervention budget).
MAX_REPAIRS_PER_RUN = 2


#: Session fact recording the runs whose intermediate work dirs were archived
#: by `loom gc`. The frozen output hashes stay the evidence: a later projection
#: reports the recorded outcome instead of invalidating a success whose bytes
#: were deleted on purpose.
WORKDIR_PRUNED_FACT = "workdir_pruned"


def pruned_run_ids(store: Any, session_id: str) -> frozenset[str]:
    """Runs of one session whose work dirs were archived by the disk sweep."""
    stored = store.get_fact(session_id, WORKDIR_PRUNED_FACT) or {}
    run_ids = stored.get("run_ids") if isinstance(stored, Mapping) else None
    if not isinstance(run_ids, list):
        return frozenset()
    return frozenset(str(item) for item in run_ids if item)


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
        reference: ReferenceEntry | None = None,
        references_path: str | Path | None = None,
    ) -> None:
        self.store = store
        self._registry = registry
        self._session_id = session_id
        self._workspace = Path(workspace)
        self._read_roots = tuple(Path(root) for root in read_roots)
        self._base = Path(base_work_dir)
        # The session's resolved reference: a step whose pipeline requires one
        # pins its digest in the plan (spec 4.1), and execution re-checks it so a
        # changed reference can never reuse an old verified RunRecord.
        self._reference = reference
        # Where a proposal selector resolves its identity. Re-read on every
        # compile, so a reference pinned earlier in the same session (via
        # pin_reference) is visible to the next run_plan without a restart.
        self._references_path = Path(references_path) if references_path is not None else None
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
        # A root that does not exist cannot contain a real input, and the
        # ledger's input manifest refuses a non-directory root, so only the
        # roots that exist are kept.
        roots = (
            input_roots
            if input_roots is not None
            else (*self._read_roots, self._workspace, self._base)
        )
        self._input_roots = tuple(Path(root) for root in roots if Path(root).is_dir())
        # The last lineage projection execute_with_repairs returned (the merged
        # ROOT view). The agent path reads it to decide the session outcome: the
        # ACTIVE plan may be a repair revision that contains only the repaired
        # steps, so it cannot answer whether the analysis succeeded.
        self._last_run: PlanRun | None = None
        # The ROOT revision of that lineage. A resumed drive builds a new
        # service, so the reference is persisted in the agent state and handed
        # back through session_outcome(root=...).
        self._root: tuple[str, int] | None = None

    # -- reads ---------------------------------------------------------------

    @property
    def session_id(self) -> str:
        """The session whose plans and runs this service owns."""
        return self._session_id

    @property
    def last_run(self) -> PlanRun | None:
        """The last projected plan lineage, or None when no plan executed.

        Only a returned execution updates it: a later attempt that raises
        before it reaches a write-ahead record leaves the earlier evidence in
        place, so a failure is never erased by a refusal.
        """
        return self._last_run

    @property
    def root_reference(self) -> tuple[str, int] | None:
        """(plan_id, revision) of the last lineage root this process executed.

        Only a returned execution sets it, exactly like last_run: an attempt
        that raises before it reaches a write-ahead record keeps the earlier
        evidence. The drive persists it, so a resumed drive projects the same
        lineage instead of guessing it from the active plan.
        """
        return self._root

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

    def record(self, run_id: str) -> RunRecord:
        """One RunRecord of this session.

        Raises:
            RunNotFound: No such run, or the run belongs to another session
                (a tool must never read across sessions).

        """
        record = self._ledger.get(run_id)
        if record.session_id != self._session_id:
            raise RunNotFound(f"run {run_id!r} does not belong to session {self._session_id!r}")
        return record

    def records(self) -> list[RunRecord]:
        """Every RunRecord of this session, oldest first."""
        return self._ledger.runs_for_session(self._session_id)

    def plan_revisions(self, plan_id: str) -> list[ExecutionPlan]:
        """Every stored revision of one plan id, oldest revision first.

        A read-only lookup: the plan body is re-verified against its stored
        hash, so a caller can tell "this plan exists but never ran" from an
        unknown id without guessing a revision.
        """
        return [
            plan
            for plan in self._plans.revisions_for_session(self._session_id)
            if plan.plan_id == plan_id
        ]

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
            reference=self._needed_session_entry([step.pipeline for step in chain.steps]),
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
            reference=self._needed_session_entry([pipeline]),
        )
        return self._at_revision(plan, self.next_revision())

    def compile_proposal(self, proposal: PlanProposal) -> ExecutionPlan:
        """Compile an agent proposal into this session next revision.

        The proposal carries only what to run and on which inputs; identity,
        limits, outputs and provenance stay server-owned (compile_agent_proposal
        refuses an unknown pipeline or a malformed graph before any side effect).
        A step selector resolves against the reference registry as it is NOW.
        """
        plan = compile_agent_proposal(
            proposal,
            self._registry,
            self._session_id,
            self._workspace,
            self._read_roots,
            self._limits,
            reference=self._needed_session_entry([step.pipeline for step in proposal.steps]),
            references=self._references(),
        )
        return self._at_revision(plan, self.next_revision())

    def _references(self) -> tuple[ReferenceEntry, ...]:
        """The registry entries a selector or a stored digest resolves against."""
        return load_reference_entries(self._references_path)

    def _needed_session_entry(self, pipelines: Sequence[str]) -> ReferenceEntry | None:
        """The session entry, resolved only when a step actually consumes one.

        A plan whose pipelines take no reference must compile even when the
        registry dropped the session identity: failing it there would turn a
        registry edit into an outage for reference-free work. An unknown
        pipeline still resolves (the compiler reports it with its own error).
        """
        if not any(self._pipeline_needs_reference(name) for name in pipelines):
            return None
        return self._session_entry()

    def _pipeline_needs_reference(self, name: str) -> bool:
        # An unknown pipeline is the compiler's error to report ("pipeline ...
        # is not in the registry"), not a reference-resolution failure: saying
        # "the session reference is gone" for a typo would hide the real cause.
        try:
            return bool(self._registry.get(name).reference_required)
        except KeyError:
            return False

    def _session_entry(self) -> ReferenceEntry | None:
        """The session entry, refreshed from the live registry after a pin.

        _reference is the entry resolved when the drive started. pin_reference
        rewrites the registry file, so a manifest session that retries after a
        pin must see the new digest: the same 4-key identity is looked up again
        and replaces the stale snapshot. Matching folds case and separators,
        exactly like the compiler, so a re-spelled registry entry is not read
        as a different reference.

        A registry that is readable but no longer holds the identity fails
        closed: launching with the stale snapshot would claim a digest the
        registry no longer vouches for. An absent registry file keeps the
        snapshot (a deployment without a registry is legitimate).
        """
        entry = self._reference
        if entry is None:
            return None
        entries = self._references()
        for candidate in entries:
            if same_reference_identity(candidate, entry):
                return candidate
        if reference_registry_file(self._references_path) is not None:
            raise ValueError(
                f"the session reference {entry.organism}/{entry.assembly} is no longer in "
                "the registry: re-pin it before running another plan"
            )
        return entry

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
        allow_superseded: bool = False,
        tool_call_id: str | None = None,
    ) -> PlanRun:
        """Re-validate and execute one stored plan revision.

        allow_superseded replays a stored revision that is no longer the
        session active one (the QC preflight is activated before the main
        plan). The active-pointer guard still protects the main lineage: only
        the preflight node passes it.
        """
        validate_plan(
            plan,
            self._registry,
            self._workspace,
            self._input_roots,
            # A reference-free plan must execute even when the registry dropped
            # the session identity: resolve the entry only when a step uses one.
            reference=self._needed_session_entry([step.pipeline for step in plan.steps]),
            references=self._references(),
        )
        executor = PlanExecutor(
            self._ledger,
            self._runner,
            self._base,
            self._owner,
            self._boot,
            input_roots=self._input_roots,
        )
        return executor.execute(
            plan,
            token or CancellationToken(),
            on_step_done,
            allow_superseded=allow_superseded,
            tool_call_id=tool_call_id,
        )

    def relaunch_attempt(
        self,
        record: RunRecord,
        step: PlanStep,
        *,
        resume: bool,
    ) -> StepExecution:
        """Re-launch one stored attempt in place (spec 4.6), no new record.

        Recovery calls this for the same-attempt retries the table names: a
        running record with no pid and no lock in a clean work dir (nothing ran,
        resume=False) and a finished process with a known exit code whose outputs
        do not verify (resume=True, Nextflow -resume). The inputs and the work
        dir are the ones the write-ahead record captured, so this is the same
        attempt: no new RunRecord, no new plan revision, no recompile.
        """
        inputs: dict[str, str] = {}
        if isinstance(record.request, Mapping):
            captured = record.request.get("inputs")
            if isinstance(captured, Mapping):
                inputs = {str(name): str(value) for name, value in captured.items()}
        return self._runner.run(
            step,
            inputs,
            CancellationToken(),
            run_id=record.run_id,
            work_dir=Path(record.work_dir),
            resume=resume,
        )

    def execute_with_repairs(
        self,
        plan: ExecutionPlan,
        *,
        token: CancellationToken | None = None,
        on_step_done: Callable[[int, int, PlanStep, Any], None] | None = None,
        interventions: Sequence[dict] | None = None,
        on_intervention: Callable[[dict], None] | None = None,
        max_repairs: int = MAX_REPAIRS_PER_RUN,
        tool_call_id: str | None = None,
    ) -> tuple[PlanRun, list[dict]]:
        """Execute a plan lineage, repairing matched failures in new revisions.

        The checkpointed plan is the lineage root. A resume may find the
        lineage at a later revision (a repair became the active plan), so the
        current revision is executed instead of the superseded checkpoint, and
        the outcomes already recorded for the root steps are read back from the
        ledger: the returned PlanRun always covers every step of the root plan
        with its latest outcome and a status derived from them.

        A repair revision is activated only after the previous PlanRun returned
        (every step terminal). PlanStore refuses the activation while any
        RunRecord of the session is still open; the refusal stops healing with
        no new revision and no published intervention.
        """
        log = list(interventions or [])
        root = plan
        latest = self.lineage_outcomes(root)
        current = self.lineage_current(root)
        run = self.execute(
            current, token=token, on_step_done=on_step_done, tool_call_id=tool_call_id
        )
        latest.update({step.step_id: step for step in run.steps})
        repairs = 0
        while (
            self._projected_status(root, latest.values()) is PlanStatus.FAILED
            and repairs < max_repairs
        ):
            repair = self.compose_repair(current, run)
            if repair is None:
                break
            records = self._intervention_records(current, run, repair)
            try:
                self.save(repair)
            except PlanConflict as exc:
                logger.warning("session %s: repair not activated: %s", self._session_id, exc)
                break
            current = repair
            # Progress belongs to the plan the session started: a repair
            # revision would restart the bar (100 -> 50) for the same session.
            run = self.execute(repair, token=token, tool_call_id=tool_call_id)
            latest.update({step.step_id: step for step in run.steps})
            # Published only after the repair ran: "applied" describes the
            # launch, not the intent. A record written before execute would
            # claim a change reached Nextflow when the revision may not even
            # have started.
            for record in records:
                # Applied needs BOTH: the revision carries the delta, and the
                # repaired step actually ran. A carried delta of a step that
                # never launched changed nothing.
                record["after"]["applied"] = bool(
                    record["after"].get("applied")
                ) and self._repair_ran(repair, run, record)
            log.extend(records)
            if on_intervention is not None:
                for record in records:
                    on_intervention(record)
            repairs += 1
        projected = self._project(root, run, latest)
        self._last_run = projected
        self._root = (root.plan_id, root.revision)
        return projected, log

    # -- lineage -------------------------------------------------------------

    def lineage_current(self, plan: ExecutionPlan) -> ExecutionPlan:
        """The revision of this lineage a resume must execute.

        A repair revision becomes the session active plan, so the checkpointed
        root is superseded. Executing the stored root would be refused by the
        ledger (it is not active) and report a spurious failure, so a resume
        continues the lineage at its current revision. A revision that is not
        a repair of this plan is never substituted: the caller keeps the
        checkpointed plan and fails closed.
        """
        active = self.active()
        if active is None or active.plan_id == plan.plan_id:
            return plan
        if active.created_by != "repair":
            return plan
        step_ids = {step.id for step in plan.steps}
        if not all(step.kind == "repair" and step.id in step_ids for step in active.steps):
            return plan
        return active

    def lineage_outcomes(self, plan: ExecutionPlan) -> dict[str, StepRun]:
        """The latest recorded outcome of every step of a plan lineage.

        A repair revision carries only the failed steps, so the outcome of a
        step that already succeeded lives in the ledger. Reading it back is
        what lets a resumed session project the whole lineage without
        re-executing or recompiling anything.

        A recorded success is only as good as its frozen outputs: every
        SUCCEEDED/ACCEPTED record is re-verified against the root plan contract
        exactly like PlanExecutor._reuse does (spec section 4.6). A disappeared
        or changed artifact invalidates the verification and projects as
        output_changed, never as success.
        """
        steps = {step.id: step for step in plan.steps}
        latest: dict[str, StepRun] = {}
        for record in self._ledger.runs_for_session(self._session_id):
            step = steps.get(record.step_id)
            if step is not None:
                latest[record.step_id] = self._record_step_run(step, record)
        return latest

    def _record_step_run(self, step: PlanStep, record: RunRecord) -> StepRun:
        """Project one stored record, re-verifying a success against the disk."""
        if record.verification_state is VerificationState.INVALID:
            return _failed_step_run(
                record,
                step,
                "output_changed",
                "the recorded verification is invalid; the result can never be reused",
            )
        if record.state in (RunState.SUCCEEDED, RunState.ACCEPTED_WITHOUT_EXIT_CODE):
            if not record.output_hashes_frozen:
                return _failed_step_run(
                    record,
                    step,
                    "unverified_success",
                    "a succeeded record without frozen hashes cannot be reused",
                )
            if record.run_id in pruned_run_ids(self.store, self._session_id):
                # The operator archived the intermediates on purpose (loom gc):
                # re-verifying bytes that were deliberately deleted must not
                # turn a finished, verified success into a failure.
                return _record_step_run_plain(record, step.optional)
            check = verify_frozen(step, Path(record.work_dir), record.outputs or {})
            if not check.ok:
                # Fail closed and make the invalidation durable: invalid is
                # final, so no later projection can resurrect this record.
                self._ledger.mark_verification(
                    record.run_id, VerificationState.INVALID, actor=self._owner
                )
                return _failed_step_run(
                    record,
                    step,
                    check.error_code or "output_changed",
                    check.error or "the frozen outputs no longer verify",
                )
        return _record_step_run_plain(record, step.optional)

    def _projected_status(self, plan: ExecutionPlan, steps: Iterable[StepRun]) -> PlanStatus:
        """The lineage status derived from the projected steps.

        A required step that failed or was skipped can never be hidden by a
        later repair run: the status is computed from the whole projection, so
        a chain with one failed required step fails even when another step was
        healed successfully.
        """
        optional = {step.id: step.optional for step in plan.steps}
        statuses = [step.status for step in steps]
        if any(status is StepStatus.CANCELLED for status in statuses):
            return PlanStatus.CANCELLED
        if any(status is StepStatus.INTERRUPTED for status in statuses):
            return PlanStatus.INTERRUPTED
        required_failed = any(
            step.status not in (StepStatus.SUCCEEDED, StepStatus.SUCCEEDED_WITH_WARNINGS)
            for step in steps
            if not optional.get(step.step_id, False)
        )
        if required_failed:
            return PlanStatus.FAILED
        if any(step.status is not StepStatus.SUCCEEDED for step in steps):
            return PlanStatus.SUCCEEDED_WITH_WARNINGS
        return PlanStatus.SUCCEEDED

    def _project(
        self,
        plan: ExecutionPlan,
        last: PlanRun | None,
        latest: Mapping[str, StepRun],
    ) -> PlanRun:
        """Project the lineage into one PlanRun: root steps, latest outcomes.

        A step with no recorded outcome never ran (it was skipped because a
        dependency failed), so it projects as skipped; the status is derived
        from the projection, never copied from the last run. last is None when
        the projection is rebuilt from the ledger alone (a resumed drive has no
        in-memory run to report): the header then names the root revision.
        """
        steps = tuple(
            latest.get(step.id) or StepRun(step_id=step.id, status=StepStatus.SKIPPED)
            for step in plan.steps
        )
        return PlanRun(
            run_id=last.run_id if last is not None else f"{plan.plan_id}-r{plan.revision}",
            plan_id=last.plan_id if last is not None else plan.plan_id,
            revision=last.revision if last is not None else plan.revision,
            session_id=last.session_id if last is not None else plan.session_id,
            status=self._projected_status(plan, steps),
            steps=steps,
        )

    def session_outcome(self, root: tuple[str, int] | None = None) -> PlanRun | None:
        """The projected outcome of a plan lineage, or None when nothing ran.

        A resumed drive builds a new service, so the projection the previous
        process returned is gone. The ledger still has every record, and the
        lineage root is the revision the previous drive persisted (root): it is
        neither revision 1 of the active plan (a second plan of the session is
        stored at a later session revision, so no revision-1 row exists for it)
        nor the active plan itself (a repair revision is a different plan_id,
        derived from its own goal and steps). The root's outcomes are read back
        exactly like a repair resume does: every record of the root, plus every
        repair revision whose step ids are a subset of the root's, so a healed
        step overrides its failed root record and a repair cannot hide an
        unrepaired failure. None means nothing of this lineage ever reached the
        ledger, which the caller must not read as "no analysis was attempted".
        """
        if self._last_run is not None:
            return self._last_run
        plan = self._lineage_root(root or self._root)
        if plan is None:
            return None
        latest = self._lineage_steps(plan)
        if not latest:
            return None
        return self._project(plan, None, latest)

    def _lineage_root(self, reference: tuple[str, int] | None) -> ExecutionPlan | None:
        """The stored root revision of the lineage, or the best evidence left.

        reference is the durable pointer the drive persisted. Without one (a
        drive that died inside the plan, before the boundary that persists it)
        the active revision is the only evidence: a repair is resolved back to
        the plan it heals, so the projection still covers the steps it did not
        touch.
        """
        if reference is not None:
            try:
                return self.load(*reference)
            except PlanNotFound:
                return None
        active = self.active()
        if active is None:
            return None
        if active.created_by != "repair":
            return active
        return self._covering_root(active) or active

    def _covering_root(self, repair: ExecutionPlan) -> ExecutionPlan | None:
        """The stored non-repair revision whose steps contain the repair's."""
        ids = {step.id for step in repair.steps}
        best: ExecutionPlan | None = None
        for plan in self._lineage_plans():
            if plan.created_by == "repair" or not ids <= {step.id for step in plan.steps}:
                continue
            if best is None or len(plan.steps) > len(best.steps):
                best = plan
        return best

    def _lineage_plans(self) -> list[ExecutionPlan]:
        """Every stored revision this session's RunRecords refer to."""
        seen: dict[tuple[str, int], ExecutionPlan] = {}
        for record in self.records():
            key = (record.plan_id, record.revision)
            if key in seen:
                continue
            try:
                seen[key] = self.load(*key)
            except PlanNotFound:
                continue
        return list(seen.values())

    def _lineage_steps(self, root: ExecutionPlan) -> dict[str, StepRun]:
        """Latest recorded outcome per ROOT step, repair revisions included.

        A repair revision is a different plan_id, so filtering by plan_id alone
        would drop the record that healed a step. A record of an unrelated plan
        that reused a step id is excluded instead: the agent may run several
        plans in one session.
        """
        steps = {step.id: step for step in root.steps}
        plans: dict[tuple[str, int], ExecutionPlan] = {(root.plan_id, root.revision): root}
        latest: dict[str, StepRun] = {}
        for record in self.records():
            plan = self._lineage_plan(record, steps, plans)
            if plan is None or record.step_id not in steps:
                continue
            latest[record.step_id] = self._record_step_run(steps[record.step_id], record)
        return latest

    def _lineage_plan(
        self,
        record: RunRecord,
        steps: Mapping[str, PlanStep],
        cache: dict[tuple[str, int], ExecutionPlan],
    ) -> ExecutionPlan | None:
        """The stored revision of one record, when it belongs to the lineage."""
        key = (record.plan_id, record.revision)
        plan = cache.get(key)
        if plan is not None:
            return plan
        try:
            plan = self.load(*key)
        except PlanNotFound:
            return None
        if plan.created_by != "repair" or not {step.id for step in plan.steps} <= steps.keys():
            return None
        cache[key] = plan
        return plan

    # -- repair composition --------------------------------------------------

    def compose_repair(self, plan: ExecutionPlan, run: PlanRun) -> ExecutionPlan | None:
        """Derive the repair revision of a failed plan run, or None.

        Pure: no plan is stored and no intervention is published here. A repair
        target is a failed step whose failure a healing strategy recognises,
        plus every step that never ran because such a failure blocked it (a
        repaired producer must let its dependents run, otherwise the lineage can
        never complete). A step whose inputs cannot be resolved from a
        *succeeded* producer is left out rather than re-run against a stale or
        failed artifact.
        """
        if run.plan_id != plan.plan_id:
            raise ValueError(f"run {run.run_id} belongs to plan {run.plan_id}, not {plan.plan_id}")
        by_id = {step.id: step for step in plan.steps}
        runs = {step.step_id: step for step in run.steps}
        # Repair steps are built in plan order: a dependent step may only keep a
        # $steps reference to a producer that is itself in the repair revision.
        repair_ids: set[str] = set()
        parents: dict[str, str] = {}
        steps: list[PlanStep] = []
        for step in plan.steps:
            step_run = runs.get(step.id)
            if step_run is None:
                continue
            parent: str | None
            if step_run.status in (StepStatus.FAILED, StepStatus.FAILED_OPTIONAL):
                if step_run.run_id is None or self._matched_strategy(step_run) is None:
                    continue
                parent = step_run.run_id
            elif step_run.status is StepStatus.SKIPPED:
                # A step that never ran because a dependency failed: it is
                # repaired with the producer that blocked it, but only when
                # every other dependency is satisfied (repaired in this
                # revision, or already succeeded). A repair revision must never
                # launch a step with an unsatisfied required dependency.
                deps = self._dependencies(step, by_id)
                blocked = any(
                    dep not in repair_ids
                    and (
                        (dep_run := runs.get(dep)) is None
                        or dep_run.status
                        not in (StepStatus.SUCCEEDED, StepStatus.SUCCEEDED_WITH_WARNINGS)
                    )
                    for dep in deps
                )
                if not deps or blocked:
                    continue
                parent = next((parents[dep] for dep in deps if dep in parents), None)
            else:
                continue
            if parent is None:
                continue
            repaired = self._repair_step(
                step, by_id, runs, repair_ids, parent, plan.limits.memory_budget_gb
            )
            if repaired is not None:
                steps.append(repaired)
                repair_ids.add(step.id)
                parents[step.id] = parent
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

    def _dependencies(self, step: PlanStep, by_id: Mapping[str, PlanStep]) -> tuple[str, ...]:
        """Explicit needs plus the implicit dependency of every $steps reference."""
        deps = list(step.needs)
        for raw in step.inputs.values():
            reference = step_reference(raw)
            if reference is not None and reference[0] not in deps:
                deps.append(reference[0])
        return tuple(dep for dep in deps if dep in by_id)

    def _repair_step(
        self,
        step: PlanStep,
        by_id: Mapping[str, PlanStep],
        runs: Mapping[str, StepRun],
        repair_ids: set[str],
        parent_run_id: str,
        memory_budget_gb: float,
    ) -> PlanStep | None:
        """One failed or blocked step as a repair step with resolved inputs."""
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
            if producer_run.status not in (
                StepStatus.SUCCEEDED,
                StepStatus.SUCCEEDED_WITH_WARNINGS,
            ):
                # The artifact of a failed or interrupted run is never consumed
                # by a repair, even when the bytes happen to exist on disk.
                return None
            try:
                matches = contract.resolve_matches(producer_run.work_dir)
            except (OSError, RuntimeError, ValueError):
                return None
            if not matches:
                return None
            inputs[name] = str(matches[0])
        resources, params, pre_commands = self._repair_deltas(
            step, runs.get(step.id), memory_budget_gb
        )
        return step.model_copy(
            update={
                "kind": "repair",
                "parent_run_id": parent_run_id,
                "needs": tuple(dep for dep in step.needs if dep in repair_ids),
                "inputs": inputs,
                "resources": resources,
                "params": params,
                "pre_commands": pre_commands,
            }
        )

    def _repair_deltas(
        self, step: PlanStep, step_run: StepRun | None, memory_budget_gb: float
    ) -> tuple[ResourceRequest, dict[str, ScalarParam], tuple[tuple[str, ...], ...]]:
        """The deltas this repair can carry: resources, params, pre-commands.

        The manifest hint is the floor and the plan budget the ceiling for
        memory; a parameter delta is applied only when the manifest declares
        the parameter and the value passes its schema; an index plan becomes
        the step's argv preparation commands. A delta the plan cannot express
        is dropped rather than faked: the intervention record then says the
        change was not applied, and the step still gets its repair revision.
        """
        unchanged = (step.resources, dict(step.params), step.pre_commands)
        if step_run is None:
            return unchanged
        try:
            strategy = self._matched_strategy(step_run)
            if strategy is None:
                return unchanged
            _before, after = self._intended_change(step, strategy, self._failure_for(step_run))
        except Exception:
            # The delta is an optimisation of the repair, not its reason: a
            # manifest this code cannot read must not cost the step its repair
            # revision.
            logger.debug("healing delta unavailable", exc_info=True)
            return unchanged
        return (
            self._healed_resources(step, after, memory_budget_gb),
            self._adjusted_params(step, after),
            _index_pre_commands(after),
        )

    def _healed_resources(
        self, step: PlanStep, after: Mapping[str, Any], memory_budget_gb: float
    ) -> ResourceRequest:
        """The resource request this repair carries, after the strategy.

        The manifest hint is the floor; a matched strategy may raise it (an
        OOM repair asks for double the memory). The plan budget is the
        ceiling: a healing request is capped by it, never used to raise it —
        the budget is a safety bound, and a repair that cannot fit keeps the
        manifest request instead of failing the whole revision.
        """
        requested = (after.get("resources") or {}).get("memory_gb")
        if not isinstance(requested, (int, float)) or isinstance(requested, bool):
            return step.resources
        capped = min(float(requested), float(memory_budget_gb))
        if capped <= step.resources.memory_gb:
            return step.resources
        return ResourceRequest(memory_gb=capped, measured=False)

    def _adjusted_params(self, step: PlanStep, after: Mapping[str, Any]) -> dict[str, ScalarParam]:
        """The step's params with the strategy's parameter delta applied.

        A parameter the manifest does not declare is skipped: the manifest is
        the contract, and a repair that silently extended it would launch with
        a value the pipeline never modelled. A value the schema refuses (type,
        range) is skipped for the same reason, one parameter at a time, so a
        partially applicable delta still relaxes what it can.
        """
        adjustments = (after.get("metadata") or {}).get("param_adjustments")
        if not isinstance(adjustments, Mapping):
            return dict(step.params)
        spec = self._spec_for(step)
        if spec is None:
            return dict(step.params)
        declared = {parameter.name for parameter in spec.parameters}
        params = dict(step.params)
        for name, value in adjustments.items():
            if name not in declared or not isinstance(value, (bool, int, float, str)):
                continue
            try:
                params = _validated_params(spec, {**params, name: value})
            except ValueError:
                logger.info(
                    "session %s: healing parameter %r=%r is refused by the manifest; skipped",
                    self._session_id,
                    name,
                    value,
                )
        return params

    def _failure_for(self, step_run: StepRun | None) -> Any:
        """The failure context of one failed step run, or None without a work dir.

        The strategies read the log tail from here: without it a strategy can
        only publish a marker, and the repair carries no executable plan.
        """
        if step_run is None or not step_run.work_dir:
            return None
        return build_failure_context(Path(step_run.work_dir), step_run.exit_code)

    def _matched_strategy(self, step_run: StepRun) -> Any:
        """The healing strategy recognising this failed run, if any."""
        failure = self._failure_for(step_run)
        return None if failure is None else match_strategy(failure)

    def _intervention_records(
        self, plan: ExecutionPlan, run: PlanRun, repair: ExecutionPlan
    ) -> list[dict]:
        """One truthful intervention per matched failure of the repaired run.

        The record publishes the change the strategy intended AND whether the
        repair revision actually carries it: a strategy delta becomes step
        params, pre-commands or a raised memory request (see _repair_deltas),
        and a strategy that only names an intent (a contig normalisation, a
        container pin) has no expression in the plan. "applied" is True only
        for the former, and only once the repaired step has run.
        """
        runs = {step.step_id: step for step in run.steps}
        repaired = {step.id: step for step in repair.steps}
        records: list[dict] = []
        for step in plan.steps:
            step_run = runs.get(step.id)
            repair_step = repaired.get(step.id)
            if step_run is None or repair_step is None:
                continue
            if step_run.status not in (StepStatus.FAILED, StepStatus.FAILED_OPTIONAL):
                continue
            strategy = self._matched_strategy(step_run)
            if strategy is None:
                continue
            before, after = self._intended_change(step, strategy, self._failure_for(step_run))
            record = Intervention(
                type=strategy.intervention_type,
                strategy=strategy.name,
                before={
                    **before,
                    "run_id": step_run.run_id,
                    "work_dir": step_run.work_dir,
                    "exit_code": step_run.exit_code,
                    "error": step_run.error,
                },
                after={
                    **after,
                    "plan_id": repair.plan_id,
                    "revision": repair.revision,
                    "steps": [item.id for item in repair.steps],
                    "kind": "repair",
                    "parent_run_id": step_run.run_id,
                    # Provisional: the caller keeps it only if the step ran.
                    "applied": _carries_change(step, repair_step),
                },
            ).as_dict()
            records.append(record)
        return records

    def _repair_ran(self, repair: ExecutionPlan, run: PlanRun, record: dict) -> bool:
        """Whether the repaired step of this record actually launched.

        A carried change is only applied if the step ran: a revision that was
        saved and never executed, or a step skipped because a dependency
        failed, must not claim the change reached the runner.
        """
        parent = (record.get("before") or {}).get("run_id")
        ids = {item.id for item in repair.steps if item.parent_run_id == parent}
        if not ids:
            return False
        return any(
            item.step_id in ids
            and item.status
            in (
                StepStatus.SUCCEEDED,
                StepStatus.SUCCEEDED_WITH_WARNINGS,
                StepStatus.FAILED,
                StepStatus.FAILED_OPTIONAL,
            )
            for item in run.steps
        )

    def _intended_change(
        self, step: PlanStep, strategy: Any, failure: Any = None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """The before/after descriptors of the change the strategy intends."""
        fallback = {
            "pipeline": step.pipeline,
            "params": dict(step.params),
            "resources": {"memory_gb": step.resources.memory_gb},
            "metadata": {},
        }
        spec = self._spec_for(step)
        if spec is None:
            return dict(fallback), dict(fallback)
        return intended_request_change(strategy, spec, step.params, failure)

    def _spec_for(self, step: PlanStep) -> PipelineSpec | None:
        """The executable manifest of the step, or None when it cannot be read."""
        try:
            if step.source:
                return load_pipeline(step.source)
            return self._registry.require_runnable(step.pipeline)
        except (KeyError, OSError, ValueError):
            return None


def _carries_change(step: PlanStep, repaired: PlanStep) -> bool:
    """Whether a repair step actually carries a strategy delta.

    Compared against the failed step, so a repair that only re-runs the same
    parameters is honestly reported as "the plan cannot express this change".
    """
    return (
        repaired.params != step.params
        or repaired.pre_commands != step.pre_commands
        or repaired.resources != step.resources
    )


def _index_pre_commands(after: Mapping[str, Any]) -> tuple[tuple[str, ...], ...]:
    """The index build plan a strategy proposed, as argv pre-commands.

    A malformed plan yields no command at all: an invented or half-parsed
    build would run a tool nobody asked for, which is worse than a repair that
    admits it cannot prepare the index.
    """
    planned = (after.get("metadata") or {}).get("index_commands")
    if not isinstance(planned, list):
        return ()
    commands: list[tuple[str, ...]] = []
    for item in planned:
        if not isinstance(item, Mapping):
            return ()
        tool = item.get("tool")
        arguments = item.get("args")
        if not isinstance(tool, str) or not tool:
            return ()
        if not isinstance(arguments, list):
            return ()
        if not all(isinstance(argument, str) and argument for argument in arguments):
            return ()
        commands.append((tool, *arguments))
    return tuple(commands)


def _record_step_run_plain(record: RunRecord, optional: bool) -> StepRun:
    """Project a stored RunRecord into the PlanRun step shape."""
    detail = record.result if isinstance(record.result, Mapping) else {}
    error_code = detail.get("error_code")
    error = record.error or detail.get("error")
    return StepRun(
        step_id=record.step_id,
        status=_record_status(record, optional),
        run_id=record.run_id,
        work_dir=record.work_dir,
        exit_code=record.exit_code,
        error_code=str(error_code) if error_code else None,
        error=str(error) if error else None,
    )


def _failed_step_run(record: RunRecord, step: PlanStep, error_code: str, error: str) -> StepRun:
    """Project one record as a failed step (a lost verification is not success)."""
    return StepRun(
        step_id=record.step_id,
        status=StepStatus.FAILED_OPTIONAL if step.optional else StepStatus.FAILED,
        run_id=record.run_id,
        work_dir=record.work_dir,
        exit_code=record.exit_code,
        error_code=error_code,
        error=error,
    )


def _record_status(record: RunRecord, optional: bool) -> StepStatus:
    """The step status of one terminal (or still open) RunRecord.

    An invalid verification is final (never success); an open record is never
    success either: it projects as interrupted so the lineage fails closed until
    recovery reconciles it (Task 8).
    """
    if record.verification_state is VerificationState.INVALID:
        return StepStatus.FAILED_OPTIONAL if optional else StepStatus.FAILED
    state = record.state
    if state is RunState.SUCCEEDED:
        return StepStatus.SUCCEEDED
    if state is RunState.ACCEPTED_WITHOUT_EXIT_CODE:
        return StepStatus.SUCCEEDED_WITH_WARNINGS
    if state is RunState.CANCELLED:
        return StepStatus.CANCELLED
    if state is RunState.FAILED:
        return StepStatus.FAILED_OPTIONAL if optional else StepStatus.FAILED
    return StepStatus.INTERRUPTED
