"""Scheduled tasks: the durable mini-cron and its worker tick (Task 6a).

Two kinds (spec §2.4): one-shot ``at`` and fixed-rate ``every``. The tick runs
in the durable queue worker; each fired row creates a session
(source="schedule"), enqueues it and pings the Inbox.

One tick is still the unit of work, but each fire is claimed atomically (a
CAS on the row): two workers on the same database cannot double-fire a row,
and a crash between the fire and the reschedule cannot replay it. Missed
occurrences do not storm back: a row fires at most once per tick and an
``every`` row advances from the fire time.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

from loom.server.store import SessionStore

__all__ = ["SCHEDULE_KINDS", "create", "run_due"]

logger = logging.getLogger(__name__)

#: Schedule kinds the API accepts (Task 6a).
SCHEDULE_KINDS = frozenset({"at", "every"})

#: Queue priority of a fired schedule: the session is interactive work
#: (loom.queue.worker INTERACTIVE_PRIORITY), not a batch.
_SCHEDULE_PRIORITY = 0


def _parse_moment(value: str) -> datetime:
    """Parse an ISO datetime; a naive one is read as UTC.

    Raises:
        ValueError: The value is not an ISO datetime.
    """
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid ISO datetime: {value!r}") from exc
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def _iso(moment: datetime) -> str:
    """Canonical UTC ISO text used for every stored timestamp."""
    return moment.astimezone(UTC).isoformat()


def create(
    store: SessionStore,
    *,
    kind: str,
    task_text: str,
    at: str | None = None,
    every_minutes: int | None = None,
) -> dict:
    """Validate one schedule body, persist it and return the stored row.

    ``at`` is a one-shot fire time; ``every`` is a fixed-rate interval whose
    first run is one interval from now.

    Raises:
        ValueError: Unknown kind, an empty task, or a body that does not
            match its kind (missing/extra fire field, bad datetime, a
            non-positive interval).
    """
    if kind not in SCHEDULE_KINDS:
        raise ValueError(f"invalid kind {kind!r}: expected one of {sorted(SCHEDULE_KINDS)}")
    text = str(task_text or "").strip()
    if not text:
        raise ValueError("task_text is required")
    if kind == "at":
        if at is None or every_minutes is not None:
            raise ValueError("kind='at' needs exactly 'at' (and no 'every_minutes')")
        next_run_at = _iso(_parse_moment(str(at)))
        stored_at: str | None = next_run_at
        interval: int | None = None
    else:
        if every_minutes is None or at is not None:
            raise ValueError("kind='every' needs exactly 'every_minutes' (and no 'at')")
        if every_minutes < 1:
            raise ValueError("every_minutes must be a positive integer")
        interval = every_minutes
        stored_at = None
        next_run_at = _iso(datetime.now(UTC) + timedelta(minutes=interval))
    schedule_id = uuid.uuid4().hex[:12]
    store.create_schedule(
        schedule_id,
        kind=kind,
        task_text=text,
        next_run_at=next_run_at,
        at=stored_at,
        every_minutes=interval,
    )
    row = store.get_schedule(schedule_id)
    if row is None:  # pragma: no cover - the insert just succeeded
        raise RuntimeError(f"schedule {schedule_id} vanished after insert")
    return row


def run_due(
    store: SessionStore,
    *,
    now: datetime | None = None,
    runtime: str = "agent",
) -> list[dict]:
    """Fire every due schedule once: session + enqueue + Inbox notice.

    Args:
        store: Durable session store (scheduled_tasks, §11).
        now: Evaluation moment; defaults to the current UTC time (tests pin it).

    Returns:
        One entry per fired schedule: {"schedule_id", "session_id"}.

    A one-shot ``at`` row is consumed after firing; an ``every`` row advances
    to now + every_minutes (fixed rate from the fire, so a long outage skips
    the missed occurrences instead of replaying them).

    The fire is atomic (I3): the claim (a CAS on the row's ``next_run_at``),
    the session and its queue row commit in one transaction — a crash between
    the fire and the reschedule/delete cannot double-fire the row, and a row
    deleted in parallel is never fired by a stale tick read. One row whose fire
    fails is logged and skipped (M4): it must not stop the rest of the tick.
    """
    moment = now or datetime.now(UTC)
    fired: list[dict] = []
    for row in store.list_schedules():
        if _parse_moment(str(row["next_run_at"])) > moment:
            continue
        schedule_id = str(row["id"])
        claimed_next = str(row["next_run_at"])
        advance_to = (
            _iso(moment + timedelta(minutes=int(row["every_minutes"] or 0)))
            if row["kind"] == "every"
            else None
        )
        session_id = uuid.uuid4().hex
        try:
            with store.write_transaction():
                if not store.claim_schedule_fire(schedule_id, claimed_next, advance_to):
                    continue  # a parallel tick won the fire, or the row is gone
                store.create_session(
                    session_id,
                    source="schedule",
                    task_text=str(row["task_text"]),
                    mode="explore",
                    agent_mode="auto",
                    runtime=runtime,
                )
                store.enqueue(session_id, _SCHEDULE_PRIORITY)
                store.add_notification(
                    session_id,
                    "schedule_fired",
                    {"schedule_id": row["id"], "kind": row["kind"], "created_at": _iso(moment)},
                )
        except Exception:
            logger.warning("schedule %s did not fire", schedule_id, exc_info=True)
            continue
        fired.append({"schedule_id": row["id"], "session_id": session_id})
    return fired
