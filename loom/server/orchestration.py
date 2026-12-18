"""Orchestration: threads, leases, the HITL control plane and session lifecycle.

Part of the SessionRunnerService split: this mixin owns one concern and
reaches the rest through the _RunnerBase seam.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import threading
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from loom.agent.goals import drive_message, take_round
from loom.agent.jobs import JobRecord, notify_job_done
from loom.agent.loop import LoopState
from loom.agent.transcript import (
    USER,
    TranscriptEntry,
    TranscriptStore,
    rewind_keep_seq,
)
from loom.core.hitl import pending_payload
from loom.execution.ledger import RunLedger, RunRecord
from loom.execution.models import (
    OPEN_RUN_STATES,
    TERMINAL_RUN_STATES,
    RunState,
    VerificationState,
)
from loom.execution.nextflow_runner import (
    cancel_live_run,
    cancel_work_dir,
    clear_launch_record,
    inspect_launch,
)
from loom.execution.recovery import (
    EXECUTION_LEASE_TTL_S,
    INTERRUPTED_RUN,
    VERIFIED_WITHOUT_EXIT_CODE,
    RecoveryResult,
    recover_session,
)
from loom.explore.models import POLICY_VERSION, Decision, DecisionAction
from loom.intake.snapshot import DatasetSnapshot, check_snapshot
from loom.provenance.agent_facts import build_agent_facts
from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec, PipelineSpec
from loom.server.runner_common import (
    _MODE_REJECT,
    _MODE_RESUME,
    _MODE_START,
    _REWIND_STOP_S,
    STEERABLE_STATUSES,
    SessionAbort,
    SnapshotChanged,
    _ExecutionLeaseKeeper,
    _grant_scope,
    _job_wake_message,
    _RunnerBase,
    _runtime_of,
    logger,
)
from loom.store.store import TERMINAL_STATUSES

#: The gates an unanswered timeout may close. Only these two have a rejection
#: the model can work around -- a denied effect, a declined question. Every
#: other gate records a durable fact a human must settle (an interrupted run, a
#: lost exit code, a QC verdict, an admission decision), so expiring one would
#: silently discard the very fact the platform has to keep.
EXPIRABLE_HITL_TYPES = frozenset({"effect_approval", "agent_question"})

#: The comment recorded when the platform closes an expired gate. It reaches the
#: model as the denial of the tool call and the operator as the audit detail.
APPROVAL_TIMEOUT_COMMENT = "истёк таймаут ожидания оператора"


def _stamp_epoch(raw: object) -> float | None:
    """Epoch seconds of a stored ISO-8601 timestamp; None when unreadable.

    An unreadable timestamp answers None, and a gate whose age cannot be proven
    is left for the operator: the sweep never guesses.
    """
    if not isinstance(raw, str) or not raw:
        return None
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp.timestamp()


class OrchestrationMixin(_RunnerBase):
    """See the module docstring."""

    @property
    def drive_workers(self) -> int:
        """Workers the drive pool runs with (compute concurrency + dialog headroom)."""
        return int(self._executor._max_workers)

    # -- public API ------------------------------------------------------------

    def start_session(self, session_id: str, analysis: AnalysisSpec | None = None) -> None:
        """Launch the session's drive for a freshly submitted task.

        ``analysis=None`` resolves the spec from the store (T11.6: a
        text-only session runs the agent loop, WP1).

        The queue worker already flipped the status to ``running`` in
        :meth:`SessionStore.dequeue` (atomic claim), so the status write here
        is skipped when that transition already happened: direct callers
        (batch/tests) still get ``pending → running``, while the worker path
        is idempotent — no duplicate transition, no duplicate event.

        Raises:
            ValueError: The pipeline/reference is not in the registries, or
                the analysis has no explicit pipeline while the session has
                no ``task_text`` for the selector (WP1).

        """
        with self._session_lock(session_id):
            self._load_context(session_id, analysis)  # fail fast before going async
            session = self.store.get_session(session_id)
            if session is None:
                raise ValueError(f"unknown session: {session_id}")
            status = session["status"]
            if status == "pending":
                self.store.update_status(session_id, "running")
            elif status != "running":
                # A concurrent cancel (or any terminal transition) won the
                # race: never resurrect cancelled/done/failed — and never
                # start a paused session — from a stale dispatch.
                raise ValueError(
                    f"cannot start session {session_id}: status is {status!r},"
                    " expected 'pending' or 'running'"
                )
            self._submit(session_id, _MODE_START)

    def approve(self, session_id: str, type: str, content: dict | None = None) -> None:
        """Resume a paused session (approve semantics, §4).

        The whole check → clear → update_status → _submit sequence is atomic
        per session (T5.2): a second concurrent approve sees the session no
        longer in ``waiting_hitl`` and fails.

        Raises:
            ValueError: The session is not in ``waiting_hitl``, nothing is
                pending, or the pending type does not match.

        """
        with self._session_lock(session_id):
            self._require_waiting_hitl(session_id)
            pending = self._check_pending(session_id, type)
            if type == INTERRUPTED_RUN:
                # The explicit approve route of an interrupted run: only after
                # the durable launch record confirms the process is dead.
                self._approve_interrupted_run(session_id, pending, content)
                return
            if type == VERIFIED_WITHOUT_EXIT_CODE:
                # The explicit accept route: terminal, actor recorded, warning
                # instead of success (the exit code is unknown).
                self._accept_unverified_exit(session_id, pending, content)
                return
            if type == "effect_approval" and pending is not None:
                # The operator's decision is a durable fact; the resumed drive
                # executes (or refuses) the still-unanswered tool call once.
                try:
                    stored = json.loads(pending.get("content") or "{}")
                except json.JSONDecodeError:
                    stored = {}
                stored["decision"] = "approve"
                self.store.set_fact(session_id, "effect_approval", stored)
                if (content or {}).get("grant") == "session":
                    grants = dict(self.store.get_fact(session_id, "approval_grants") or {})
                    scope = _grant_scope(
                        str(stored.get("tool") or ""),
                        stored.get("arguments") or {},
                    )
                    grants[scope] = {"tool": stored.get("tool"), "scope": scope}
                    self.store.set_fact(session_id, "approval_grants", grants)
            if type == "agent_question" and pending is not None:
                # The answer is a durable fact; the resumed drive appends it as
                # the tool answer of the still-open ask_user call.
                try:
                    stored = json.loads(pending.get("content") or "{}")
                except json.JSONDecodeError:
                    stored = {}
                answers = (content or {}).get("answers")
                self.store.set_fact(
                    session_id,
                    "agent_answer",
                    {
                        "call_id": stored.get("call_id"),
                        "questions": stored.get("questions") or [],
                        "answers": answers if isinstance(answers, dict) else {},
                    },
                )
            self._resolve_gate(session_id, "approve")
            # Durable claim (B4/B5): a cancel or a second concurrent approve
            # may have moved the row since _require_waiting_hitl read it. Only
            # the CAS winner is allowed to start a drive.
            if not self.store.transition_status(session_id, "running", expected="waiting_hitl"):
                raise ValueError(
                    f"session {session_id} is no longer waiting_hitl: the gate was"
                    " already resolved or the session was cancelled"
                )
            payload = dict(content or {})
            # The deterministic driver records which gate the operator approved
            # in its own durable state; the agent loop ignores the marker.
            payload["_approved_type"] = type
            if type == "qc_gate":
                # Human override: the QC gate is acknowledged, the main run
                # proceeds even when the QC verdict was warn/fail.
                payload["qc_approved"] = True
            # Pauses that happen before a drive starts (admission, an agent
            # step) re-enter the start path, which is idempotent: facts already
            # recorded are not recomputed.
            pre_drive = {
                "admission",
                "agent_step",
                "effect_approval",
                "agent_question",
            }
            mode = _MODE_START if type in pre_drive else _MODE_RESUME
            self._submit(session_id, mode, approve_content=payload)

    def continue_session(self, session_id: str, text: str, *, operator: bool = True) -> None:
        """Append a user turn to a finished agent session and drive it again.

        The durable transcript is the conversation: a follow-up is one USER row,
        not a new session. The per-turn counters restart, so a new turn gets a
        fresh step/USD budget and wall clock; the costs table still accumulates
        the session total and the plan root stays with the session. Only an agent
        session can continue; a planned session is driven by its manifest, not chat.
        """
        with self._session_lock(session_id):
            session = self.store.get_session(session_id)
            if session is None:
                raise ValueError(f"unknown session: {session_id}")
            if self._planned_session(session):
                raise ValueError("a planned session is driven by its manifest, not a conversation")
            status = str(session.get("status") or "")
            if status not in {"done", "failed", "refused", "cancelled"}:
                raise ValueError(
                    f"session {session_id} is {status!r}: wait for it to finish before a follow-up"
                )
            message = text.strip()
            if not message:
                raise ValueError("the follow-up message is empty")
            transcript = TranscriptStore(self.store)
            seq = transcript.append(session_id, TranscriptEntry(role=USER, content=message))
            stored = self.store.get_fact(session_id, "agent_state") or {}
            state = LoopState.from_payload(stored.get("state"))
            state.steps = 0
            state.spent_usd = 0.0
            state.tool_calls = 0
            state.previous_hash = None
            state.repeats = 0
            state.idle = 0
            # A follow-up grants a fresh wall budget; unlimited (0) means no
            # deadline, exactly like the start path.
            state.absolute_deadline_epoch = (
                time.time() + self.config.agent_max_minutes * 60
                if self.config.agent_max_minutes > 0
                else None
            )
            payload: dict[str, Any] = {
                "paused": False,
                "state": dataclasses.asdict(state),
                "transcript_seq": seq,
            }
            if stored.get("plan") is not None:
                payload["plan"] = stored["plan"]
            # The disk counter is per session, not per turn: a follow-up or a
            # rewind must not hand the session a fresh download allowance.
            if stored.get("disk") is not None:
                payload["disk"] = stored["disk"]
            self.store.set_fact(session_id, "agent_state", payload)
            # A follow-up is a NEW turn on a finished session, not a transition
            # of the old lifecycle: update_status keeps terminal statuses sticky
            # (B1/B6), so the restart goes through the explicit CAS instead.
            restarted = self.store.restart_status(session_id)
            if restarted != "running":
                raise ValueError(f"session {session_id} is {restarted!r}: it cannot be restarted")
            self._cancelled.discard(session_id)
            # Publish BEFORE the drive starts: a fast drive can publish `done`
            # in the same instant, and the client stops its stream on `done`.
            # A user turn published after it would be invisible until reload.
            # Internal continuations (goal rounds, job wakes) are not operator
            # messages and must not render as one.
            if operator:
                self.events.publish(
                    session_id, "user_message", {"text": message, "source": "operator"}
                )
            self._submit(session_id, _MODE_RESUME)

    #: How long a tools.* call waits for a human. Deliberately below the default
    #: run_python timeout (120 s): an answer that arrives after the sandbox is
    #: gone must not run the effect with nobody waiting for it.
    _PTC_WAIT_TIMEOUT_S = 100.0

    def _resolve_gate(self, session_id: str, decision: str) -> None:
        """Clear the pending gate and tell every client the badge changed.

        The inbox stream carries the APPEARANCE of a gate (hitl_pending);
        without this, a second tab keeps showing "waiting for me" until the
        session reaches done/error or the fallback poll fires.
        """
        # The row is taken in one transaction: the event announces exactly the
        # gate this call removed, never one a concurrent writer just created.
        pending = self.store.take_pending(session_id)
        # Rewind/cancel also call this helper when nothing was pending; an
        # empty hitl_resolved would be journal noise, not a decision.
        if pending is not None:
            self.events.publish(session_id, "hitl_resolved", {"decision": decision})

    def reject(self, session_id: str, type: str, comment: str) -> None:
        """Reject the pending step: comment → HumanMessage → previous stage (§4).

        Atomic per session (T5.2), like :meth:`approve`.

        Raises:
            ValueError: The session is not in ``waiting_hitl``, nothing is
                pending, or the pending type does not match.

        """
        with self._session_lock(session_id):
            self._require_waiting_hitl(session_id)
            pending = self._check_pending(session_id, type)
            if type in {INTERRUPTED_RUN, VERIFIED_WITHOUT_EXIT_CODE}:
                # The cancel route of an open-run HITL: kill (only when the
                # durable record attributes it), clear the lock, record it.
                self._cancel_hitl_run(session_id, pending, comment)
                return
            if type == "effect_approval" and pending is not None:
                # A refused effect is not a session refusal: the model sees the
                # denial and may choose another action.
                try:
                    stored = json.loads(pending.get("content") or "{}")
                except json.JSONDecodeError:
                    stored = {}
                stored.update({"decision": "reject", "comment": comment})
                self.store.set_fact(session_id, "effect_approval", stored)
                self._resolve_gate(session_id, "reject")
                # Symmetric with approve (B4/B5): only the CAS winner drives;
                # a cancel landing while the gate was being resolved must not
                # leave a phantom drive on a cancelled session.
                if not self.store.transition_status(session_id, "running", expected="waiting_hitl"):
                    return
                self._submit(session_id, _MODE_START)
                return
            if type == "agent_question" and pending is not None:
                # Declining a question is not declining the session: the model
                # continues with explicit assumptions instead of stalling.
                try:
                    stored = json.loads(pending.get("content") or "{}")
                except json.JSONDecodeError:
                    stored = {}
                self.store.set_fact(
                    session_id,
                    "agent_answer",
                    {
                        "call_id": stored.get("call_id"),
                        "questions": stored.get("questions") or [],
                        "declined": True,
                        "comment": comment,
                    },
                )
                self._resolve_gate(session_id, "reject")
                if not self.store.transition_status(session_id, "running", expected="waiting_hitl"):
                    return
                self._submit(session_id, _MODE_START)
                return
            self._resolve_gate(session_id, "reject")
            if type == "agent_step":
                # A pre-drive pause has no plan to resume: rejecting it is a
                # refusal, not a trip through a removed runtime.
                self._refuse(
                    session_id,
                    Decision(
                        gate="admission",
                        action=DecisionAction.REFUSE,
                        reasons=[f"rejected by the operator: {comment or 'no reason given'}"],
                        options=["submit a new session"],
                        policy=POLICY_VERSION,
                        blocked_on="rejected_by_human",
                    ),
                )
                return
            if not self.store.transition_status(session_id, "running", expected="waiting_hitl"):
                return
            self._submit(session_id, _MODE_REJECT, reject_comment=comment)

    def expire_stale_pending(self, now: float | None = None) -> list[tuple[str, str]]:
        """Reject every operator gate left unanswered past the timeout.

        A gate nobody answers used to park a session in ``waiting_hitl``
        forever: the drive never resumed and the operator never learned that the
        question had died. The sweep closes such a gate through the normal
        reject path, so the drive resumes with a denial (an effect approval) or
        a decline (an agent question) -- never with a silent stop -- and it
        publishes a visible ``warning`` event (code ``approval_timeout``) plus
        an audit row.

        Only :data:`EXPIRABLE_HITL_TYPES` expire; a recovery gate stays until a
        human settles it. ``config.agent_approval_timeout_minutes == 0``
        disables the sweep.

        Args:
            now: Epoch seconds to measure a gate's age against; ``None`` reads
                the clock. Tests pass an explicit value instead of sleeping.

        Returns:
            The ``(session_id, type)`` pairs this call closed.

        Best-effort per session: a store failure on one session is logged and the
        sweep continues, so one broken row never pins every other gate.

        """
        timeout_minutes = int(self.config.agent_approval_timeout_minutes)
        if timeout_minutes <= 0:
            return []
        deadline = (time.time() if now is None else now) - timeout_minutes * 60
        expired: list[tuple[str, str]] = []
        for session in self.store.list_sessions(status="waiting_hitl"):
            session_id = str(session.get("session_id") or "")
            if not session_id:
                continue
            try:
                kind = self._stale_gate(session_id, deadline)
                if kind is None:
                    continue
                self.reject(session_id, kind, APPROVAL_TIMEOUT_COMMENT)
                expired.append((session_id, kind))
                self._announce_approval_timeout(session_id, kind, timeout_minutes)
            except Exception:
                logger.exception(
                    "session %s: could not expire the stale HITL gate -- continuing", session_id
                )
        return expired

    # -- flow control (spec section 1.2: pause / steer / rewind) ------------------

    def pause_session(self, session_id: str) -> str:
        """Pause the drive at the next step boundary (spec §1.2).

        The loop keeps its LoopState and the durable transcript: a resume
        continues the same drive with the same counters. The request is a flag
        the running loop honors before its next model call.

        Returns:
            "pausing" while the drive is still draining, "paused" otherwise.

        Raises:
            ValueError: Unknown session, not an agent session, not running, or
                driven by another process (there is no local future to stop).

        """
        with self._session_lock(session_id):
            session = self.store.get_session(session_id)
            if session is None:
                raise ValueError(f"unknown session: {session_id}")
            if self._planned_session(session):
                raise ValueError("a planned session cannot be paused mid-plan")
            status = str(session.get("status") or "")
            if status == "paused":
                return "paused"
            if status != "running":
                raise ValueError(f"session {session_id} is {status!r}, expected 'running'")
            future = self._futures.get(session_id)
            if future is None:
                # A running row with no local drive belongs to another process
                # (or died with one): flipping its status here would race the
                # real drive. Refuse, exactly like the rewind control does.
                raise ValueError(
                    f"session {session_id} is driven by another process: stop it first"
                )
            if not future.done():
                self._pause_requested.add(session_id)
                # The drive may have crossed its boundary while the flag was
                # set: re-read the durable status so the answer reflects it.
                status = str((self.store.get_session(session_id) or {}).get("status") or "")
                if status == "paused":
                    return "paused"
                if status != "running":
                    self._pause_requested.discard(session_id)
                    raise ValueError(f"session {session_id} is {status!r}, expected 'running'")
                return "pausing"
            # The local drive already ended: the session is at a boundary and
            # flips at once.
            if str((self.store.get_session(session_id) or {}).get("status")) == "running":
                self.store.update_status(session_id, "paused")
            return "paused"

    def resume_session(self, session_id: str) -> None:
        """Continue a paused drive from its kept LoopState (spec §1.2).

        The same mechanics as a manual-mode resume: the stored state restores
        the counters and the transcript cursor, and the drive runs on.

        Raises:
            ValueError: Unknown session, or not paused.

        """
        with self._session_lock(session_id):
            session = self.store.get_session(session_id)
            if session is None:
                raise ValueError(f"unknown session: {session_id}")
            status = str(session.get("status") or "")
            if status != "paused":
                raise ValueError(f"session {session_id} is {status!r}, expected 'paused'")
            self._pause_requested.discard(session_id)
            self.store.update_status(session_id, "running")
            self._submit(session_id, _MODE_RESUME)

    def queue_message(self, session_id: str, text: str) -> None:
        """Queue an operator message for the next step boundary (spec §1.2).

        The loop drains the queue before its next model call and appends each
        message as a user turn in the durable transcript, so the correction is
        part of the provider history and the turns stay paired.

        Raises:
            ValueError: Unknown/empty message, or the session cannot take one.

        """
        message = text.strip()
        if not message:
            raise ValueError("the message is empty")
        session = self.store.get_session(session_id)
        if session is None:
            raise ValueError(f"unknown session: {session_id}")
        status = str(session.get("status") or "")
        if status not in STEERABLE_STATUSES:
            raise ValueError(f"session {session_id} is {status!r}: it cannot take messages")
        # Publish BEFORE the queue append, exactly like a follow-up turn: a
        # drive that drains the message and finishes in the same instant must
        # not publish `done` ahead of the operator's own turn.
        self.events.publish(session_id, "user_message", {"text": message, "source": "operator"})
        # One serialized store transaction (C2): the read-modify-write of the
        # queue cannot lose a message to a concurrent append or drain — not
        # even across processes (a split api/worker deploy).
        self.store.append_steer_message(session_id, message)

    def _drain_steer(self, session_id: str) -> Sequence[str]:
        """Take the queued operator messages for this step boundary (steer).

        The drain is a claim (C2): the queue is cleared only after the consumer
        has taken every message — the loop persists each one to the durable
        transcript as it iterates — so a crash in between re-delivers the batch
        instead of losing the operator's input.
        """
        store = self.store
        claimed = store.claim_steer_messages(session_id)
        queued = [text for text in (item.strip() for item in claimed) if text]

        class _SteerBatch(list[str]):
            """The claimed batch; the queue clears when the batch is drained."""

            def __iter__(self) -> Iterator[str]:
                yield from list.__iter__(self)
                # Every message was taken (persisted): drop exactly the
                # claimed prefix — messages queued meanwhile stay in the queue.
                store.confirm_steer_messages(session_id, len(claimed))

        return _SteerBatch(queued)

    def rewind_session(self, session_id: str) -> str:
        """Rewind the conversation to the last user turn and re-drive (§1.2).

        The durable transcript is the source of truth: everything after the
        last user message (its whole turn) is dropped, so a tool call keeps its
        answers and the remaining history is provider-valid. Side effects are
        NOT rolled back -- runs stay in the ledger -- and the rewound turn gets
        fresh per-turn counters, exactly like a follow-up turn.

        Returns:
            The resulting status: "running" (the drive restarted).

        Raises:
            ValueError: Unknown session, not an agent session, nothing to
                rewind yet, or the current drive will not stop in time.

        """
        session = self.store.get_session(session_id)
        if session is None:
            raise ValueError(f"unknown session: {session_id}")
        if self._planned_session(session):
            raise ValueError("a planned session has no conversation to rewind")
        status = str(session.get("status") or "")
        if status in {"pending", "cancelled", "refused"}:
            raise ValueError(f"session {session_id} is {status!r}: there is nothing to rewind")
        if status == "running":
            future = self._futures.get(session_id)
            if future is None:
                raise ValueError(
                    f"session {session_id} is driven by another process: stop it first"
                )
            self._pause_requested.add(session_id)
            try:
                future.result(timeout=_REWIND_STOP_S)
            except TimeoutError as exc:
                raise ValueError(
                    "the drive is still stopping at its step boundary; try again"
                ) from exc
            except Exception:
                pass  # the drive ended with an error: the rewind still applies
        transcript = TranscriptStore(self.store)
        entries = transcript.load(session_id)
        keep = rewind_keep_seq(entries)
        transcript.truncate(session_id, keep)
        # The rewound turn re-runs from its user message: fresh per-turn
        # counters and wall clock (continue_session semantics), same plan root.
        stored = self.store.get_fact(session_id, "agent_state") or {}
        state = LoopState.from_payload(stored.get("state"))
        state.steps = 0
        state.spent_usd = 0.0
        state.tool_calls = 0
        state.previous_hash = None
        state.repeats = 0
        state.idle = 0
        state.absolute_deadline_epoch = (
            time.time() + self.config.agent_max_minutes * 60
            if self.config.agent_max_minutes > 0
            else None
        )
        payload: dict[str, Any] = {
            "paused": False,
            "state": dataclasses.asdict(state),
            "transcript_seq": keep,
        }
        if stored.get("plan") is not None:
            payload["plan"] = stored["plan"]
        # The disk counter is per session, not per turn: a follow-up or a
        # rewind must not hand the session a fresh download allowance.
        if stored.get("disk") is not None:
            payload["disk"] = stored["disk"]
        self.store.set_fact(session_id, "agent_state", payload)
        with self._session_lock(session_id):
            self._resolve_gate(session_id, "rewind")
            self._cancelled.discard(session_id)
            if status in TERMINAL_STATUSES:
                self.store.restart_status(session_id)
            else:
                self.store.update_status(session_id, "running")
            self._submit(session_id, _MODE_RESUME)
        return "running"

    # -- open-run HITL routes (spec section 4.10) --------------------------------

    def resume_running_sessions(self) -> list[str]:
        """Re-drive sessions stuck in ``running`` after a server restart (§13.1).

        Each such session resumes from its checkpoint; a run node whose work
        dir shows a live/finished Nextflow run attaches via ``-resume``.

        Returns:
            Session ids that were resumed.

        """
        return self._redrive_running(
            str(session["session_id"]) for session in self.store.list_sessions(status="running")
        )

    def sweep_stalled_sessions(self) -> list[str]:
        """Re-drive ``running`` sessions whose execution lease lapsed (P1-2).

        The startup recovery above runs once, immediately after a restart, and a
        process that was killed leaves its lease live for EXECUTION_LEASE_TTL_S:
        that single pass is refused and, without a retry, the session stays
        ``running`` forever -- no terminal status, a permanently occupied
        concurrency slot and a blocked delete. This is the retry: it only sees
        sessions with no lease or an expired one, so a live foreign owner is never
        touched (the store query excludes it before any claim is attempted).

        Returns:
            Session ids that were resumed.

        """
        return self._redrive_running(self.store.sessions_with_lapsed_lease())

    def _redrive_running(self, session_ids: Iterable[str]) -> list[str]:
        """Submit a resume drive for each id; shared by startup and the sweep.

        A session this process is already driving is skipped: a second concurrent
        drive of the same thread_id would race on the checkpoint (§13.1 resume is
        for restarts only). A submit that cannot start fails the session, exactly
        like the startup recovery always did.
        """
        resumed: list[str] = []
        for session_id in session_ids:
            future = self._futures.get(session_id)
            if future is not None and not future.done():
                # Already executing in THIS process (e.g. the FastAPI startup
                # hook fires while a just-submitted run is still in flight).
                continue
            try:
                self._submit(session_id, _MODE_RESUME)
                resumed.append(session_id)
            except ValueError as exc:
                logger.error("cannot resume session %s: %s", session_id, exc)
                self.store.update_status(session_id, "failed")
        return resumed

    def wait(self, session_id: str, timeout: float | None = None) -> None:
        """Block until the session's background run finishes (tests/shutdown)."""
        future = self._futures.get(session_id)
        if future is not None:
            future.result(timeout=timeout)

    def steps(self, session_id: str) -> list[str]:
        """Stages executed so far for the session (in-memory step log)."""
        return list(self._step_log.get(session_id, []))

    def active_session_ids(self) -> list[str]:
        """Sessions this process is driving right now (the drain seam).

        The durable ledger decides ownership, so a run of a live foreign owner
        is never listed and an update can never cancel it. ``POST
        /system/drain`` waits on this list before the restart (spec §2.2.3).
        """
        return self._sessions_with_open_runs()

    def _is_cancelled(self, session_id: str) -> bool:
        """Whether the session was cancelled (in-memory flag or store status)."""
        if session_id in self._cancelled:
            return True
        session = self.store.get_session(session_id) or {}
        return session.get("status") == "cancelled"

    def shutdown(self, wait: bool = True) -> None:
        """Stop the worker pool and cancel owned runs.

        Shutdown acts on the durable ledger, not on the in-memory run-id map: a
        restart has no live handle, and a run a previous boot started is found by
        its RunRecord. Only rows this process owns (or adopted at recovery) are
        stopped; a run of a live foreign owner is left running.
        """
        # A hung Nextflow run would make executor.shutdown(wait=True) block the
        # whole process stop: terminate the owned runs first (they escalate to
        # SIGKILL inside cancel_work_dir).
        for session_id in self._sessions_with_open_runs():
            for record in self._owned_open_runs(session_id):
                try:
                    self.cancel_run(
                        session_id,
                        record.run_id,
                        actor="shutdown",
                        resolve_pause=False,
                    )
                except (ValueError, RuntimeError):
                    logger.warning(
                        "shutdown: run %s of session %s was not stopped",
                        record.run_id,
                        session_id,
                        exc_info=True,
                    )
        # An in-process handle is a child of this process whatever the ledger
        # says: stopping it is the only way to reap it before the pool closes.
        for run_id in list(self._active_run_ids.values()):
            cancel_live_run(run_id)
        self._executor.shutdown(wait=wait)

    def _sessions_with_open_runs(self) -> list[str]:
        """Sessions whose open runs shutdown must consider (durable, not in-memory).

        The durable answer is the ledger: one query for the sessions holding an
        open RunRecord this process owns (or adopted). A run of a foreign live
        owner is not in that set, so shutdown can never touch it. Sessions with
        an in-process handle are added for the case where the record was already
        closed by the drive but the child process is still being reaped.
        """
        sessions = set(
            self.store.sessions_with_open_runs(owner=self._owner_instance_id, boot_id=self._boot_id)
        )
        sessions.update(self._active_run_ids)
        sessions.update(self._futures)
        return sorted(sessions)

    def _owned_open_runs(self, session_id: str) -> list[RunRecord]:
        """Open runs of the session that this process owns (or adopted)."""
        return [
            record
            for record in self._ledger().open_runs(session_id)
            if (record.owner_instance_id, record.boot_id)
            == (self._owner_instance_id, self._boot_id)
        ]

    def cancel_run(
        self,
        session_id: str,
        run_id: str,
        *,
        actor: str | None = None,
        resolve_pause: bool = True,
    ) -> RunRecord:
        """Explicit operator cancel of one attributed run (spec section 4.10).

        The durable launch record decides what can be stopped: a live pid is
        terminated (SIGTERM, then SIGKILL) and its lock is cleared only after
        the death is confirmed. A run whose process cannot be confirmed dead
        keeps its record and this call raises: a live process is never reported
        as cancelled. resolve_pause clears the HITL pause that named this run
        and resumes the session; a whole-session cancel passes False.
        """
        actor = actor or self.config.actor
        record = self._record_for_session(session_id, run_id)
        if record.state not in OPEN_RUN_STATES:
            raise ValueError(
                f"run {run_id} is {record.state.value}: only an open run can be cancelled"
            )
        work_dir = Path(record.work_dir)
        if inspect_launch(work_dir).liveness in {"live", "unknown"}:
            cancel_work_dir(work_dir, expected_run_id=record.run_id)
        state = inspect_launch(work_dir)
        if state.liveness in {"live", "unknown"}:
            raise ValueError(
                f"run {run_id}: the recorded process could not be confirmed dead"
                f" ({state.liveness}); the run is left attributed"
            )
        clear_launch_record(work_dir)
        cancelled = self._ledger().cancel(run_id, actor)
        if resolve_pause:
            self._resolve_pause(session_id, run_id)
        return cancelled

    def accept_run(self, session_id: str, run_id: str, *, actor: str | None = None) -> RunRecord:
        """Explicit operator accept of a verified run with a lost exit code.

        This is the only terminal transition for an unknown exit code: the actor
        is recorded in the audit trail and the session event, and the run stays
        accepted_without_exit_code with exit code NULL. A warning event states
        that this is not a verified exit, never a silent success.
        """
        actor = actor or self.config.actor
        record = self._record_for_session(session_id, run_id)
        if record.state is not RunState.VERIFIED_WITHOUT_EXIT_CODE:
            raise ValueError(
                f"run {run_id} is {record.state.value}; only verified_without_exit_code"
                " can be accepted without an exit code"
            )
        accepted = self._ledger().accept_without_exit_code(run_id, actor)
        self.events.publish(
            session_id,
            "warning",
            {
                "code": "exit_code_unknown",
                "run_id": accepted.run_id,
                "actor": actor,
                "message": (
                    "the run was accepted without an exit code: its outputs verified,"
                    " but the process exit is unknown"
                ),
            },
        )
        self._resolve_pause(session_id, run_id)
        return accepted

    def _resolve_pause(self, session_id: str, run_id: str) -> None:
        """Continue the session whose open-run pause this run caused."""
        session = self.store.get_session(session_id) or {}
        if session.get("status") != "waiting_hitl":
            return
        pending = self.store.get_pending(session_id)
        if pending is None or pending["type"] not in {
            INTERRUPTED_RUN,
            VERIFIED_WITHOUT_EXIT_CODE,
        }:
            return
        try:
            stored = json.loads(str(pending.get("content") or "{}"))
        except json.JSONDecodeError:
            stored = {}
        if not isinstance(stored, dict) or stored.get("run_id") != run_id:
            return
        self._resolve_gate(session_id, "resume")
        # The run may have been cancelled between the status read above and
        # here: do not revive it, and do not start a drive for a dead session.
        if not self.store.transition_status(session_id, "running", expected="waiting_hitl"):
            return
        self._submit(session_id, _MODE_RESUME)

    def cancel_session(self, session_id: str) -> str:
        """Cancel a session (WP7, §9.1 batch cancel).

        Pending → ``cancelled`` (and dequeued); running → every open RunRecord of
        the session is stopped through its durable launch record and then the
        session is ``cancelled``. The drive thread, if still draining, will not
        override the terminal status (see :meth:`_finish`).

        Args:
            session_id: Session identifier.

        Returns:
            The resulting status: ``"cancelled"``, or the already-terminal
            status (TERMINAL_STATUSES: ``done``/``failed``/``cancelled``/``refused``) — a no-op then.

        Raises:
            ValueError: Unknown session.

        """
        session = self.store.get_session(session_id)
        if session is None:
            raise ValueError(f"unknown session: {session_id}")
        status = session["status"]
        if status in TERMINAL_STATUSES:
            # done/failed/cancelled/refused: a late cancel never rewrites a
            # terminal status (refused used to be missing from this set, so a
            # refusal was silently relabelled "cancelled").
            return status
        run_id = self._active_run_ids.get(session_id)
        if run_id is not None:
            # The traced step runner registered the plan step's live run id, so
            # the agent and planned paths are cancelled the same way.
            cancel_live_run(run_id)
        # Every open RunRecord of the session is attributed to it, so an
        # operator cancel may address any of them: the durable launch record
        # decides what can be stopped, and a run whose process cannot be
        # confirmed dead keeps its row (it stays attributed instead of being
        # reported as stopped).
        for record in self._ledger().open_runs(session_id):
            try:
                self.cancel_run(
                    session_id,
                    record.run_id,
                    actor=self.config.actor,
                    resolve_pause=False,
                )
            except (ValueError, RuntimeError):
                logger.warning(
                    "session %s: run %s was not cancelled",
                    session_id,
                    record.run_id,
                    exc_info=True,
                )
        # T5.8: only a drive still in flight drains through _finish (which
        # discards the entry); pending/waiting_hitl sessions never do, so
        # recording them would grow this set without bound.
        future = self._futures.get(session_id)
        if future is not None and not future.done():
            self._cancelled.add(session_id)
        self.store.remove(session_id)  # no-op when not queued
        # No session lock here on purpose: the drive holds that lock for its
        # whole run, and a cancel must not wait for the run to end (it would
        # also lose the cancellation bookkeeping to the drain's _finish).
        # take_pending and cancel_if_active are each atomic in the store, so
        # the resolve stays correct against concurrent writers without it.
        self._resolve_gate(session_id, "cancel")
        # The conditional update (M3): a session that finished while this
        # cancel ran keeps its terminal status instead of being regressed.
        return self.store.cancel_if_active(session_id)

    # -- internals ---------------------------------------------------------------

    def _submit(
        self,
        session_id: str,
        mode: str,
        reject_comment: str | None = None,
        approve_content: dict | None = None,
    ) -> None:
        # A fresh drive must not stop at its first boundary for a pause that
        # belonged to the previous one (a rewind restarts on purpose).
        self._pause_requested.discard(session_id)
        self._futures[session_id] = self._executor.submit(
            self._execute, session_id, mode, reject_comment, approve_content
        )

    def _check_pending(self, session_id: str, type: str) -> dict | None:
        pending = self.store.get_pending(session_id)
        if pending is None or pending["type"] != type:
            raise ValueError(f"no pending approval of type {type!r} for session {session_id}")
        return pending

    def _stale_gate(self, session_id: str, deadline: float) -> str | None:
        """The type of an expirable gate older than deadline, or None.

        The pending row's own created_at is the age: a session that re-entered
        ``waiting_hitl`` after an approval must not be expired by the age of
        the gate it already answered.
        """
        pending = self.store.get_pending(session_id)
        if pending is None:
            return None
        kind = str(pending.get("type") or "")
        if kind not in EXPIRABLE_HITL_TYPES:
            return None
        created = _stamp_epoch(pending.get("created_at"))
        if created is None or created > deadline:
            return None
        return kind

    def _announce_approval_timeout(self, session_id: str, kind: str, minutes: int) -> None:
        """Make an expired gate visible: a warning event and an audit row."""
        self.events.publish(
            session_id,
            "warning",
            {
                "code": "approval_timeout",
                "session_id": session_id,
                "type": kind,
                "timeout_minutes": minutes,
                "message": (
                    f"the {kind} gate was not answered within {minutes} minutes;"
                    " it was declined and the session resumed"
                ),
            },
        )
        self.store.add_audit(
            self.config.actor,
            "session.approval_timeout",
            session_id,
            f"type={kind} timeout_minutes={minutes}",
        )

    def _session_lock(self, session_id: str) -> threading.Lock:
        """Return the per-session lock, creating it on first use (T5.2)."""
        with self._session_locks_guard:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[session_id] = lock
            return lock

    def _require_waiting_hitl(self, session_id: str) -> None:
        """Fail unless the session is paused awaiting HITL (T5.2).

        Raises:
            ValueError: Unknown session, or the status is not ``waiting_hitl``.

        """
        session = self.store.get_session(session_id)
        if session is None:
            raise ValueError(f"unknown session: {session_id}")
        if session["status"] != "waiting_hitl":
            raise ValueError(
                f"session {session_id} is {session['status']!r}, expected 'waiting_hitl'"
            )

    def _persist_plan_root(self, session_id: str, root: tuple[str, int]) -> None:
        """Record the lineage root revision without touching the counters.

        Called from the plan tool right after PlanStore.save, before the plan
        executes: a crash inside the execution still leaves a durable pointer to
        the plan the ledger records belong to.
        """
        stored = dict(self.store.get_fact(session_id, "agent_state") or {})
        stored["plan"] = {"plan_id": root[0], "revision": root[1]}
        self.store.set_fact(session_id, "agent_state", stored)

    def _stop_session(self, session_id: str, status: str) -> None:
        """Write the status the drive stops at."""
        self.store.update_status(session_id, status)

    def _pause_for_runtime(self, session_id: str) -> None:
        """Fail closed when a session has no recorded runtime (spec 4.2).

        A row without the marker was not created by a creator that declared
        one, and guessing a path would resume a session nobody routed. The
        session stops for a human, who cancels and resubmits (Task 8 owns
        recovering such a row).
        """
        content = {
            "reason": "runtime_unknown",
            "message": ("сессия не записала runtime: отмените её и создайте заново"),
        }
        self.store.set_pending(session_id, "manual_review", json.dumps(content, ensure_ascii=False))
        self._stop_session(session_id, "waiting_hitl")
        self.events.publish(session_id, "hitl_pending", pending_payload("manual_review", content))
        logger.info("session %s: no runtime marker - waiting for the human", session_id)

    def _verify_snapshot(self, session_id: str) -> None:
        """Re-hash the input right before a launch (D1, invariant 7).

        This is a second full hash of the folder — the price of provability:
        the pipeline must not run on bytes other than the snapshot it was
        admitted against.
        """
        session = self.store.get_session(session_id) or {}
        data_dir = session.get("data_dir")
        stored = self.store.get_fact(session_id, "snapshot")
        if not data_dir or stored is None:
            return
        snapshot = DatasetSnapshot.model_validate(stored)
        recheck = check_snapshot(snapshot, data_dir)
        if not recheck.unchanged:
            raise SnapshotChanged(recheck.changed_paths, snapshot.snapshot_id)

    def _refuse(self, session_id: str, decision: Decision) -> None:
        """Terminal refusal: facts first, then the event, then the status.

        The SSE stream stops on a terminal status, so the terminal event must
        already be stored when the status is flipped (§8). A refusal is never
        reported as a failure (D10).
        """
        if self._is_cancelled(session_id):
            # A cancel won the race while the snapshot was being hashed: the
            # terminal status stays "cancelled" and no second terminal event
            # is published (D10, §8).
            self._cleanup_session(session_id)
            return
        self.store.set_fact(session_id, "decision", decision.model_dump(mode="json"))
        self.events.publish(session_id, "done", {"status": "refused"})
        self._stop_session(session_id, "refused")
        self._cleanup_session(session_id)
        logger.info("session %s: refused (%s)", session_id, decision.blocked_on or "admission")

    def _execute(
        self,
        session_id: str,
        mode: str,
        reject_comment: str | None = None,
        approve_content: dict | None = None,
    ) -> None:
        """Drive the graph on a worker thread and update the session status.

        WP6: the total wall time of the drive (start/resume/reject, from
        graph start to terminal status) is recorded as one ``compute_seconds``
        row in the costs table (§11) — including failed runs.
        """
        started = time.monotonic()
        try:
            self._execute_inner(session_id, mode, reject_comment, approve_content)
        finally:
            self._record_compute_seconds(session_id, time.monotonic() - started)

    def _execute_inner(
        self,
        session_id: str,
        mode: str,
        reject_comment: str | None = None,
        approve_content: dict | None = None,
    ) -> None:
        """Recover the session, then drive the runtime its marker names.

        Recovery owns the crash path (spec section 4.6): it takes the execution
        lease, adopts the open runs of a dead boot and reconciles them before a
        single model call. A session whose recovery needs a human, or whose
        lease is held by another owner, is not driven at all -- and a terminal
        session is never resurrected by a stale dispatch.
        """
        if self._is_cancelled(session_id):
            return
        if self.store.get_session(session_id) is None:
            return  # deleted under this drive: there is no status left to set
        if not self._begin_drive(session_id):
            # The lease guards other processes; this set guards this one, where
            # two threads share the same owner and boot identity.
            logger.info("session %s: already driven by this process", session_id)
            return
        claimed = False
        try:
            claimed = self._claim_execution(session_id)
            if not claimed:
                logger.info("session %s: execution lease held by another owner", session_id)
                return
            keeper = _ExecutionLeaseKeeper(self, session_id)
            keeper.start()
            try:
                recovery = self._recover(session_id)
                if recovery is None:
                    return
                if not recovery.resumed:
                    if recovery.reason == "runtime_unknown":
                        self._pause_for_runtime(session_id)
                    return
                self._drive(session_id, mode, reject_comment, approve_content)
            finally:
                keeper.stop()
        finally:
            # The in-process guard is released first: the goal round-driver
            # below starts the automatic continuation, and that drive must be
            # able to claim this session.
            self._end_drive(session_id)
            if claimed:
                # Task 6a (spec §2.4): the goal round-driver fires at the
                # terminal point, inside the execution lease — a concurrent
                # process cannot take the session between the lease release
                # and the continuation the driver starts.
                submitted = self._futures.get(session_id)
                self._maybe_drive_goal(session_id)
                if self._futures.get(session_id) is submitted:
                    self._release_execution(session_id)
                # else the continuation inherits the lease: it renews it as the
                # same owner and releases it at its own terminal point (a
                # release here would drop the lease its drive just renewed).

    def _recover(self, session_id: str) -> RecoveryResult | None:
        """Reconcile the session before the drive; None when it cannot run.

        Recovery never calls the model and never recompiles a stored plan, so it
        is safe to run on every drive (a fresh session is a no-op).
        """
        try:
            return recover_session(self, session_id, self._owner_instance_id, self._boot_id)
        except SessionAbort as abort:
            self._fail_session(session_id, abort.cause)
        except Exception as exc:
            self._fail_session(session_id, exc)
        return None

    def _begin_drive(self, session_id: str) -> bool:
        """Reserve the session for this thread; False when another one drives it."""
        with self._driving_guard:
            if session_id in self._driving:
                return False
            self._driving.add(session_id)
            return True

    def _end_drive(self, session_id: str) -> None:
        with self._driving_guard:
            self._driving.discard(session_id)

    def _claim_execution(self, session_id: str) -> bool:
        """Take (or renew) the session's exclusive execution lease (spec 4.2)."""
        return self.store.claim_execution(
            session_id, self._owner_instance_id, self._boot_id, EXECUTION_LEASE_TTL_S
        )

    def _release_execution(self, session_id: str) -> None:
        """Drop the lease at the terminal/cancel/pause boundary of the drive."""
        with contextlib.suppress(Exception):
            self.store.release_execution(session_id, self._owner_instance_id, self._boot_id)

    def _on_job_done(self, job: JobRecord) -> None:
        """A finished background job -> journal row + Inbox notice (Task 6a)."""
        notify_job_done(self.store, job)
        # Instant job status over SSE on top of the Inbox notice: the webapp
        # fold closes its job row on this event instead of waiting for the
        # next inbox poll (session_id is None for a detached job).
        if job.session_id is not None:
            self.events.publish(
                job.session_id,
                "agent_step",
                {
                    "node": "bash",
                    "tool": "bash",
                    "action": "job_done",
                    "outcome": "ok" if job.exit_code == 0 else "error",
                    "job_id": job.job_id,
                    "exit_code": job.exit_code,
                    "observation": f"job {job.job_id} finished (exit {job.exit_code})",
                },
            )

    def _on_job_finished(self, job: JobRecord) -> None:
        """A finished background job wakes the session that started it.

        This is the other half of async compute: the agent does not poll a long
        run, the run tells the agent it is over. The wake is an ordinary
        follow-up turn, so it gets a fresh step/USD budget and passes through
        the same recovery, execution lease and goal driver as any other turn.

        A session that is still driving cannot accept a follow-up yet: the wake
        is parked in the job_wake fact and drained at that drive's terminal
        point (see _maybe_drive_goal), so the result is never lost and never
        delivered twice.
        """
        session_id = job.session_id
        if session_id is None:
            return
        try:
            if self._is_cancelled(session_id):
                return
            session = self.store.get_session(session_id)
            if session is None:
                return
            message = _job_wake_message(job)
            if str(session.get("status") or "") in {"done", "failed", "refused"}:
                self.continue_session(session_id, message, operator=False)
                return
            self._park_wake(session_id, message)
        except Exception:
            # A wake that cannot start is logged, never raised into the job
            # waiter: the journal row and the Inbox notice already landed.
            logger.debug("session %s: job %s wake was not delivered", session_id, job.job_id)

    def _park_wake(self, session_id: str, message: str) -> None:
        """Queue one wake turn for the next terminal point of the drive."""
        stored = self.store.get_fact(session_id, "job_wake") or {}
        pending = [str(item) for item in (stored.get("pending") or []) if str(item).strip()]
        pending.append(message)
        # Bounded: eight undelivered results are already more than one turn can
        # act on, and an unbounded fact would grow with every finished job.
        self.store.set_fact(session_id, "job_wake", {"pending": pending[-8:]})

    def _drain_wake(self, session_id: str) -> bool:
        """Start one follow-up turn for the oldest parked wake; True when it did.

        The queue is popped before the turn is submitted: a continuation that
        cannot start (a concurrent cancel) must not re-deliver the same result
        on every later drive.
        """
        stored = self.store.get_fact(session_id, "job_wake") or {}
        pending = [str(item) for item in (stored.get("pending") or []) if str(item).strip()]
        if not pending:
            return False
        self.store.set_fact(session_id, "job_wake", {"pending": pending[1:]})
        self.continue_session(session_id, pending[0], operator=False)
        return True

    def _maybe_drive_goal(self, session_id: str) -> None:
        """Goal round-driver (spec §2.4): terminal drive + active goal = one turn.

        While the goal is active and its round budget is not spent, the
        finished drive is continued with one automatic turn ("Продолжь цель: …")
        and the round is counted in the goal_state fact. Best-effort: a
        continuation that cannot start (a concurrent cancel, a deleted
        session) is logged and dropped, never raised into the finished drive.
        """
        try:
            session = self.store.get_session(session_id) or {}
            if str(session.get("status") or "") not in {"done", "failed"}:
                return
            if _runtime_of(session) != "agent":
                return
            # A background result that arrived mid-drive outranks the next goal
            # round: the agent must read what the run produced before it plans
            # another round on top of it.
            if self._drain_wake(session_id):
                return
            # A job still running owns the next turn: its finish hook wakes the
            # session with the result, so a goal round now would only park
            # again and burn a round planning on top of an unfinished run.
            if self._jobs.running_for_session(session_id):
                return
            goal = take_round(self.store, session_id)
            if goal is None:
                return
            self.continue_session(session_id, drive_message(goal), operator=False)
        except Exception:
            logger.debug("session %s: goal round was not continued", session_id, exc_info=True)

    def _drive(
        self,
        session_id: str,
        mode: str,
        reject_comment: str | None = None,
        approve_content: dict | None = None,
    ) -> None:
        """Drive the session on its one execution path (:meth:`_execute` hook)."""
        if self._is_cancelled(session_id):
            return
        session = self.store.get_session(session_id) or {}
        # A row that never declared a runtime stops for a human instead of
        # guessing a path (spec section 4.2). Recovery already refused such a
        # row; this check keeps a direct call to the drive honest too.
        if _runtime_of(session) is None:
            self._pause_for_runtime(session_id)
            return
        # Agent profiling (docs/agent-auto.md §3.1): measure the input and show
        # the report before the graph. The report is information, not a
        # decision: the manual preset stops at step boundaries, never here.
        try:
            self._profile(session_id)
        except Exception as exc:
            self._fail_session(session_id, exc)
            return
        # The durable manifest decides the path, on start and on resume alike
        # (spec section 4.2): an explicit pipeline or chain is a plan, anything
        # else is a conversation. Nothing is inferred from a transcript.
        if self._planned_session(session):
            self._run_manifest(session_id, session, mode, reject_comment, approve_content)
            return
        try:
            self._run_agent(session_id)
        except SessionAbort as abort:
            # A session-level abort (a cancel, a changed input) escapes the
            # plan executor on purpose: the drive owns the outcome.
            self._fail_session(session_id, abort.cause)
        except Exception as exc:
            self._fail_session(session_id, exc)

    @staticmethod
    def _planned_session(session: Mapping[str, Any] | None) -> bool:
        """Whether the durable manifest names an explicit pipeline or a chain.

        This is the one non-agent path: an explicit manifest has nothing to
        decide, so it is compiled and executed as one plan. A text-only or
        pipeline-null manifest is a conversation and runs the agent loop.
        """
        stored = (session or {}).get("analysis_yaml")
        if not stored:
            return False
        try:
            analysis = AnalysisSpec.model_validate(yaml.safe_load(stored))
        except (yaml.YAMLError, ValueError):
            return False
        return analysis.pipeline is not None

    def _fail_session(self, session_id: str, exc: Exception) -> None:
        """Terminal status for a failed drive, honouring a concurrent cancel.

        The graph can also abort because the session was cancelled while it
        was still running LLM nodes: a cancel is a terminal status of its
        own, never an "error". The check is durable (B2): a cancel issued by
        another server/worker has no process-local ``_cancelled`` entry here.
        """
        if self._is_cancelled(session_id):
            self.events.publish(session_id, "done", {"status": "cancelled"})
            self._stop_session(session_id, "cancelled")
            self._cleanup_session(session_id)
            return
        if isinstance(exc, SnapshotChanged):
            # The input changed between admission and launch: the plan is
            # invalidated, so this is a refusal, not a technical failure.
            self._refuse(session_id, exc.decision)
            return
        logger.exception("session %s: session drive failed", session_id)
        # Recheck immediately before the terminal write (B7): publishing the
        # error and logging are slow enough for another process to cancel.
        if self._is_cancelled(session_id):
            self.events.publish(session_id, "done", {"status": "cancelled"})
            self._stop_session(session_id, "cancelled")
            self._cleanup_session(session_id)
            return
        # Publish BEFORE the terminal status: the SSE stream stops on the
        # status, so the terminal event must already be in the store (§8).
        self.events.publish(session_id, "error", {"error": str(exc)})
        self._stop_session(session_id, "failed")
        self._cleanup_session(session_id)

    def _cleanup_session(self, session_id: str) -> None:
        """Release per-session in-memory resources at a terminal status (T5.4, T5.8)."""
        context = self._exec_contexts.pop(session_id, None)
        if context is not None:
            context.close()
        self._session_locks.pop(session_id, None)
        self._futures.pop(session_id, None)
        self._step_log.pop(session_id, None)
        self._cancelled.discard(session_id)

    def _record_pending(self, session_id: str, pending: Mapping[str, Any]) -> None:
        """Persist the pending HITL point and pause the session (§4, §11)."""
        hitl_type = str(pending.get("type") or "unknown")
        raw_content = pending.get("content")
        content = dict(raw_content) if isinstance(raw_content, Mapping) else {}
        self.store.set_pending(session_id, hitl_type, json.dumps(content, ensure_ascii=False))
        self._stop_session(session_id, "waiting_hitl")
        self.events.publish(session_id, "hitl_pending", pending_payload(hitl_type, content))
        logger.info("session %s: waiting for HITL approval (type=%s)", session_id, hitl_type)

    def _done_gate(self, session_id: str) -> str | None:
        """Why the session may not be done yet, or None (spec section 4.6).

        The graph text is not evidence: the ledger is. Every analysis RunRecord
        of the session must be terminal and its success verified, or the
        session must have no analysis run at all. A verified_without_exit_code
        record is deliberately not terminal: it waits for an explicit human
        accept (Task 8), so it keeps the session from done.
        """
        ledger = RunLedger(
            self.store,
            owner_instance_id=self._owner_instance_id,
            boot_id=self._boot_id,
        )
        for record in ledger.runs_for_session(session_id):
            if record.state not in TERMINAL_RUN_STATES:
                return f"run {record.run_id} is {record.state.value}: it is not terminal"
            if record.verification_state is VerificationState.INVALID:
                return f"run {record.run_id} was invalidated: its outputs no longer verify"
            if (
                record.state is RunState.SUCCEEDED
                and record.verification_state is not VerificationState.VERIFIED
            ):
                return f"run {record.run_id} succeeded without verified outputs"
        return None

    def _unknown_exit_blocker(self, session_id: str) -> str | None:
        """Why a run without an exit code still blocks done.

        Only a state whose remedy exists blocks here: a VERIFIED_WITHOUT_EXIT_CODE
        record waits for the explicit accept_without_exit_code transition, and a
        SUCCEEDED record without a code is a defensive check (the ledger cannot
        produce one). A FAILED or CANCELLED terminal run is a recorded outcome --
        it may never have had a process at all (a prelaunch failure) -- and its
        status is carried by the plan/step projection; blocking done on it would
        demand a remedy that cannot exist for it.
        """
        for record in self._ledger().runs_for_session(session_id):
            if record.state is RunState.SUCCEEDED and record.exit_code is None:
                return f"run {record.run_id} succeeded without an exit code"
            if record.state is RunState.VERIFIED_WITHOUT_EXIT_CODE:
                return (
                    f"run {record.run_id} is verified_without_exit_code:"
                    " a lost exit code needs an explicit accept_without_exit_code"
                )
        return None

    def _accepted_without_exit_code(self, session_id: str) -> list[tuple[str, str | None]]:
        """(run_id, actor) of every accepted run; the actor comes from its event."""
        actors: dict[str, str] = {}
        for event in self.store.events_of_kinds(session_id, ("run_accepted_without_exit_code",)):
            try:
                payload = json.loads(event["payload"])
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict):
                run_id = payload.get("run_id")
                actor = payload.get("actor")
                if isinstance(run_id, str) and isinstance(actor, str):
                    actors[run_id] = actor
        accepted: list[tuple[str, str | None]] = []
        for record in self._ledger().runs_for_session(session_id):
            if record.state is RunState.ACCEPTED_WITHOUT_EXIT_CODE:
                accepted.append((record.run_id, actors.get(record.run_id)))
        return accepted

    def _publish_accept_warnings(self, session_id: str) -> None:
        """A done session with a lost exit code says so; never a silent success.

        The accept route already publishes this warning; a resumed drive must
        not duplicate it for the same run.
        """
        published: set[str] = set()
        for event in self.store.events_of_kinds(session_id, ("warning",)):
            try:
                payload = json.loads(event["payload"])
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict) and payload.get("code") == "exit_code_unknown":
                run_id = payload.get("run_id")
                if isinstance(run_id, str):
                    published.add(run_id)
        for run_id, actor in self._accepted_without_exit_code(session_id):
            if run_id in published:
                continue
            self.events.publish(
                session_id,
                "warning",
                {
                    "code": "exit_code_unknown",
                    "run_id": run_id,
                    "actor": actor,
                    "message": (
                        "the run was accepted without an exit code: its outputs verified,"
                        " but the process exit is unknown"
                    ),
                },
            )

    def _finish(
        self,
        session_id: str,
        values: Mapping[str, Any],
        context: tuple[AnalysisSpec, PipelineSpec | None, RegistryIndex],
    ) -> None:
        """Set the terminal status from the drive's final state (§8: error/done).

        context is the (analysis, pipeline, registry) tuple already resolved by
        the drive (T11.5) — the provenance finalizer reuses it instead of
        re-reading the store. Done is a claim about the ledger and the
        artifacts: every analysis run must be terminal and verified, a missing
        exit code must be explicitly accepted, and both the crate and the
        report must exist.
        """

        def terminal(status: str, kind: str, payload: dict) -> None:
            """Publish, CAS the terminal status, then release in-memory state.

            The durable status is re-read at the terminal point (B2/B3/B7):
            a cancel from another process need not touch our ``_cancelled``
            set, and one that lands during provenance finalization would
            otherwise be overwritten by a stale ``done``/``failed`` write.
            Cleanup stays here, after finalization, so a cancel still sees a
            live future and can record its intent.
            """
            if self._is_cancelled(session_id):
                status, kind, payload = "cancelled", "done", {"status": "cancelled"}
            self.events.publish(session_id, kind, payload)
            self.store.update_status(session_id, status)
            self._cleanup_session(session_id)

        if self._is_cancelled(session_id):
            # WP7 (§9.1): cancelled while the drive was still draining — keep
            # that terminal status, never spend time finalizing a dead run.
            terminal("cancelled", "done", {"status": "cancelled"})
            return
        selected_pipeline = values.get("pipeline")
        if selected_pipeline:
            # Keep the session row useful for estimates and the UI header when
            # the driver chose the pipeline (explicit manifests already set it).
            with contextlib.suppress(ValueError):
                self.store.set_pipeline_name(session_id, str(selected_pipeline))
        run_result = values.get("run_result") or {}
        # No default: a missing exit code is unknown, never 0.
        exit_code = run_result.get("exit_code")
        failed_run = exit_code not in (None, 0)
        # WP5 (§12): every terminal run leaves provenance, including a failed
        # pipeline. Finalize BEFORE the status so SSE clients never observe a
        # terminal state whose report is not yet written.
        provenance = self._finalize_provenance(session_id, values, context)
        if failed_run:
            # Publish BEFORE the terminal status (see _execute error path, §8).
            terminal("failed", "error", {"exit_code": exit_code})
            return
        unverified = self._done_gate(session_id)
        if unverified is None:
            unverified = self._unknown_exit_blocker(session_id)
        if unverified is not None:
            # Done needs proof: the ledger, not the graph text, decides whether
            # every analysis run is terminal, verified and has an exit code.
            terminal(
                "failed",
                "error",
                {"code": "unverified_run", "error": unverified},
            )
            return
        plan_status = run_result.get("plan_status")
        if plan_status in {"failed", "interrupted", "cancelled"}:
            # The ledger's own projection of the plan lineage. A failed optional
            # step projects as succeeded_with_warnings and is not blocked here.
            terminal(
                "failed",
                "error",
                {"code": "plan_failed", "error": f"the plan is {plan_status}"},
            )
            return
        # The ruled evidence contract applies to the planned path exactly like
        # the agent path: a verified success without its trace, or a plan
        # without its body, is not an auditable analysis. The finalizer returns the
        # facts it used; a stand-in or failed finalizer cannot bypass the gate,
        # so the facts are rebuilt from the durable state.
        facts = getattr(provenance, "facts", None)
        if facts is None:
            facts = build_agent_facts(
                self.store,
                session_id,
                environment=self._provenance_environment(),
            )
        missing = facts.missing_evidence()
        if missing:
            terminal(
                "failed",
                "error",
                {
                    "code": "provenance_failed",
                    "error": "incomplete analysis evidence: " + "; ".join(missing),
                },
            )
            return
        blocker = facts.done_blocker()
        if blocker is not None:
            terminal(
                "failed",
                "error",
                {"code": "unverified_run", "error": blocker},
            )
            return
        if not self._provenance_artifacts(provenance):
            # A successful pipeline without its audit trail is not a
            # verifiable success. Mark it failed rather than serving done
            # with a missing report.
            terminal(
                "failed",
                "error",
                {
                    "code": "provenance_failed",
                    "error": "provenance finalization failed; report unavailable",
                },
            )
            return
        self._publish_accept_warnings(session_id)
        terminal("done", "done", {"status": "done"})
