"""Recovery: resume a saved plan from the ledger (spec sections 4.2, 4.6, 4.10).

Recovery is what stands between a crash and a second side effect. It runs
before a drive, and it never guesses:

* the execution lease is claimed FIRST, so a second process can never drive the
  same session;
* the path is chosen from the persisted sessions.runtime marker only, never
  from "this session has a plan" or "this session has a transcript";
* the plan is loaded from PlanStore, never recompiled, and the model is not
  called before every open run has been reconciled;
* open RunRecords of a dead boot are adopted (after the ledger confirms their
  heartbeat is stale), reconciled in the order they were written (spec 4.6) and
  reported truthfully: a live pid/lock is interrupted/HITL, a lost exit code is
  verified_without_exit_code, never success or done;
* a clean prelaunch record (write-ahead intent, no lock, no pid, no artifacts)
  is the SAME attempt retried -- the side effect never started;
* the transcript's unanswered tool calls are answered from the ledger, so the
  provider history is valid before the first model call of the resumed drive.

A run whose process may still be alive is never killed here: cancel is an
explicit operator decision (see SessionRunnerService.cancel_run).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from loom.agent.transcript import (
    PendingCall,
    TranscriptEntry,
    TranscriptInvalid,
    TranscriptStore,
    pending_calls,
    reconcile,
)
from loom.core.hitl import pending_payload
from loom.events import EventBus
from loom.execution.ledger import RunLedger, RunOwnershipError, RunRecord
from loom.execution.models import (
    TERMINAL_RUN_STATES,
    ExecutionPlan,
    RunState,
    VerificationState,
)
from loom.execution.nextflow_runner import (
    LAUNCH_LOCK,
    LaunchState,
    clear_launch_record,
    inspect_launch,
)
from loom.execution.outputs import OutputVerification, verify_frozen, verify_outputs
from loom.execution.plan_store import PlanNotFound, PlanStore
from loom.execution.service import PlanService
from loom.store import SESSION_RUNTIMES, TERMINAL_STATUSES, SessionStore

logger = logging.getLogger(__name__)

__all__ = [
    "EXECUTION_LEASE_TTL_S",
    "INTERRUPTED_RUN",
    "MANUAL_REVIEW",
    "VERIFIED_WITHOUT_EXIT_CODE",
    "RecoveryHost",
    "RecoveryResult",
    "recover_session",
]

#: How long one execution lease lives without a heartbeat. The drive renews it,
#: so a dead process loses the lease and its runs become adoptable.
EXECUTION_LEASE_TTL_S = 300.0

#: HITL type of an open run whose process may still be alive: approve (only
#: after a confirmed death) or cancel (kill, then record it).
INTERRUPTED_RUN = "interrupted_run"
#: HITL type of a verified run whose exit code was lost: accept or cancel.
VERIFIED_WITHOUT_EXIT_CODE = "verified_without_exit_code"
#: The generic "a human must look" pause (also used for an unconfirmed owner).
MANUAL_REVIEW = "manual_review"

#: Statuses that are over: a terminal session is never re-driven. The set is
#: owned by the store (SessionStore.cancel_if_active reads the same one), so a
#: new terminal status cannot drift between the cancel paths and recovery.
_TERMINAL_STATUSES = TERMINAL_STATUSES

#: Launch-file names that prove a launch happened (or was attempted).
_LAUNCH_ARTIFACTS = ("trace.txt", ".nextflow.log", "runner.log")


class RecoveryHost(Protocol):
    """What recover_session needs from the session service.

    The service owns the session context (registry, work dirs, tool effects);
    recovery owns the state machine. Keeping the two apart is what lets these
    rules run against the real service without a drive.
    """

    store: SessionStore
    events: EventBus

    def recovery_plan_service(self, session_id: str) -> PlanService: ...

    def recovery_effects(self, session_id: str) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class RecoveryResult:
    """What recovery found, and whether the drive may proceed.

    resumed is the launch permission: False means the lease, a human decision or
    a terminal status owns the session, so the drive must stop. reason is a
    stable code. open_runs are the ledger rows still open afterwards.
    """

    resumed: bool
    reason: str
    open_runs: tuple[RunRecord, ...] = ()


@dataclass(frozen=True)
class _Decision:
    """One reconciled open run: what recovery did, and what it needs next."""

    kind: str  # "settled" | "retry" | "hitl" | "refused" | "skip"
    reason: str = ""
    content: Mapping[str, Any] = field(default_factory=dict)
    plan: ExecutionPlan | None = None


def recover_session(
    service: RecoveryHost,
    session_id: str,
    owner: str,
    boot_id: str,
    *,
    lease_ttl_s: float = EXECUTION_LEASE_TTL_S,
) -> RecoveryResult:
    """Claim the session, reconcile its open runs and report the drive decision.

    Args:
        service: The session service that owns the plan context and the events.
        session_id: The session to recover.
        owner: This process identity (the lease holder and RunRecord owner).
        boot_id: This process boot identity (adoption sees a restart as a
            different boot).
        lease_ttl_s: Lease lifetime; the drive renews it while it runs.

    Returns:
        A RecoveryResult; resumed is False when the drive must not run.

    Note:
        The execution lease is claimed here and is NOT released: the drive that
        follows owns it and must release it (SessionRunnerService does, in a
        finally). Releasing inside recovery would let a second process claim the
        session in the gap between reconciliation and the first model call.

    """
    store = service.store
    events = service.events
    session = store.get_session(session_id)
    if session is None:
        return RecoveryResult(False, "unknown_session")
    # 1. The lease is the exclusive right to drive. It is taken before any
    #    durable read or write, so a second process can never even look.
    if not store.claim_execution(session_id, owner, boot_id, lease_ttl_s):
        logger.info("session %s: execution lease held by another owner", session_id)
        return RecoveryResult(False, "lease_held")
    ledger = RunLedger(store, owner_instance_id=owner, boot_id=boot_id)
    transcript = TranscriptStore(store)
    # 2. A terminal session is settled first: it is never re-routed, never
    #    paused for a missing marker and never re-driven. Only a missing tool
    #    answer is reconciled, so its transcript stays a valid history.
    status = str(session.get("status") or "")
    if status in _TERMINAL_STATUSES:
        entries = transcript.load(session_id)
        invalid = _reconcile_transcript(
            service, session_id, entries, ledger, _deferred_calls(service.store, session_id)
        )
        if invalid is not None:
            events.publish(session_id, "error", {"code": TranscriptInvalid.code, "error": invalid})
        return RecoveryResult(False, "terminal", tuple(ledger.open_runs(session_id)))
    # 3. The persisted marker decides the path (spec 4.2). NULL fails closed:
    #    the service turns this reason into the runtime_unknown HITL pause.
    runtime = _runtime_of(session)
    if runtime is None:
        return RecoveryResult(False, "runtime_unknown")

    plans = PlanStore(store)
    entries = transcript.load(session_id)
    open_runs = ledger.open_runs(session_id)
    active = plans.active_for_session(session_id)
    work = bool(open_runs) or active is not None or bool(entries)
    if work:
        events.publish(
            session_id,
            "recovery_started",
            {
                "owner": owner,
                "boot_id": boot_id,
                "runtime": runtime,
                "open_runs": [record.run_id for record in open_runs],
            },
        )

    # 4. Adopt the open runs of the dead boot. The ledger refuses a fresh
    #    heartbeat: that owner may still be alive, so nothing is touched.
    if open_runs:
        try:
            adopted = ledger.adopt_stale_runs(session_id, owner, boot_id)
        except RunOwnershipError as exc:
            logger.warning("session %s: cannot adopt open runs: %s", session_id, exc)
            return _pause(
                service,
                events,
                session_id,
                kind=MANUAL_REVIEW,
                reason="stale_owner",
                content={
                    "reason": "run_interrupted",
                    "message": (
                        "не удалось подтвердить, что прошлый владелец мёртв;"
                        " отмените прогон или дождитесь его остановки"
                    ),
                    "detail": str(exc),
                    "runs": [_run_summary(record) for record in open_runs],
                },
                ledger=ledger,
                entries=entries,
            )
        if adopted:
            events.publish(
                session_id,
                "recovery_adopted",
                {"run_ids": [record.run_id for record in adopted], "owner": owner},
            )

    # 5. Reconcile every open run in the order it was written (spec 4.6). The
    #    first one that needs a human stops the pass: a later step of a lineage
    #    whose earlier step is unresolved must not be acted on.
    retry_plan: ExecutionPlan | None = None
    cache: dict[tuple[str, int], ExecutionPlan] = {}
    plan_service: PlanService | None = None

    def plan_service_for() -> PlanService:
        nonlocal plan_service
        if plan_service is None:
            plan_service = service.recovery_plan_service(session_id)
        return plan_service

    def relaunch(record: RunRecord, step: Any, *, resume: bool) -> Any:
        """Re-launch one stored attempt in place (the spec 4.6 same-attempt retry)."""
        return plan_service_for().relaunch_attempt(record, step, resume=resume)

    for record in ledger.open_runs(session_id):
        decision = _reconcile_run(ledger, plans, record, cache, relaunch)
        if decision.kind == "hitl":
            return _pause(
                service,
                events,
                session_id,
                kind=decision.reason,
                reason=decision.reason,
                content=decision.content,
                ledger=ledger,
                entries=entries,
            )
        if decision.kind == "retry":
            retry_plan = decision.plan
        # "settled", "refused" and "skip" need nothing further.

    # 6. A plan whose steps did not all reach a terminal record is re-driven
    #    from its stored revision: the same attempts, no recompile, no model.
    #    The decision is per STEP: a crash between two steps leaves a recorded
    #    prefix, and re-running only the recorded revision would silently drop
    #    the rest of the analysis.
    launch_plan = retry_plan
    tool_call_id: str | None = None
    if launch_plan is None and not ledger.open_runs(session_id):
        pending_plan = _pending_run_plan(entries)
        missing, recorded = _plan_state(active, ledger)
        # A plan that never started needs the durable run_plan intent; a plan
        # that already ran some steps is an interrupted execution either way.
        if missing and (recorded or pending_plan is not None):
            launch_plan = active
            # The RunRecord of the re-driven plan must carry the provider call
            # it answers, exactly like the crashed drive would have done.
            tool_call_id = pending_plan.call_id if pending_plan is not None else None
    if launch_plan is not None and runtime == "agent" and status in {"running", "pending"}:
        failure = _execute_plan(
            service,
            session_id,
            launch_plan,
            tool_call_id=tool_call_id,
            plan_service=plan_service,
        )
        if failure is not None:
            return _pause(
                service,
                events,
                session_id,
                kind=MANUAL_REVIEW,
                reason=failure,
                content={
                    "reason": failure,
                    "plan_id": launch_plan.plan_id,
                    "revision": launch_plan.revision,
                },
                ledger=ledger,
                entries=entries,
            )

    # 7. Answer the transcript from the ledger BEFORE any model call. The
    #    write-ahead record precedes the side effect, so a recorded call is
    #    reported and never executed again; an unknown write outcome fails
    #    closed instead of being guessed.
    invalid = _reconcile_transcript(
        service, session_id, entries, ledger, _deferred_calls(service.store, session_id)
    )
    if invalid is not None:
        events.publish(session_id, "error", {"code": TranscriptInvalid.code, "error": invalid})
        store.update_status(session_id, "failed")
        return RecoveryResult(False, "transcript_invalid", tuple(ledger.open_runs(session_id)))

    if work:
        events.publish(
            session_id,
            "recovery_resumed",
            {"runtime": runtime, "open_runs": [r.run_id for r in ledger.open_runs(session_id)]},
        )
    return RecoveryResult(True, "resumed", tuple(ledger.open_runs(session_id)))


# --- spec 4.6: one open run ----------------------------------------------------


def _reconcile_run(
    ledger: RunLedger,
    plans: PlanStore,
    record: RunRecord,
    cache: dict[tuple[str, int], ExecutionPlan],
    relaunch: Callable[..., Any],
) -> _Decision:
    """Settle one open RunRecord from its durable evidence (spec 4.6)."""
    plan = _stored_plan(plans, record, cache)
    if plan is None:
        return _Decision("hitl", MANUAL_REVIEW, {"reason": "plan_missing", **_run_summary(record)})
    step = next((item for item in plan.steps if item.id == record.step_id), None)
    if step is None:
        return _Decision("hitl", MANUAL_REVIEW, {"reason": "plan_mismatch", **_run_summary(record)})
    work_dir = Path(record.work_dir)
    launch = inspect_launch(work_dir)
    summary = _current_summary(record, work_dir)

    if record.state is RunState.VERIFIED_WITHOUT_EXIT_CODE:
        # Verified outputs, lost exit code: never success, never done.
        return _Decision("hitl", VERIFIED_WITHOUT_EXIT_CODE, summary)
    if record.state is RunState.INTERRUPTED:
        if _is_refusal(record):
            # 6c: a refused session (changed input) leaves a CANCELLED/session_aborted
            # record. It was refused before launch, not cancelled by an operator.
            return _Decision("refused", "refused_before_launch", summary)
        # An interrupted run is never relaunched without an explicit decision.
        return _Decision("hitl", INTERRUPTED_RUN, summary)
    if record.state is RunState.PRELAUNCH:
        if record.pid is not None or record.launch_lock or launch.present:
            return _Decision("hitl", INTERRUPTED_RUN, summary)
        if (work_dir / LAUNCH_LOCK).exists() or _has_artifacts(step, work_dir):
            # The Popen window or a leftover artifact: never a stale success.
            return _Decision("hitl", INTERRUPTED_RUN, summary)
        return _Decision("retry", "prelaunch_retry", summary, plan)
    if record.state is RunState.RUNNING:
        return _reconcile_running(ledger, record, step, work_dir, launch, relaunch)
    return _Decision("skip", "not_open", summary)


def _reconcile_running(
    ledger: RunLedger,
    record: RunRecord,
    step: Any,
    work_dir: Path,
    launch: LaunchState,
    relaunch: Callable[..., Any],
) -> _Decision:
    """Settle a RUNNING record whose process either finished or may be alive."""
    summary = _current_summary(record, work_dir)
    if launch.liveness == "live" or (launch.present and not launch.parseable):
        return _Decision("hitl", INTERRUPTED_RUN, summary)
    if launch.liveness == "unknown":
        # A recorded intent without a pid (the Popen window), or an alive but
        # unattributable process: never a duplicate, never a cleanup.
        return _Decision("hitl", INTERRUPTED_RUN, summary)
    if (work_dir / LAUNCH_LOCK).exists() and not launch.present:
        return _Decision("hitl", INTERRUPTED_RUN, summary)

    exit_code = record.exit_code
    # A kill between freeze_outputs and finish leaves the hashes frozen while
    # the record is still running (spec 4.6 "outputs are ready"): the frozen
    # hashes stay authoritative, so they are compared, never re-frozen.
    verification = (
        verify_frozen(step, work_dir, record.outputs or {})
        if record.output_hashes_frozen
        else verify_outputs(step, work_dir)
    )
    if record.output_hashes_frozen and not verification.ok:
        # The frozen digest is the durable record of this attempt and the disk no
        # longer matches it. A resume cannot repair a one-shot freeze (freeze
        # is refused once hashes are frozen), so finishing SUCCEEDED after a
        # relaunch would record the OLD digest next to the NEW bytes. The
        # evidence is invalidated (audited) and the attempt settled failed; the
        # lineage projection then fails closed on the invalid record.
        ledger.mark_verification(
            record.run_id,
            VerificationState.INVALID,
            actor="recovery",
        )
        ledger.finish(
            record.run_id,
            RunState.FAILED,
            result={
                "error_code": "output_changed",
                "error": verification.error or "the frozen outputs no longer verify",
            },
        )
        return _Decision("settled", "frozen_outputs_changed")
    if exit_code == 0 and verification.ok:
        # The exit code is durable evidence of a successful process: freeze and
        # finish without relaunching anything.
        _settle_succeeded(ledger, record, verification)
        return _Decision("settled", "finished_exit_zero")
    if exit_code not in (None, 0):
        # A known non-zero exit code is a failed attempt: the process finished.
        ledger.finish(
            record.run_id,
            RunState.FAILED,
            exit_code=exit_code,
            result={"error_code": "runner_failed", "error": f"nextflow exited with {exit_code}"},
        )
        return _Decision("settled", "finished_exit_nonzero")
    if verification.ok:
        # Outputs verify but the exit code was lost: never success, never done.
        _settle_verified_without_exit_code(ledger, record, verification)
        return _Decision("hitl", VERIFIED_WITHOUT_EXIT_CODE, summary)
    if record.pid is None and not launch.present:
        # Spec 4.6: running without a pid and without a lock is a safe retry of
        # the same attempt ONLY when the work dir has no trace of a launch or an
        # output. Anything else could be a stale result, so a human decides.
        if _has_artifacts(step, work_dir):
            return _Decision("hitl", INTERRUPTED_RUN, summary)
        return _relaunch(relaunch, ledger, record, step, work_dir, resume=False)
    if exit_code == 0:
        # Spec 4.6: a finished process with a durable exit code whose outputs do
        # not verify is resumed in the SAME attempt (Nextflow -resume). A new
        # attempt would re-run work the cache can reuse and would break the
        # write-ahead lineage.
        return _relaunch(relaunch, ledger, record, step, work_dir, resume=True)
    # No exit code and no verifiable outputs: the outcome is unknown.
    return _Decision("hitl", INTERRUPTED_RUN, summary)


def _relaunch(
    relaunch: Callable[..., Any],
    ledger: RunLedger,
    record: RunRecord,
    step: Any,
    work_dir: Path,
    *,
    resume: bool,
) -> _Decision:
    """Re-launch one stored attempt in place and settle it from the new evidence.

    The caller has already proven the process is gone: the old launch record is
    cleared before the new intent (the runner writes it), so a stale record can
    never refuse the attempt. The work dir, the run id and the inputs are the
    ones the write-ahead record captured: the same attempt, not a second one.
    """
    if resume and not clear_launch_record(work_dir):
        # The record changed under us (a recycled pid, a corrupt write): never
        # resume over a process that is not confirmed dead.
        return _Decision("hitl", INTERRUPTED_RUN, _current_summary(record, work_dir))
    try:
        execution = relaunch(record, step, resume=resume)
    except Exception as exc:  # a launch failure is an interrupted attempt
        logger.warning(
            "session %s: cannot %s run %s: %s",
            record.session_id,
            "resume" if resume else "retry",
            record.run_id,
            exc,
        )
        return _Decision(
            "hitl",
            INTERRUPTED_RUN,
            {**_current_summary(record, work_dir), "error": str(exc)},
        )
    return _settle_attempt(ledger, record, step, work_dir, execution)


def _settle_attempt(
    ledger: RunLedger,
    record: RunRecord,
    step: Any,
    work_dir: Path,
    execution: Any,
) -> _Decision:
    """Settle a re-launched attempt from its evidence, never from its claim."""
    summary = _current_summary(record, work_dir)
    if execution.state is RunState.CANCELLED:
        ledger.finish(record.run_id, RunState.CANCELLED, exit_code=execution.exit_code)
        return _Decision("settled", "relaunch_cancelled")
    if execution.state is RunState.FAILED:
        ledger.finish(
            record.run_id,
            RunState.FAILED,
            exit_code=execution.exit_code,
            result={"error_code": execution.error_code, "error": execution.error},
        )
        return _Decision("settled", "relaunch_failed")
    if execution.state is not RunState.SUCCEEDED:
        # The attempt did not report success: the outcome is unknown.
        return _Decision("hitl", INTERRUPTED_RUN, summary)
    verification = verify_outputs(step, work_dir)
    if not verification.ok:
        # Still unverifiable after the same-attempt retry: a human decides.
        return _Decision("hitl", INTERRUPTED_RUN, summary)
    if execution.exit_code is None:
        _settle_verified_without_exit_code(ledger, record, verification)
        return _Decision("hitl", VERIFIED_WITHOUT_EXIT_CODE, summary)
    if execution.exit_code != 0:
        ledger.finish(
            record.run_id,
            RunState.FAILED,
            exit_code=execution.exit_code,
            result={"error_code": "runner_failed", "error": "the resumed attempt failed"},
        )
        return _Decision("settled", "relaunch_failed")
    _settle_succeeded(ledger, record, verification)
    return _Decision("settled", "relaunched")


def _freeze_and_verify(
    ledger: RunLedger, record: RunRecord, verification: OutputVerification
) -> None:
    """Freeze the output hashes once and mark the outputs verified.

    freeze_outputs is a one-shot transition: the executor freezes the hashes in
    one transaction and finishes the record in another, so a crash in between
    leaves a RUNNING record whose hashes are already frozen. Re-freezing raises
    RunStateError and would fail the whole recovery, so the freeze is skipped
    when the hashes are durable. mark_verification is idempotent.
    """
    if not record.output_hashes_frozen:
        ledger.freeze_outputs(record.run_id, verification.hashes)
    ledger.mark_verification(record.run_id, VerificationState.VERIFIED)


def _settle_succeeded(
    ledger: RunLedger, record: RunRecord, verification: OutputVerification
) -> None:
    """Freeze, verify and finish a run whose exit code 0 and outputs are proven."""
    _freeze_and_verify(ledger, record, verification)
    ledger.finish(
        record.run_id,
        RunState.SUCCEEDED,
        exit_code=0,
        result={"artifacts": list(verification.artifacts)},
    )


def _settle_verified_without_exit_code(
    ledger: RunLedger, record: RunRecord, verification: OutputVerification
) -> None:
    """Freeze and verify the outputs of a run whose exit code was lost."""
    _freeze_and_verify(ledger, record, verification)
    ledger.finish(record.run_id, RunState.VERIFIED_WITHOUT_EXIT_CODE)


def _stored_plan(
    plans: PlanStore, record: RunRecord, cache: dict[tuple[str, int], ExecutionPlan]
) -> ExecutionPlan | None:
    """The stored revision of one record, or None when it is gone."""
    key = (record.plan_id, record.revision)
    plan = cache.get(key)
    if plan is not None:
        return plan
    try:
        plan = plans.load(*key)
    except PlanNotFound:
        return None
    cache[key] = plan
    return plan


def _has_artifacts(step: Any, work_dir: Path) -> bool:
    """True when the attempt work dir shows any trace of a launch or an output."""
    for name in _LAUNCH_ARTIFACTS:
        if (work_dir / name).exists():
            return True
    for contract in step.outputs:
        try:
            if contract.resolve_matches(work_dir):
                return True
        except (OSError, RuntimeError, ValueError):
            return True
    return False


def _is_refusal(record: RunRecord) -> bool:
    """True for the 6c refusal record (a session aborted before its launch)."""
    detail = record.result if isinstance(record.result, Mapping) else {}
    return str(detail.get("error_code") or "") == "session_aborted"


def _current_summary(record: RunRecord, work_dir: Path) -> dict[str, Any]:
    """The run summary with the launch record as it is right now."""
    return _run_summary(record, _liveness_label(inspect_launch(work_dir), work_dir))


def _liveness_label(launch: LaunchState, work_dir: Path) -> str:
    """The operator-facing liveness: a lock without an intent is its own state."""
    if not launch.present and (work_dir / LAUNCH_LOCK).exists():
        return "lock_only"
    return launch.liveness


def _run_summary(record: RunRecord, liveness: str | None = None) -> dict[str, Any]:
    """The durable facts a human needs to decide about one open run."""
    payload: dict[str, Any] = {
        "run_id": record.run_id,
        "plan_id": record.plan_id,
        "revision": record.revision,
        "step_id": record.step_id,
        "attempt": record.attempt,
        "state": record.state.value,
        "verification": record.verification_state.value,
        "work_dir": record.work_dir,
        "pid": record.pid,
        "exit_code": record.exit_code,
        "options": ["approve", "cancel"],
    }
    if liveness is not None:
        payload["liveness"] = liveness
    return payload


# --- re-driving a saved plan ---------------------------------------------------


def _plan_state(active: ExecutionPlan | None, ledger: RunLedger) -> tuple[list[str], bool]:
    """(steps of the active revision without a terminal record, any record).

    The executor writes each step's RunRecord right before that step, so a plan
    is executed step by step: a crash between two steps leaves a fully recorded
    prefix. Asking "does the revision have any record" would read that prefix as
    a finished plan and silently drop the remaining steps, so the decision is
    per step. A step is done only when its LATEST record is terminal; a record
    that is still open is handled by the reconciliation pass, not here.
    """
    if active is None:
        return [], False
    latest: dict[str, RunRecord] = {}
    recorded = False
    for record in ledger.runs_for_session(active.session_id):
        if (record.plan_id, record.revision) != (active.plan_id, active.revision):
            continue
        recorded = True
        latest[record.step_id] = record
    missing = [
        step.id
        for step in active.steps
        if step.id not in latest or latest[step.id].state not in TERMINAL_RUN_STATES
    ]
    return missing, recorded


def _pending_run_plan(entries: Sequence[TranscriptEntry]) -> PendingCall | None:
    """The unanswered run_plan call a crashed drive left behind, if any."""
    try:
        return next((call for call in pending_calls(entries) if call.name == "run_plan"), None)
    except TranscriptInvalid:
        return None


def _execute_plan(
    service: RecoveryHost,
    session_id: str,
    plan: ExecutionPlan,
    *,
    tool_call_id: str | None = None,
    plan_service: PlanService | None = None,
) -> str | None:
    """Re-drive one stored revision; return a failure reason or None.

    No compile and no model: the plan is the stored one, the executor reuses
    every terminal record and launches only an attempt that never ran.
    """
    execution_service = plan_service or service.recovery_plan_service(session_id)
    try:
        execution_service.execute(plan, allow_superseded=True, tool_call_id=tool_call_id)
    except Exception as exc:  # a stored plan that cannot run is a human decision
        logger.warning("session %s: stored plan %s cannot run: %s", session_id, plan.plan_id, exc)
        service.events.publish(
            session_id,
            "error",
            {"code": "plan_unusable", "error": str(exc)},
        )
        return "plan_unusable"
    return None


# --- transcript reconciliation -------------------------------------------------


def _deferred_calls(store: Any, session_id: str) -> frozenset[str]:
    """Calls whose answer waits for an operator decision.

    Two kinds are intentionally unanswered: an effect approval (the resumed
    drive executes the approved call once) and an ask_user question (the resumed
    drive appends the operator's answer). Recovery must not reconcile either
    from the ledger, which would report "not executed" and lose the gate.
    """
    deferred: set[str] = set()
    for fact_kind, pending_type in (
        ("effect_approval", "effect_approval"),
        ("agent_answer", "agent_question"),
    ):
        payload = store.get_fact(session_id, fact_kind)
        if payload is None:
            # Before the operator decides, the gate is the pending row; after
            # the decision the row is cleared and the fact carries the call id.
            pending = store.get_pending(session_id)
            if not pending or str(pending.get("type")) != pending_type:
                continue
            try:
                payload = json.loads(str(pending.get("content") or "{}"))
            except json.JSONDecodeError:
                continue
        if not isinstance(payload, dict) or payload.get("resolved"):
            continue
        call_id = payload.get("call_id")
        if isinstance(call_id, str) and call_id:
            deferred.add(call_id)
    return frozenset(deferred)


def _reconcile_transcript(
    service: RecoveryHost,
    session_id: str,
    entries: Sequence[TranscriptEntry],
    ledger: RunLedger,
    deferred: frozenset[str] = frozenset(),
) -> str | None:
    """Answer the transcript's unanswered calls from the ledger.

    Returns the failure message of a corrupt history (the session must not call
    the model then), or None when the history is valid.
    """
    try:
        pending = pending_calls(entries)
    except TranscriptInvalid as exc:
        return str(exc)
    if not pending:
        return None
    if any(call.call_id in deferred for call in pending):
        # The operator has not decided yet: leave the call unanswered.
        return None
    try:
        answers = reconcile(
            entries,
            effects=service.recovery_effects(session_id),
            records_for=lambda call_id: [
                record
                for record in ledger.runs_for_session(session_id)
                if record.tool_call_id == call_id
            ],
        )
    except TranscriptInvalid as exc:
        return str(exc)
    if answers:
        TranscriptStore(service.store).append_many(session_id, answers)
    return None


# --- helpers -------------------------------------------------------------------


def _pause(
    service: RecoveryHost,
    events: EventBus,
    session_id: str,
    *,
    kind: str,
    reason: str,
    content: Mapping[str, Any],
    ledger: RunLedger,
    entries: Sequence[TranscriptEntry],
) -> RecoveryResult:
    """Answer the transcript, then pause on the explicit HITL decision.

    kind is the pending type a human decides on; reason is the recovery result
    code (they differ for the generic manual_review pause). The provider history
    is reconciled before the pause, not only before a model call: the operator
    (and the UI) read the transcript, and the resumed drive must never start from
    an unanswered call. A corrupt history is reported too, but it does not replace
    the run decision the human has to make.
    """
    invalid = _reconcile_transcript(
        service, session_id, entries, ledger, _deferred_calls(service.store, session_id)
    )
    if invalid is not None:
        events.publish(session_id, "error", {"code": TranscriptInvalid.code, "error": invalid})
    payload = dict(content)
    _hitl(service, session_id, kind, payload)
    events.publish(session_id, "recovery_hitl", {"type": kind, "reason": reason, **payload})
    return RecoveryResult(False, reason, tuple(ledger.open_runs(session_id)))


def _hitl(service: RecoveryHost, session_id: str, kind: str, content: Mapping[str, Any]) -> None:
    """Pause the session on one explicit HITL decision."""
    payload = dict(content)
    service.store.set_pending(session_id, kind, json.dumps(payload, ensure_ascii=False))
    service.store.update_status(session_id, "waiting_hitl")
    service.events.publish(session_id, "hitl_pending", pending_payload(kind, payload))
    logger.info("session %s: recovery paused for %s", session_id, kind)


def _runtime_of(session: Mapping[str, Any]) -> str | None:
    """The persisted runtime marker, or None when it was never declared."""
    value = str(session.get("runtime") or "").strip().lower()
    return value if value in SESSION_RUNTIMES else None
