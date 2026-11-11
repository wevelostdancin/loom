"""Goal state for the round-driver (Task 6a, spec §2.4).

One active goal per session lives in the goal_state fact (append-only, like
every other session fact). The fact is the whole state machine: ``phase`` is
active|paused|complete|blocked, ``rounds`` counts the automatic continue turns already
spent, and ``max_rounds`` (LOOM_AGENT_GOAL_ROUNDS, default 32) is the limit
that stops the loop.

The agent steers that machine through manage_goal
([loom/agent/tools/goal.py](loom/agent/tools/goal.py)): set an objective with
the criteria it will be judged by, checkpoint between rounds, complete, or
block on a human. Checkpoints ride inside goal_state (``checkpoints``: a list
of {at, note, actor}) rather than in a fact of their own: the goal is the one
thing the driver and the status report both read, so one fact keeps them from
disagreeing — and every write here copies the state (``{**goal, ...}``), so a
round claim cannot drop the breadcrumbs the next round needs.

take_round claims a round atomically: the goal_state read-modify-write runs
under a module lock, so concurrent drivers can never both claim the same
round and overshoot the round limit. Only an ``active`` goal can claim a round:
complete and blocked both stop the loop.
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from loom.server.store import SessionStore

__all__ = [
    "GOAL_PHASES",
    "block",
    "checkpoint",
    "close",
    "drive_message",
    "get_goal",
    "pause",
    "resume",
    "round_budget",
    "set_active",
    "take_round",
]

#: Goal phases (spec §2.4): active drives, paused waits for the operator,
#: complete is done, blocked waits for a human. The API reports the phase
#: verbatim.
GOAL_PHASES = frozenset({"active", "paused", "complete", "blocked"})

#: Default round budget of one goal (env LOOM_AGENT_GOAL_ROUNDS overrides).
DEFAULT_MAX_ROUNDS = 32

#: One goal_state read-modify-write at a time: a round claim must not lose an
#: increment to a concurrent claimant.
_claim_lock = threading.Lock()


def _now() -> str:
    """UTC ISO timestamp of one checkpoint or block (audit order, not a clock)."""
    return datetime.now(UTC).isoformat()


def round_budget() -> int:
    """Round limit for a new goal: LOOM_AGENT_GOAL_ROUNDS, default 32.

    An unset or unparsable value falls back to the default; a non-positive
    one is clamped to 1 (a goal always gets at least its first continue).
    """
    raw = os.environ.get("LOOM_AGENT_GOAL_ROUNDS", "").strip()
    try:
        value = int(raw) if raw else DEFAULT_MAX_ROUNDS
    except ValueError:
        value = DEFAULT_MAX_ROUNDS
    return max(1, value)


def set_active(
    store: SessionStore,
    session_id: str,
    objective: str,
    *,
    criteria: Sequence[str] = (),
    max_rounds: int | None = None,
) -> dict:
    """Start (or re-arm) the session's one active goal; return its state.

    A goal still in flight (active or paused) is upserted in place: same id,
    same spent rounds, same round budget and the same checkpoint log — only the
    objective and its criteria change. A re-arm is the agent restating what it
    is working on, not a new plan: resetting the counter there is how a goal
    that ran three rounds showed 0/32 again (manage_goal action="set").
    A completed or blocked goal is history — the next one gets a new id and a
    fresh budget.

    ``criteria`` is what the goal will be judged by; it is stored verbatim, so
    the agent, the status report and the finish decision read the same list.

    Raises:
        ValueError: The objective is empty.
    """
    text = str(objective or "").strip()
    if not text:
        raise ValueError("the goal objective is required")
    wanted = [str(item).strip() for item in criteria]
    # The same lock as take_round: a re-arm must not overwrite a round a
    # concurrent driver claimed between the read and the write.
    with _claim_lock:
        current = get_goal(store, session_id)
        if current is not None and current.get("phase") in {"active", "paused"}:
            goal = {
                **current,
                "objective": text,
                "criteria": [item for item in wanted if item],
                "phase": "active",
            }
        else:
            goal = {
                "id": uuid.uuid4().hex[:12],
                "objective": text,
                "criteria": [item for item in wanted if item],
                "phase": "active",
                "rounds": 0,
                "max_rounds": int(max_rounds) if max_rounds is not None else round_budget(),
                "checkpoints": [],
            }
        store.set_fact(session_id, "goal_state", goal)
    return goal


def get_goal(store: SessionStore, session_id: str) -> dict | None:
    """The session's latest goal state (any phase), or None."""
    return store.get_fact(session_id, "goal_state")


def close(store: SessionStore, session_id: str) -> dict:
    """Mark the goal complete; a closed goal never auto-drives again.

    Idempotent: closing an already complete goal returns its state and writes
    nothing, so a retried complete cannot manufacture audit revisions.

    Raises:
        ValueError: The session has no goal to close.
    """
    goal = get_goal(store, session_id)
    if goal is None:
        raise ValueError(f"session {session_id} has no goal")
    if goal.get("phase") == "complete":
        return goal
    updated = {**goal, "phase": "complete"}
    store.set_fact(session_id, "goal_state", updated)
    return updated


def pause(store: SessionStore, session_id: str) -> dict:
    """Pause an active goal: no new round is claimed until it is resumed.

    A pause is a stop, not a reset: the round budget and the checkpoint log are
    kept, so a resume continues the same goal instead of starting a new one.
    take_round claims only an active goal, so a paused goal never starts another
    automatic turn.

    Raises:
        ValueError: The session has no goal, or its phase is not active.
    """
    with _claim_lock:
        goal = get_goal(store, session_id)
        if goal is None:
            raise ValueError(f"session {session_id} has no goal")
        if goal.get("phase") != "active":
            raise ValueError(
                "goal phase {!r} cannot be paused, expected 'active'".format(goal.get("phase"))
            )
        updated = {**goal, "phase": "paused"}
        store.set_fact(session_id, "goal_state", updated)
    return updated


def resume(store: SessionStore, session_id: str) -> dict:
    """Re-arm a paused goal: the round-driver continues from the next round.

    The spent rounds and the checkpoints are kept, so resuming does not grant a
    fresh budget or lose the breadcrumbs the next round reads.

    Raises:
        ValueError: The session has no goal, or its phase is not paused.
    """
    with _claim_lock:
        goal = get_goal(store, session_id)
        if goal is None:
            raise ValueError(f"session {session_id} has no goal")
        if goal.get("phase") != "paused":
            raise ValueError(
                "goal phase {!r} cannot be resumed, expected 'paused'".format(goal.get("phase"))
            )
        updated = {**goal, "phase": "active"}
        store.set_fact(session_id, "goal_state", updated)
    return updated


def checkpoint(
    store: SessionStore,
    session_id: str,
    note: str,
    *,
    actor: str = "agent",
) -> list[dict]:
    """Append one checkpoint to the goal; return the accumulated list.

    A checkpoint is the agent's own breadcrumb between rounds ("гипотеза A
    проверена, осталась B"): it stops the next round from re-deriving what the
    previous one already settled. It lives in goal_state, so take_round's
    ``{**goal, ...}`` carries it forward instead of losing it on the claim.

    Raises:
        ValueError: The note is empty, or the session has no goal.
    """
    text = str(note or "").strip()
    if not text:
        raise ValueError("the checkpoint note is required")
    # Same lock as take_round: a checkpoint is a goal_state read-modify-write,
    # and an append must never be overwritten by a concurrent round claim.
    with _claim_lock:
        goal = get_goal(store, session_id)
        if goal is None:
            raise ValueError(f"session {session_id} has no goal")
        entries = [dict(entry) for entry in goal.get("checkpoints") or []]
        entries.append({"at": _now(), "note": text, "actor": str(actor or "agent")})
        store.set_fact(session_id, "goal_state", {**goal, "checkpoints": entries})
    return entries


def block(
    store: SessionStore,
    session_id: str,
    reason: str,
    *,
    actor: str = "agent",
) -> dict:
    """Stop the goal for a human decision; the driver never continues it.

    Blocked is not complete: the work is unfinished, but it cannot go on
    without an operator (a missing credential, a scientific choice, a risky
    action). The reason and its author are recorded, so the person who picks
    the session up knows what to answer.

    Raises:
        ValueError: The reason is empty, or the session has no goal.
    """
    text = str(reason or "").strip()
    if not text:
        raise ValueError("the blocked reason is required")
    # The lock makes "blocked stops the driver" a guarantee: a concurrent
    # take_round either claims before the block or reads the blocked phase,
    # never overwrites it with a stale active one.
    with _claim_lock:
        goal = get_goal(store, session_id)
        if goal is None:
            raise ValueError(f"session {session_id} has no goal")
        updated = {
            **goal,
            "phase": "blocked",
            "blocked_reason": {"reason": text, "at": _now(), "actor": str(actor or "agent")},
        }
        store.set_fact(session_id, "goal_state", updated)
    return updated


def take_round(store: SessionStore, session_id: str) -> dict | None:
    """Claim the next automatic round: None when the goal must not continue.

    A round is claimable while the goal is active and its budget is not
    spent; complete and blocked claim nothing. The claimed state is persisted
    with rounds incremented before the caller submits the continue turn. The
    claim is atomic: two concurrent callers can never both read the same round
    and overshoot the limit.
    """
    with _claim_lock:
        goal = get_goal(store, session_id)
        if goal is None or goal.get("phase") != "active":
            return None
        rounds = int(goal.get("rounds") or 0)
        if rounds >= int(goal.get("max_rounds") or 0):
            return None
        updated = {**goal, "rounds": rounds + 1}
        store.set_fact(session_id, "goal_state", updated)
        return updated


def drive_message(goal: Mapping[str, object]) -> str:
    """The continue turn of one round: the goal, carried forward verbatim."""
    return f"Продолжь цель: {goal.get('objective', '')}"
