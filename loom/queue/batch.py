"""Batch container logic — sessions grouped by ``batch_id`` (WP7, §9.1).

A batch is a container of sessions (§9: «сессия — единица работы, batch —
контейнер сессий»): :func:`create_batch` creates one session per
analysis.yaml with ``source='batch'`` and enqueues each with the batch
priority (10 — interactive 0 preempts, §9.2). Aggregation reads the durable
``sessions`` table; cancel stops every unfinished element: pending →
``cancelled`` (dequeued), running → SIGTERM to the live Nextflow process via
[loom/runner/nextflow.py](loom/runner/nextflow.py) (§9.1), waiting_hitl →
``cancelled``.

Retry policy (§9.2): the single automatic retry is the WP4 self-healing loop
inside the run itself; a session that ends ``failed`` after healing is
exhausted stays ``failed`` — no batch-level re-enqueue.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from loom.queue.worker import BATCH_PRIORITY

if TYPE_CHECKING:
    # Annotation only: the queue never imports the server package at runtime.
    from loom.server.runner_service import SessionRunnerService
from loom.store import TERMINAL_STATUSES, SessionStore

__all__ = [
    "Batch",
    "BatchItem",
    "batch_items",
    "batch_summary",
    "cancel_batch",
    "create_batch",
]

#: Statuses that a cancel must not touch (§9.1: cancel the remaining ones).
#: Owned by the store, so done/failed/cancelled AND refused survive a cancel
#: here exactly as they do in SessionRunnerService.cancel_session.
_TERMINAL_STATUSES = TERMINAL_STATUSES


@dataclass
class Batch:
    """A freshly created batch: container id + its session ids (§9.1)."""

    batch_id: str
    session_ids: list[str]


@dataclass
class BatchItem:
    """One batch element: the session it maps to and its lifecycle status."""

    session_id: str
    status: str


def _batch_sessions(store: SessionStore, batch_id: str) -> list[dict]:
    """All sessions of a batch, oldest first (queue order, §11)."""
    return store.get_sessions_by_batch(batch_id)


def create_batch(
    store: SessionStore,
    analysis_yamls: Sequence[str],
    *,
    priority: int = BATCH_PRIORITY,
    modes: Sequence[str] | None = None,
    pipelines: Sequence[str | None] | None = None,
    actor: str | None = None,
) -> Batch:
    """Create one session per analysis.yaml and enqueue it (§9.1).

    Args:
        store: Durable session store (§11).
        analysis_yamls: Raw analysis.yaml payloads (validated by the caller —
            the API endpoint parses each one and rejects invalid input, §9.3).
        priority: Queue priority for the batch sessions (§9.2: 10).

    Returns:
        The batch id and the created session ids, in submission order.

    """
    batch_id = uuid.uuid4().hex
    entries = [(uuid.uuid4().hex, analysis_yaml) for analysis_yaml in analysis_yamls]
    # One transaction: a mid-batch failure must not leave sessions queued under
    # a batch id the client never received.
    store.create_batch_sessions(
        entries,
        batch_id=batch_id,
        priority=priority,
        modes=list(modes) if modes is not None else None,
        pipelines=list(pipelines) if pipelines is not None else None,
        actor=actor,
    )
    return Batch(batch_id=batch_id, session_ids=[session_id for session_id, _ in entries])


def batch_summary(store: SessionStore, batch_id: str) -> dict | None:
    """Aggregate lifecycle status of a batch (§9.1: counts per status).

    Returns:
        ``{"batch_id", "total", "counts"}`` with counts keyed by status, or
        ``None`` when the batch does not exist (the API maps that to 404).

    """
    sessions = _batch_sessions(store, batch_id)
    if not sessions:
        return None
    counts = Counter(s["status"] for s in sessions)
    return {
        "batch_id": batch_id,
        "total": len(sessions),
        "counts": dict(sorted(counts.items())),
    }


def batch_items(store: SessionStore, batch_id: str) -> list[BatchItem] | None:
    """List the elements of a batch with their session ids (§9.1).

    Returns:
        Items in submission order, or ``None`` when the batch does not exist.

    """
    sessions = _batch_sessions(store, batch_id)
    if not sessions:
        return None
    return [BatchItem(session_id=s["session_id"], status=s["status"]) for s in sessions]


def cancel_batch(
    store: SessionStore,
    service: SessionRunnerService,
    batch_id: str,
) -> dict | None:
    """Cancel every unfinished element of a batch (§9.1).

    Pending elements are dequeued and marked ``cancelled``; running elements
    get SIGTERM to their live Nextflow process (via
    :meth:`SessionRunnerService.cancel_session`); ``waiting_hitl`` elements
    are cancelled too. Terminal elements
    (``done``/``failed``/``cancelled``) are left untouched.

    Args:
        store: Durable session store (§11).
        service: Session runner service owning the live runs (WP2).
        batch_id: Batch to cancel.

    Returns:
        ``{"batch_id", "cancelled"}`` with the number of elements cancelled,
        or ``None`` when the batch does not exist (the API maps that to 404).

    """
    sessions = _batch_sessions(store, batch_id)
    if not sessions:
        return None
    cancelled = 0
    for session in sessions:
        if session["status"] in _TERMINAL_STATUSES:
            continue
        service.cancel_session(session["session_id"])
        cancelled += 1
    return {"batch_id": batch_id, "cancelled": cancelled}
