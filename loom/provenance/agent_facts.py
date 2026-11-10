"""Deterministic agent facts: plans, runs, frozen evidence, audit trail.

An AgentFacts document is the only evidence a provenance crate and its report
are built from. It is a pure projection of the durable state — the stored plan
revisions, the write-ahead RunRecords, the output hashes frozen at completion,
the input manifests, the traces, the environment and the human actions — so it
never reads a model message, an <execute> block or an <observation> body: those
are not evidence.

The facts are frozen and serializable; two calls over the same durable state
produce the same canonical JSON. They never re-hash a work dir: the recorded
hashes stay authoritative, and a drift is flagged through the ledger's
verification state (which the audited re-verification path sets), never by
silently replacing a recorded digest with the current one.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from loom.execution.ledger import RunLedger, RunRecord
from loom.execution.models import (
    TERMINAL_RUN_STATES,
    ExecutionPlan,
    PlanStatus,
    PlanStep,
    RunState,
    VerificationState,
    canonical_json,
)
from loom.execution.plan_store import PlanNotFound, PlanStore
from loom.server.store import SessionStore

__all__ = [
    "AgentFacts",
    "ApprovalFacts",
    "ArtifactFacts",
    "EnvironmentFact",
    "InputFacts",
    "InterventionFacts",
    "OutputContractFacts",
    "OutputFacts",
    "PlanFacts",
    "PlanStepFacts",
    "ProvenanceError",
    "RunFacts",
    "TranscriptFacts",
    "build_agent_facts",
]

#: How many audit rows one session's approvals may contribute. A session with
#: more human actions than this is already outside the pilot envelope; the
#: bound keeps the facts document from growing without limit.
MAX_APPROVALS = 1000


class ProvenanceError(RuntimeError):
    """The evidence required for a provenance artifact is missing or invalid."""


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class OutputContractFacts(_Frozen):
    """One declared output of a plan step (the contract the run was held to)."""

    name: str
    glob: str
    kind: str
    min_bytes: int


class PlanStepFacts(_Frozen):
    """One resolved step of a stored plan revision."""

    id: str
    kind: str
    pipeline: str
    needs: tuple[str, ...] = ()
    inputs: dict[str, str] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    params_hash: str
    outputs: tuple[OutputContractFacts, ...] = ()
    optional: bool = False
    pipeline_content_hash: str
    reference_sha256: str | None = None
    parent_run_id: str | None = None
    source: str | None = None


class PlanFacts(_Frozen):
    """One immutable plan revision; body is None when it was not stored."""

    plan_id: str
    revision: int
    plan_hash: str | None = None
    created_by: str | None = None
    goal: str | None = None
    body: dict[str, Any] | None = None
    steps: tuple[PlanStepFacts, ...] = ()


class InputFacts(_Frozen):
    """One file of a run's input manifest, hashed before the launch."""

    path: str
    size: int
    sha256: str


class OutputFacts(_Frozen):
    """One output digest frozen at completion (never a disk re-hash)."""

    path: str
    sha256: str


class RunFacts(_Frozen):
    """One write-ahead RunRecord projected for provenance."""

    run_id: str
    plan_id: str
    revision: int
    step_id: str
    attempt: int
    tool_call_id: str | None = None
    state: RunState
    verification_state: VerificationState
    exit_code: int | None = None
    work_dir: str
    inputs_hash: str | None = None
    inputs: tuple[InputFacts, ...] = ()
    params: dict[str, Any] = Field(default_factory=dict)
    params_hash: str
    outputs: tuple[OutputFacts, ...] = ()
    output_hashes_frozen: bool = False
    trace_path: str | None = None
    accepted_actor: str | None = None
    error: str | None = None
    result: dict[str, Any] | None = None
    owner_instance_id: str | None = None
    boot_id: str | None = None
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    updated_at: str

    @property
    def verified_success(self) -> bool:
        """A terminal success whose outputs were verified at completion."""
        return (
            self.state in (RunState.SUCCEEDED, RunState.ACCEPTED_WITHOUT_EXIT_CODE)
            and self.verification_state is VerificationState.VERIFIED
        )


class EnvironmentFact(_Frozen):
    """One environment value the run was executed with."""

    name: str
    value: str


class InterventionFacts(_Frozen):
    """One WP4 intervention, including an intent that was not applied."""

    index: int
    type: str
    strategy: str | None = None
    before: Any = None
    after: Any = None
    timestamp: str | None = None
    applied: bool | None = None


class ApprovalFacts(_Frozen):
    """One attributed human action from the audit trail."""

    id: int
    actor: str
    action: str
    detail: str | None = None
    created_at: str


class TranscriptFacts(_Frozen):
    """How many provider-visible messages the session recorded."""

    entries: int
    last_seq: int


class ArtifactFacts(_Frozen):
    """One durable artifact an analysis produced outside a Nextflow plan.

    A notebook run or a CLI chain is a real analysis: it consumed inputs, ran
    code and produced outputs. Its evidence is the artifact and its digest,
    not a plan revision the registry never compiled.
    """

    kind: str
    key: str
    sha256: str
    size: int


class AgentFacts(_Frozen):
    """The deterministic evidence document of one session.

    analysis_performed is False only for an answer-only session: no plan was
    ever stored and no RunRecord exists. Such a session is allowed without
    plan/run evidence — its report is session metadata, the transcript
    reference and the Interpretation.
    """

    session_id: str
    runtime: str | None = None
    mode: str | None = None
    analysis_performed: bool
    plan: PlanFacts | None = None
    plans: tuple[PlanFacts, ...] = ()
    runs: tuple[RunFacts, ...] = ()
    environment: tuple[EnvironmentFact, ...] = ()
    interventions: tuple[InterventionFacts, ...] = ()
    approvals: tuple[ApprovalFacts, ...] = ()
    transcript: TranscriptFacts | None = None
    plan_status: str | None = None
    #: Artifacts of an analysis that ran without a compiled plan (notebook,
    #: CLI chain). They are the evidence a plan body would otherwise carry.
    artifacts: tuple[ArtifactFacts, ...] = ()

    def missing_evidence(self) -> list[str]:
        """Evidence a provenance artifact cannot be built without.

        Only an analysis session is held to this contract. The final LLM text
        is deliberately not part of it: it is the Interpretation, never a fact.
        """
        if not self.analysis_performed:
            return []
        missing: list[str] = []
        # An artifact-only analysis has no plan to cite: its artifacts with
        # their digests are the evidence, and an empty list is not one.
        if (self.plan is None or not self.plan.body) and not self.artifacts:
            missing.append("the analysis plan body")
        for run in self.runs:
            if not run.work_dir:
                missing.append(f"work_dir of run {run.run_id}")
            if not run.inputs_hash:
                missing.append(f"input manifest of run {run.run_id}")
            if run.verified_success and not run.trace_path:
                missing.append(f"trace of run {run.run_id}")
        return missing

    def done_blocker(self) -> str | None:
        """Why done cannot be claimed from these facts, or None."""
        if not self.analysis_performed:
            return None
        if (self.plan is None or not self.plan.body) and not self.artifacts:
            return "the analysis plan body is not available"
        # A stored plan with no RunRecord is not decided here: the transcript's
        # run_plan call is what proves an attempt (Task 7/8), and that path
        # fails the session as plan_failed. An unattempted plan is not a run.
        for run in self.runs:
            if run.state not in TERMINAL_RUN_STATES:
                return f"run {run.run_id} is {run.state.value}: it is not terminal"
            if run.verification_state is VerificationState.INVALID:
                return f"run {run.run_id} was invalidated: its outputs no longer verify"
            if run.state is RunState.SUCCEEDED and not run.verified_success:
                return f"run {run.run_id} succeeded without verified outputs"
            if (
                run.state is RunState.ACCEPTED_WITHOUT_EXIT_CODE
                and run.verification_state is not VerificationState.VERIFIED
            ):
                return f"run {run.run_id} was accepted without verified outputs"
            if run.state is RunState.SUCCEEDED and run.exit_code is None:
                return f"run {run.run_id} has no exit code"
            if run.state is RunState.ACCEPTED_WITHOUT_EXIT_CODE and run.exit_code is not None:
                return (
                    f"run {run.run_id} is accepted without an exit code but"
                    f" records exit code {run.exit_code}"
                )
            if run.verified_success and not run.trace_path:
                return f"run {run.run_id} has no trace"
        if self.plan_status in {
            PlanStatus.FAILED.value,
            PlanStatus.INTERRUPTED.value,
            PlanStatus.CANCELLED.value,
        }:
            return f"the plan is {self.plan_status}"
        return None


# --- projections -------------------------------------------------------------


def _hash_json(value: Any) -> str:
    """sha256 of the canonical JSON of a value (params, inputs)."""
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _step_facts(step: PlanStep) -> PlanStepFacts:
    return PlanStepFacts(
        id=step.id,
        kind=step.kind,
        pipeline=step.pipeline,
        needs=tuple(step.needs),
        inputs=dict(step.inputs),
        params=dict(step.params),
        params_hash=_hash_json(dict(step.params)),
        outputs=tuple(
            OutputContractFacts(
                name=contract.name,
                glob=contract.glob,
                kind=contract.kind,
                min_bytes=contract.min_bytes,
            )
            for contract in step.outputs
        ),
        optional=step.optional,
        pipeline_content_hash=step.pipeline_content_hash,
        reference_sha256=step.reference_sha256,
        parent_run_id=step.parent_run_id,
        source=step.source,
    )


def _plan_facts(plan: ExecutionPlan) -> PlanFacts:
    return PlanFacts(
        plan_id=plan.plan_id,
        revision=plan.revision,
        plan_hash=plan.plan_hash,
        created_by=plan.created_by,
        goal=plan.goal,
        body=plan.model_dump(mode="json"),
        steps=tuple(_step_facts(step) for step in plan.steps),
    )


def _placeholder_plan(plan_id: str, revision: int) -> PlanFacts:
    """A revision a RunRecord names but the store no longer has."""
    return PlanFacts(plan_id=plan_id, revision=revision)


def _trace_path(work_dir: str) -> str | None:
    """The run's trace file, when it exists; no content is read here."""
    path = Path(work_dir) / "trace.txt"
    return str(path) if path.is_file() else None


def _run_facts(
    record: RunRecord,
    plans: Mapping[tuple[str, int], ExecutionPlan | None],
    ledger: RunLedger,
    accepted: Mapping[str, str],
) -> RunFacts:
    plan = plans.get((record.plan_id, record.revision))
    step = next((item for item in plan.steps if item.id == record.step_id), None) if plan else None
    request = record.request if isinstance(record.request, Mapping) else {}
    raw_params = request.get("params")
    params: dict[str, Any] = (
        dict(raw_params) if isinstance(raw_params, Mapping) else dict(step.params) if step else {}
    )
    outputs: tuple[OutputFacts, ...] = ()
    if record.output_hashes_frozen:
        # The ledger is the only source of an output digest: provenance never
        # re-hashes a work dir (a mutated file keeps its recorded hash).
        frozen = ledger.frozen_outputs(record.run_id)
        outputs = tuple(
            OutputFacts(path=str(path), sha256=str(digest))
            for path, digest in sorted(frozen.items())
        )
    return RunFacts(
        run_id=record.run_id,
        plan_id=record.plan_id,
        revision=record.revision,
        step_id=record.step_id,
        attempt=record.attempt,
        tool_call_id=record.tool_call_id,
        state=record.state,
        verification_state=record.verification_state,
        exit_code=record.exit_code,
        work_dir=record.work_dir,
        inputs_hash=record.inputs_hash,
        inputs=tuple(
            InputFacts(path=entry.path, size=entry.size, sha256=entry.sha256)
            for entry in record.input_manifest
        ),
        params=params,
        params_hash=_hash_json(params),
        outputs=outputs,
        output_hashes_frozen=record.output_hashes_frozen,
        trace_path=_trace_path(record.work_dir),
        accepted_actor=accepted.get(record.run_id),
        error=record.error,
        result=dict(record.result) if isinstance(record.result, Mapping) else None,
        owner_instance_id=record.owner_instance_id,
        boot_id=record.boot_id,
        created_at=record.created_at,
        started_at=record.started_at,
        finished_at=record.finished_at,
        updated_at=record.updated_at,
    )


def _select_root_plan(
    plan_store: PlanStore,
    session_id: str,
    stored: Sequence[ExecutionPlan],
) -> ExecutionPlan | None:
    """The lineage root when the caller did not name one.

    The active revision is the last activated plan; a session whose active
    pointer was lost falls back to its earliest stored revision. A record whose
    plan is gone yields no root: the missing body is reported, never guessed.
    """
    try:
        active = plan_store.active_for_session(session_id)
    except ValueError:
        active = None
    if active is not None:
        return active
    if stored:
        return stored[0]
    return None


def _accepted_actors(store: SessionStore, session_id: str) -> dict[str, str]:
    """run_id → actor of every explicit accept_without_exit_code transition."""
    actors: dict[str, str] = {}
    for event in store.get_events(session_id):
        if event["kind"] != "run_accepted_without_exit_code":
            continue
        try:
            payload = json.loads(event["payload"])
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        run_id = payload.get("run_id")
        actor = payload.get("actor")
        if isinstance(run_id, str) and isinstance(actor, str) and run_id and actor:
            actors[run_id] = actor
    return actors


def _intervention_body(record: Mapping[str, Any]) -> dict[str, Any]:
    """The comparable part of one intervention record."""
    return {
        "type": record.get("type"),
        "strategy": record.get("strategy"),
        "before": record.get("before"),
        "after": record.get("after"),
        "timestamp": record.get("timestamp"),
    }


def _intervention_facts(records: Sequence[Mapping[str, Any]]) -> tuple[InterventionFacts, ...]:
    facts: list[InterventionFacts] = []
    for index, record in enumerate(records):
        raw_type = record.get("type")
        after = record.get("after")
        applied = after.get("applied") if isinstance(after, Mapping) else None
        facts.append(
            InterventionFacts(
                index=index,
                type=str(raw_type) if raw_type is not None else "unknown",
                strategy=(str(record["strategy"]) if record.get("strategy") is not None else None),
                before=record.get("before"),
                after=after,
                timestamp=(str(record["timestamp"]) if record.get("timestamp") else None),
                applied=bool(applied) if isinstance(applied, bool) else None,
            )
        )
    return tuple(facts)


def _collect_interventions(
    store: SessionStore,
    session_id: str,
    explicit: Sequence[Mapping[str, Any]] | None,
) -> tuple[InterventionFacts, ...]:
    """The explicit (graph state) records plus the durable session events.

    The graph state is the in-memory copy; the events are the durable trail. A
    record present in both is kept once, so a resume cannot duplicate it.
    """
    records: list[dict[str, Any]] = [dict(item) for item in (explicit or [])]
    seen = {canonical_json(_intervention_body(record)) for record in records}
    for event in store.get_events(session_id):
        if event["kind"] != "intervention":
            continue
        try:
            payload = json.loads(event["payload"])
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        key = canonical_json(_intervention_body(payload))
        if key in seen:
            continue
        seen.add(key)
        records.append(payload)
    return _intervention_facts(records)


def _approval_facts(store: SessionStore, session_id: str) -> tuple[ApprovalFacts, ...]:
    rows = store.list_audit(limit=MAX_APPROVALS, session_id=session_id)
    facts = [
        ApprovalFacts(
            id=int(row["id"]),
            actor=str(row["actor"]),
            action=str(row["action"]),
            detail=str(row["detail"]) if row.get("detail") is not None else None,
            created_at=str(row["created_at"]),
        )
        for row in rows
    ]
    return tuple(sorted(facts, key=lambda item: item.id))


def _transcript_facts(store: SessionStore, session_id: str) -> TranscriptFacts | None:
    # Local import: the transcript module belongs to the agent layer; provenance
    # only needs its read side, and importing it at module scope would couple
    # the two packages for every provenance import.
    from loom.agent.transcript import TranscriptStore

    entries = TranscriptStore(store).load(session_id)
    if not entries:
        return None
    return TranscriptFacts(entries=len(entries), last_seq=entries[-1].seq)


def _environment_facts(
    store: SessionStore,
    session_id: str,
    environment: Mapping[str, Any] | None,
) -> tuple[EnvironmentFact, ...]:
    values: dict[str, str] = {}
    stored = store.get_fact(session_id, "environment")
    if isinstance(stored, Mapping):
        for name, value in stored.items():
            values[str(name)] = str(value)
    for name, value in (environment or {}).items():
        values[str(name)] = str(value)
    return tuple(EnvironmentFact(name=name, value=values[name]) for name in sorted(values))


def _run_step_status(run: RunFacts | None) -> str:
    """One step outcome, projected exactly like PlanService._record_status."""
    if run is None:
        return "skipped"
    if run.verification_state is VerificationState.INVALID:
        return "failed"
    if run.state is RunState.SUCCEEDED:
        return "succeeded"
    if run.state is RunState.ACCEPTED_WITHOUT_EXIT_CODE:
        return "succeeded_with_warnings"
    if run.state is RunState.CANCELLED:
        return "cancelled"
    if run.state is RunState.FAILED:
        return "failed"
    return "interrupted"


def _plan_status(
    root: ExecutionPlan | None,
    plans: Mapping[tuple[str, int], ExecutionPlan | None],
    runs: Sequence[RunFacts],
) -> str | None:
    """The lineage status derived from the root plan's latest recorded outcomes.

    Mirrors PlanService._projected_status (Task 6): a required failure can never
    be hidden, an optional failure makes the plan succeeded_with_warnings, and a
    repair revision (a different plan_id) overrides the step it healed.
    """
    if root is None or not root.steps:
        return None
    step_ids = {step.id for step in root.steps}
    latest: dict[str, RunFacts] = {}
    for run in runs:
        if run.step_id not in step_ids:
            continue
        plan = plans.get((run.plan_id, run.revision))
        same = run.plan_id == root.plan_id and run.revision == root.revision
        repair = (
            plan is not None
            and plan.created_by == "repair"
            and {step.id for step in plan.steps} <= step_ids
        )
        if not (same or repair):
            continue
        latest[run.step_id] = run
    if not latest:
        return None
    outcomes = [(step.optional, _run_step_status(latest.get(step.id))) for step in root.steps]
    statuses = [status for _, status in outcomes]
    if "cancelled" in statuses:
        return PlanStatus.CANCELLED.value
    if "interrupted" in statuses:
        return PlanStatus.INTERRUPTED.value
    required_failed = any(
        not optional and status not in {"succeeded", "succeeded_with_warnings"}
        for optional, status in outcomes
    )
    if required_failed:
        return PlanStatus.FAILED.value
    if any(status != "succeeded" for status in statuses):
        return PlanStatus.SUCCEEDED_WITH_WARNINGS.value
    return PlanStatus.SUCCEEDED.value


def build_agent_facts(
    store: SessionStore,
    session_id: str,
    plan: ExecutionPlan | None = None,
    runs: Sequence[RunRecord] | None = None,
    *,
    environment: Mapping[str, Any] | None = None,
    interventions: Sequence[Mapping[str, Any]] | None = None,
    artifacts: Sequence[ArtifactFacts] = (),
) -> AgentFacts:
    """Project the durable state of one session into frozen, deterministic facts.

    Args:
        store: The durable session store (plans, runs, events, audit).
        session_id: The session whose evidence is collected.
        plan: The lineage root the caller knows; None selects the active plan
            (or the earliest stored revision when the pointer is gone).
        runs: The records to include; None reads every record of the session.
        environment: Environment values known to the caller (profile, binary).
        interventions: WP4 records the caller already holds (graph state); the
            durable intervention events are merged in, without duplicates.

    Raises:
        ProvenanceError: The session does not exist.

    """
    session = store.get_session(session_id)
    if session is None:
        raise ProvenanceError(f"unknown session: {session_id}")
    plan_store = PlanStore(store)
    ledger = RunLedger(store)
    stored = plan_store.revisions_for_session(session_id)
    plans: dict[tuple[str, int], ExecutionPlan | None] = {
        (item.plan_id, item.revision): item for item in stored
    }
    if plan is not None:
        plans[(plan.plan_id, plan.revision)] = plan
    records = list(runs) if runs is not None else ledger.runs_for_session(session_id)
    for record in records:
        key = (record.plan_id, record.revision)
        if key in plans:
            continue
        try:
            plans[key] = plan_store.load(*key)
        except (PlanNotFound, ValueError):
            # A record whose plan is gone is an incomplete audit trail: keep the
            # reference (the missing body is reported), never invent a plan.
            plans[key] = None

    root = plan if plan is not None else _select_root_plan(plan_store, session_id, stored)
    if root is not None:
        plans[(root.plan_id, root.revision)] = root
    accepted = _accepted_actors(store, session_id)
    run_facts = tuple(_run_facts(record, plans, ledger, accepted) for record in records)
    plan_facts = {
        key: _plan_facts(value) if value is not None else _placeholder_plan(*key)
        for key, value in plans.items()
    }
    return AgentFacts(
        session_id=session_id,
        runtime=str(session["runtime"]) if session.get("runtime") else None,
        mode=str(session["mode"]) if session.get("mode") else None,
        analysis_performed=bool(plans) or bool(run_facts) or bool(artifacts),
        plan=plan_facts[(root.plan_id, root.revision)] if root is not None else None,
        plans=tuple(plan_facts[key] for key in sorted(plan_facts)),
        runs=run_facts,
        environment=_environment_facts(store, session_id, environment),
        interventions=_collect_interventions(store, session_id, interventions),
        approvals=_approval_facts(store, session_id),
        transcript=_transcript_facts(store, session_id),
        plan_status=_plan_status(root, plans, run_facts),
        artifacts=tuple(artifacts),
    )
