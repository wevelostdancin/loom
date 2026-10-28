"""HITL inbox and timeout policy for the pilot.

A paused run with nobody watching is the pilot's quiet failure mode. The inbox
is a first-class list, every item carries its age and escalation state, and an
optional worker sweep can cancel runs that exceeded the configured limit.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from loom.core.config import LoomConfig
from loom.core.hitl import interaction_type_of
from loom.server.store import SessionStore

__all__ = ["enforce_hitl_timeouts", "inbox_items"]


def _age_hours(stamp: str | None) -> float:
    if not stamp:
        return 0.0
    try:
        then = datetime.fromisoformat(stamp)
    except ValueError:
        return 0.0
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    return max(0.0, (datetime.now(UTC) - then).total_seconds() / 3600.0)


def _decode(raw: Any) -> Any:
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def inbox_items(store: SessionStore, config: LoomConfig) -> list[dict]:
    """Waiting-for-human runs, oldest first, with age and escalation state."""
    items: list[dict] = []
    for row in store.list_hitl_inbox():
        age = _age_hours(row.get("waiting_since"))
        if age >= config.hitl_timeout_hours:
            escalation = "overdue"
        elif age >= config.hitl_reminder_hours:
            escalation = "reminder"
        else:
            escalation = "ok"
        content = _decode(row.get("pending_content"))
        items.append(
            {
                "session_id": row["session_id"],
                "status": row["status"],
                "mode": row.get("mode"),
                "task_text": row.get("task_text"),
                "actor": row.get("actor"),
                "pending_type": row.get("pending_type"),
                "interaction_type": interaction_type_of(
                    str(row.get("pending_type") or ""), content
                ).value,
                "content": content,
                "waiting_since": row.get("waiting_since"),
                "age_hours": round(age, 2),
                "escalation": escalation,
            }
        )
    return items


def enforce_hitl_timeouts(
    store: SessionStore, service: Any, config: LoomConfig, *, actor: str | None = None
) -> list[str]:
    """Cancel waiting runs older than the configured limit (off by default).

    Returns:
        Session ids that were cancelled.
    """
    limit = config.hitl_auto_cancel_hours
    if not limit or limit <= 0:
        return []
    cancelled: list[str] = []
    for item in inbox_items(store, config):
        if item["age_hours"] < limit:
            continue
        session_id = str(item["session_id"])
        try:
            service.cancel_session(session_id)
        except Exception:
            continue
        store.add_audit(
            actor or config.actor,
            "hitl.timeout_cancel",
            session_id,
            f"age_hours={item['age_hours']} pending={item['pending_type']}",
        )
        cancelled.append(session_id)
    return cancelled
