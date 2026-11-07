"""Hybrid event bus — durable store + in-process live fan-out (WP3, §8).

Every session event (graph steps, trace deltas, HITL requests, verdicts,
errors, done) is written through :meth:`SessionStore.append_event`, which
assigns a monotonic per-session ``seq``. The SSE endpoint replays history
from the store (``Last-Event-ID`` semantics) and then follows live events.

Live delivery uses per-subscriber ``queue.Queue`` objects fed by
:meth:`EventBus.publish`. If a subscriber has no live queue (e.g. the
process restarted and only the store survived), the SSE generator falls
back to polling the store — the hybrid design keeps the stream correct in
both cases (§8).
"""

from __future__ import annotations

import json
import queue
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from loom.server.store import SessionStore

__all__ = ["EventBus", "format_sse"]

#: Event kinds published on the bus (§8). ``verdict``/``report`` payloads are
#: stubs until WP5/WP6 land; the kinds are reserved now.
EVENT_KINDS = (
    "stage",
    "agent_step",
    "pipeline_progress",
    "intervention",  # WP4 self-healing intervention record (§2.6)
    "hitl_pending",
    "profile_report",  # docs/agent-auto.md §3.2: the human-readable profile
    "verdict",
    "error",
    # A truthful warning (a run accepted without an exit code is not success).
    "warning",
    "done",
    # Streaming answer chunks (spec §1.1): ephemeral in the UI, journal rows
    # here so the stream survives an SSE drop; the final settles one message.
    "answer_delta",
    # Recovery narrative (spec section 4.6): what a restart found and settled.
    "recovery_started",
    "recovery_adopted",
    "recovery_resumed",
    "recovery_hitl",
)

#: Seconds between store polls for subscribers without a live queue.
_POLL_INTERVAL_S = 0.5

#: Seconds between SSE keep-alive comments (§8: ~15).
HEARTBEAT_INTERVAL_S = 15.0


@dataclass
class Event:
    """One session event as stored and streamed (§8).

    Attributes:
        session_id: Session identifier.
        seq: Monotonic per-session sequence number (SSE ``id:``).
        kind: One of :data:`EVENT_KINDS`.
        payload: Decoded JSON payload.
        created_at: ISO-8601 UTC timestamp of the store write.

    """

    session_id: str
    seq: int
    kind: str
    payload: dict[str, Any]
    created_at: str


def format_sse(event: Event) -> str:
    """Render one event as an SSE chunk: ``id``/``event``/``ts``/``data`` (§8).

    ``ts`` carries the store timestamp so a live stream and a journal replay
    render the same transcript (timestamps and step durations).
    """
    timestamp = f"ts: {event.created_at}\n" if event.created_at else ""
    return (
        f"id: {event.seq}\n"
        f"event: {event.kind}\n"
        f"{timestamp}"
        f"data: {json.dumps(event.payload, ensure_ascii=False)}\n\n"
    )


class EventBus:
    """Durable + live event bus on top of :class:`SessionStore` (WP3, §8).

    Writes always go to the store (durable, replayable). Live subscribers get
    an in-process queue; the SSE generator merges replay + live and falls
    back to store polling when no queue is attached.

    Args:
        store: The session store owning the ``events`` table.

    """

    def __init__(self, store: SessionStore) -> None:
        self._store = store
        self._lock = threading.Lock()
        self._subscribers: dict[str, list[queue.Queue[Event]]] = {}

    def publish(self, session_id: str, kind: str, payload: dict[str, Any]) -> Event:
        """Append an event to the store and fan it out to live subscribers.

        Args:
            session_id: Session identifier.
            kind: One of :data:`EVENT_KINDS`.
            payload: JSON-serializable event payload.

        Returns:
            The stored :class:`Event` (with its assigned ``seq``).

        """
        created_at = datetime.now(UTC).isoformat()
        seq = self._store.append_event(session_id, kind, json.dumps(payload, ensure_ascii=False))
        event = Event(
            session_id=session_id,
            seq=seq,
            kind=kind,
            payload=payload,
            created_at=created_at,
        )
        with self._lock:
            queues = list(self._subscribers.get(session_id, ()))
        for q in queues:
            q.put(event)
        return event

    def subscribe(self, session_id: str) -> queue.Queue[Event]:
        """Attach a live queue for ``session_id``; returns it (unsub via :meth:`unsubscribe`)."""
        q: queue.Queue[Event] = queue.Queue()
        with self._lock:
            self._subscribers.setdefault(session_id, []).append(q)
        return q

    def unsubscribe(self, session_id: str, q: queue.Queue[Event]) -> None:
        """Detach a previously subscribed queue (idempotent)."""
        with self._lock:
            queues = self._subscribers.get(session_id)
            if queues and q in queues:
                queues.remove(q)
            if queues is not None and not queues:
                self._subscribers.pop(session_id, None)

    def replay(self, session_id: str, after_seq: int = 0) -> list[Event]:
        """Return stored events with ``seq > after_seq`` in ascending order (§8)."""
        rows = self._store.get_events(session_id, after_seq=after_seq)
        return [
            Event(
                session_id=row["session_id"],
                seq=row["seq"],
                kind=row["kind"],
                payload=json.loads(row["payload"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def stream(
        self,
        session_id: str,
        after_seq: int = 0,
        stop: Callable[[], bool] | None = None,
        live: bool = True,
    ) -> Iterator[Event | None]:
        """Merge replay + live delivery into one ordered event iterator (§8).

        First yields the stored replay (``seq > after_seq``), then follows
        live events from the subscriber queue. When ``live`` is ``False`` (or
        the process restarted without queues), falls back to polling the
        store every :data:`_POLL_INTERVAL_S` seconds.

        Args:
            session_id: Session identifier.
            after_seq: Replay cursor (SSE ``Last-Event-ID``).
            stop: Optional stop condition checked between waits; when it
                returns ``True`` the iterator is exhausted.
            live: Attach a live queue for low-latency delivery.

        Yields:
            :class:`Event` instances, or ``None`` as a heartbeat tick when no
            event arrived within :data:`HEARTBEAT_INTERVAL_S`.

        """
        should_stop = stop or (lambda: False)
        last_seq = after_seq
        q: queue.Queue[Event] | None = None
        try:
            # Subscribe BEFORE replaying: events published in the gap between
            # the replay query and the subscription would otherwise be lost,
            # and the next live event would silently skip their seq.
            if live:
                q = self.subscribe(session_id)
            for event in self.replay(session_id, after_seq):
                last_seq = event.seq
                yield event
            while not should_stop():
                next_event = self._next_event(session_id, q, last_seq)
                if next_event is None:
                    yield None  # heartbeat tick
                    continue
                last_seq = next_event.seq
                yield next_event
            # Final drain: the terminal event is always published BEFORE the
            # terminal status (runner_service), so anything still undelivered
            # (e.g. stuck in the live queue) is flushed from the store here.
            while True:
                remaining = self.replay(session_id, after_seq=last_seq)
                if not remaining:
                    break
                for event in remaining:
                    last_seq = event.seq
                    yield event
        finally:
            if q is not None:
                self.unsubscribe(session_id, q)

    def _next_event(
        self,
        session_id: str,
        q: queue.Queue[Event] | None,
        last_seq: int,
    ) -> Event | None:
        """Wait for the next event; ``None`` on heartbeat timeout.

        Live queue first (blocking up to the heartbeat interval); if nothing
        arrives, poll the store — this covers events published without a
        queue (other process / restart) and missed deliveries.
        """
        deadline = time.monotonic() + HEARTBEAT_INTERVAL_S
        while time.monotonic() < deadline:
            if q is not None:
                try:
                    event = q.get(timeout=_POLL_INTERVAL_S)
                except queue.Empty:
                    pass
                else:
                    if event.seq > last_seq:
                        return event
                    # T10.7: the live queue may re-deliver an event that was
                    # already replayed from the store (published between the
                    # replay and the subscribe). Drop the stale duplicate and
                    # fall through to the store poll.
            stored = self.replay(session_id, after_seq=last_seq)
            if stored:
                return stored[0]
            if q is None:
                time.sleep(_POLL_INTERVAL_S)
        return None
