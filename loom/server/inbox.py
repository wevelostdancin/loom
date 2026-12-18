"""HITL inbox: runs waiting for a human.

A paused run with nobody watching is the pilot's quiet failure mode. The inbox
is a first-class list: every item carries its age, and the badge on the rail
counts what waits for a human.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from loom.core.hitl import interaction_type_of
from loom.store import SessionStore

__all__ = ["inbox_items"]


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


def inbox_items(store: SessionStore) -> list[dict]:
    """Waiting-for-human runs, oldest first, with their age."""
    items: list[dict] = []
    for row in store.list_hitl_inbox():
        age = _age_hours(row.get("waiting_since"))
        content = _decode(row.get("pending_content"))
        items.append(
            {
                "session_id": row["session_id"],
                "status": row["status"],
                "mode": row.get("mode"),
                "task_text": row.get("task_text"),
                "actor": row.get("actor"),
                "pending_type": row.get("pending_type"),
                # A notice is a fact, not a decision: it can be dismissed and
                # never counts as "waiting for me".
                "notification_id": row.get("notification_id"),
                "interaction_type": interaction_type_of(
                    str(row.get("pending_type") or ""), content
                ).value,
                "content": content,
                "waiting_since": row.get("waiting_since"),
                "age_hours": round(age, 2),
            }
        )
    return items
