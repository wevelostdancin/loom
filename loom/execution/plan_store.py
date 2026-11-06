"""Immutable plan revisions in the durable store (spec §4.3).

A plan is written before the first RunRecord and never rewritten. Saving a plan
inserts its exact body plus switches the session's active pointer in ONE
transaction; a new revision cannot be activated while the session has an open
run (healing therefore runs after the previous PlanRun returned).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from loom.execution.models import OPEN_RUN_STATES, ExecutionPlan, canonical_json
from loom.server.store import SessionStore

__all__ = ["PlanConflict", "PlanNotFound", "PlanStore", "PlanStoreError"]


class PlanStoreError(RuntimeError):
    """Base class for plan persistence failures."""


class PlanConflict(PlanStoreError):
    """A save would rewrite history or activate a plan at the wrong time."""


class PlanNotFound(PlanStoreError, LookupError):
    """The requested plan, revision or session is not stored."""


def _now() -> str:
    """Current time as an ISO-8601 UTC string."""
    return datetime.now(UTC).isoformat()


def _open_run_count(conn: Any, session_id: str) -> int:
    states = sorted(state.value for state in OPEN_RUN_STATES)
    placeholders = ", ".join("?" for _ in states)
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM runs WHERE session_id = ? AND state IN ({placeholders})",
        (session_id, *states),
    ).fetchone()
    return int(row["n"])


class PlanStore:
    """Persist and load immutable ExecutionPlan revisions.

    Args:
        store: The durable SessionStore whose connection and lock own the data.

    """

    def __init__(self, store: SessionStore) -> None:
        self._store = store

    def save(self, plan: ExecutionPlan) -> str:
        """Insert the plan and activate it atomically; return its plan_id.

        The body is re-verified before writing (a mutated plan is refused) and
        is stored as canonical JSON. Re-saving the currently active
        (plan_id, revision) is idempotent. A revision that is already stored
        but no longer active (superseded by a later replan) is rejected rather
        than reactivated, so the active pointer never moves backwards.

        Raises:
            PlanNotFound: The session row does not exist.
            PlanConflict: A different body exists for the same (plan_id,
                revision), the stored revision is superseded, the session has
                open RunRecords, or the revision does not advance the active
                one.

        """
        plan.verify_integrity()
        body = canonical_json(plan.model_dump(mode="json"))
        with self._store.write_transaction() as conn:
            session = conn.execute(
                "SELECT active_plan_id, active_plan_revision FROM sessions WHERE session_id = ?",
                (plan.session_id,),
            ).fetchone()
            if session is None:
                raise PlanNotFound(f"unknown session: {plan.session_id}")

            existing = conn.execute(
                "SELECT session_id, plan_hash, body_json FROM plans"
                " WHERE plan_id = ? AND revision = ?",
                (plan.plan_id, plan.revision),
            ).fetchone()
            if existing is not None:
                if (
                    existing["session_id"] != plan.session_id
                    or existing["plan_hash"] != plan.plan_hash
                    or existing["body_json"] != body
                ):
                    raise PlanConflict(
                        f"plan {plan.plan_id} revision {plan.revision} already exists"
                        " with a different body"
                    )
                if (
                    session["active_plan_id"] == plan.plan_id
                    and session["active_plan_revision"] == plan.revision
                ):
                    # The already-active exact revision: idempotent.
                    return plan.plan_id
                raise PlanConflict(
                    f"plan {plan.plan_id} revision {plan.revision} is stored but"
                    " superseded; refusing to reactivate an older revision"
                )

            if _open_run_count(conn, plan.session_id) > 0:
                raise PlanConflict(
                    f"session {plan.session_id} has open RunRecords;"
                    " a new plan revision cannot be activated yet"
                )
            active_revision = session["active_plan_revision"]
            if active_revision is not None and plan.revision <= int(active_revision):
                raise PlanConflict(
                    f"revision {plan.revision} does not advance the active revision"
                    f" {active_revision} of session {plan.session_id}"
                )

            conn.execute(
                "INSERT INTO plans (plan_id, session_id, revision, plan_hash, body_json,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (plan.plan_id, plan.session_id, plan.revision, plan.plan_hash, body, _now()),
            )
            conn.execute(
                "UPDATE sessions SET active_plan_id = ?, active_plan_revision = ?,"
                " updated_at = ? WHERE session_id = ?",
                (plan.plan_id, plan.revision, _now(), plan.session_id),
            )
        return plan.plan_id

    def load(self, plan_id: str, revision: int) -> ExecutionPlan:
        """Load one stored revision and re-verify its sealed identity.

        Raises:
            PlanNotFound: No such (plan_id, revision).
            ValueError: The row is corrupt or its hash does not match the body.

        """
        with self._store.locked() as conn:
            row = conn.execute(
                "SELECT session_id, plan_hash, body_json FROM plans"
                " WHERE plan_id = ? AND revision = ?",
                (plan_id, revision),
            ).fetchone()
        if row is None:
            raise PlanNotFound(f"unknown plan {plan_id} revision {revision}")
        plan = _decode_plan(row["body_json"], plan_id, revision)
        if plan.plan_hash != row["plan_hash"]:
            raise ValueError(
                f"plan_hash mismatch for {plan_id} revision {revision}:"
                " the stored body was modified"
            )
        if plan.session_id != row["session_id"]:
            raise ValueError(
                f"stored plan {plan_id} revision {revision} belongs to another session"
            )
        return plan

    def revisions_for_session(self, session_id: str) -> list[ExecutionPlan]:
        """Every stored revision of a session, oldest revision first.

        Provenance must be able to name the plan body behind every RunRecord,
        including a repair revision that is no longer active. Each body is
        re-verified against its stored hash, so a tampered row is refused here
        instead of entering an audit artifact.

        Raises:
            ValueError: A stored row is corrupt or its hash does not match.

        """
        with self._store.locked() as conn:
            rows = conn.execute(
                "SELECT plan_id, revision, plan_hash, body_json FROM plans"
                " WHERE session_id = ? ORDER BY revision, plan_id",
                (session_id,),
            ).fetchall()
        plans: list[ExecutionPlan] = []
        for row in rows:
            plan_id = str(row["plan_id"])
            revision = int(row["revision"])
            plan = _decode_plan(row["body_json"], plan_id, revision)
            if plan.plan_hash != row["plan_hash"]:
                raise ValueError(
                    f"plan_hash mismatch for {plan_id} revision {revision}:"
                    " the stored body was modified"
                )
            plans.append(plan)
        return plans

    def active_for_session(self, session_id: str) -> ExecutionPlan | None:
        """Load the activated revision (not merely the newest stored row)."""
        with self._store.locked() as conn:
            row = conn.execute(
                "SELECT p.body_json, p.plan_hash FROM sessions AS s"
                " JOIN plans AS p"
                "   ON p.plan_id = s.active_plan_id"
                "  AND p.revision = s.active_plan_revision"
                " WHERE s.session_id = ?",
                (session_id,),
            ).fetchone()
        if row is None:
            return None
        plan = _decode_plan(row["body_json"], None, None)
        if plan.plan_hash != row["plan_hash"]:
            raise ValueError(f"active plan of session {session_id} does not match its stored hash")
        return plan


def _decode_plan(body_json: str, plan_id: str | None, revision: int | None) -> ExecutionPlan:
    """Parse a stored body, turning corruption into a clear ValueError."""
    try:
        payload = json.loads(body_json)
        plan = ExecutionPlan.model_validate(payload)
    except (json.JSONDecodeError, ValueError) as exc:
        label = f"{plan_id} revision {revision}" if plan_id is not None else "active plan"
        raise ValueError(f"stored plan {label} is corrupt: {exc}") from exc
    if plan_id is not None and (plan.plan_id != plan_id or plan.revision != revision):
        raise ValueError(f"stored plan row {plan_id} revision {revision} does not match its body")
    return plan
