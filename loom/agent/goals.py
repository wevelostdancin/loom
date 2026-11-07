"""Goal state for the round-driver (Task 6a, spec §2.4).

One active goal per session lives in the goal_state fact (append-only, like
every other session fact). The fact is the whole state machine: ``phase`` is
active|complete, ``rounds`` counts the automatic continue turns already
spent, and ``max_rounds`` (LOOM_AGENT_GOAL_ROUNDS, default 32) is the limit
that stops the loop.

take_round claims a round atomically: the goal_state read-modify-write runs
under a module lock, so concurrent drivers can never both claim the same
round and overshoot the round limit.
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Mapping

from loom.server.store import SessionStore

__all__ = [
    "GOAL_PHASES",
    "close",
    "drive_message",
    "get_goal",
    "round_budget",
    "set_active",
    "take_round",
]

#: Goal phases (spec §2.4): the only two the API reports.
GOAL_PHASES = frozenset({"active", "complete"})

#: Default round budget of one goal (env LOOM_AGENT_GOAL_ROUNDS overrides).
DEFAULT_MAX_ROUNDS = 32

#: One goal_state read-modify-write at a time: a round claim must not lose an
#: increment to a concurrent claimant.
_claim_lock = threading.Lock()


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
    max_rounds: int | None = None,
) -> dict:
    """Start (or re-arm) the session's one active goal; return its state.

    An already-active goal is upserted in place: same id, new objective, a
    fresh round budget. A completed goal is history — the next one gets a
    new id.

    Raises:
        ValueError: The objective is empty.
    """
    text = str(objective or "").strip()
    if not text:
        raise ValueError("the goal objective is required")
    current = get_goal(store, session_id)
    goal = {
        "id": str(current["id"])
        if current and current.get("phase") == "active"
        else uuid.uuid4().hex[:12],
        "objective": text,
        "phase": "active",
        "rounds": 0,
        "max_rounds": int(max_rounds) if max_rounds is not None else round_budget(),
    }
    store.set_fact(session_id, "goal_state", goal)
    return goal


def get_goal(store: SessionStore, session_id: str) -> dict | None:
    """The session's latest goal state (any phase), or None."""
    return store.get_fact(session_id, "goal_state")


def close(store: SessionStore, session_id: str) -> dict:
    """Mark the goal complete; a closed goal never auto-drives again.

    Raises:
        ValueError: The session has no goal to close.
    """
    goal = get_goal(store, session_id)
    if goal is None:
        raise ValueError(f"session {session_id} has no goal")
    updated = {**goal, "phase": "complete"}
    store.set_fact(session_id, "goal_state", updated)
    return updated


def take_round(store: SessionStore, session_id: str) -> dict | None:
    """Claim the next automatic round: None when the goal must not continue.

    A round is claimable while the goal is active and its budget is not
    spent; the claimed state is persisted with rounds incremented before the
    caller submits the continue turn. The claim is atomic: two concurrent
    callers can never both read the same round and overshoot the limit.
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
