# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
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

High-frequency stream chunks take the other channel:
:meth:`EventBus.publish_ephemeral` fans a frame out to the live queues but
never writes it to the store. Answer deltas therefore stay out of the journal
and the export (the settled ``assistant`` message is the durable record), so
a stream no longer grows the event table by ~20 rows a second and a reload
replays messages instead of chunks. The trade is explicit: only the store is
shared between processes, so a subscriber in another process does not see the
ephemeral frames — the settled text still reaches it through the journal.
"""

from __future__ import annotations

import json
import queue
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from loom.store import SessionStore

__all__ = ["EventBus", "Replay", "format_sse"]

#: Event kinds published on the bus (§8). ``verdict``/``report`` payloads are
#: stubs until WP5/WP6 land; the kinds are reserved now. The synthetic
#: ``notification`` kind is never stored: the global stream emits it for a
#: notifications row so the badge wakes without a journal event.
EVENT_KINDS = (
    "stage",
    "agent_step",
    "pipeline_progress",
    # The compiled plan (steps, pipelines, dependencies): the inspector draws
    # the macro structure from it and pipeline_progress moves its rows.
    "plan_compiled",
    "intervention",  # WP4 self-healing intervention record (§2.6)
    "hitl_pending",
    # The gate was answered (operator, another tab, or the Auto preset): the
    # badge and the transcript must stop showing a question nobody can answer.
    "hitl_resolved",
    "profile_report",  # docs/agent-auto.md §3.2: the human-readable profile
    "verdict",
    "error",
    # A truthful warning (a run accepted without an exit code is not success).
    "warning",
    "done",
    # Streaming answer chunks (spec §1.1): live-only, never journal rows
    # (EventBus.publish_ephemeral); the settled assistant message is what a
    # reload replays.
    "answer_delta",
    # Recovery narrative (spec section 4.6): what a restart found and settled.
    "recovery_started",
    "recovery_adopted",
    "recovery_resumed",
    "recovery_hitl",
    # The closing attachment summary of an agent session (spec §8.4): what it
    # fixed in the corpus, or the explicit "не удалось зафиксировать" line.
    "corpus_summary",
    # The model's commentary for a turn that also calls tools: its words are a
    # chat message of their own, published before the first tool starts so the
    # streamed text does not vanish when a tool call begins.
    "assistant",
    # The operator's own message (POST /messages or /steer): a turn in the
    # conversation, published once the service accepted it.
    "user_message",
    # A call that is about to execute: the step is on screen while it runs,
    # instead of appearing only when its result lands.
    "tool_started",
)

#: Seconds between store polls for subscribers without a live queue.
_POLL_INTERVAL_S = 0.5

#: Synthetic event kind (never stored): the client's cursor fell behind the
#: store, so the SSE stream announces the gap instead of silently replaying
#: from a later seq. Payload: {from_seq, earliest_seq, epoch}.
REPLAY_GAP_KIND = "replay_gap"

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
        ephemeral: True for a live-only frame: the store holds no row for it,
            and seq is the last durable seq of the session (the SSE cursor
            must never move past an event the store cannot replay).

    """

    session_id: str
    seq: int
    kind: str
    payload: dict[str, Any]
    created_at: str
    ephemeral: bool = False


class Replay(list[Event]):
    """One replay page plus its cursor-contiguity metadata (§8).

    A plain list for every existing caller (iteration, indexing, equality),
    carrying three extra facts:

    Attributes:
        truncated: True when the store no longer holds the events right after
            the requested cursor — the client must refetch a snapshot.
        earliest_seq: Earliest seq still stored for the session (None if the
            session has no events).
        epoch: Token of the bus that served the page; a changed epoch means
            the process (and its in-memory state) restarted.

    """

    def __init__(
        self,
        events: Iterable[Event],
        *,
        truncated: bool,
        earliest_seq: int | None,
        epoch: str,
    ) -> None:
        super().__init__(events)
        self.truncated = truncated
        self.earliest_seq = earliest_seq
        self.epoch = epoch


def format_sse(event: Event, epoch: str | None = None) -> str:
    """Render one event as an SSE chunk: ``id``/``event``/``epoch``/``ts``/``data`` (§8).

    ``ts`` carries the store timestamp so a live stream and a journal replay
    render the same transcript (timestamps and step durations). ``epoch`` is
    the bus token: a reconnecting client compares it with the one it saw and
    refetches when the process restarted.
    """
    timestamp = f"ts: {event.created_at}\n" if event.created_at else ""
    epoch_field = f"epoch: {epoch}\n" if epoch else ""
    return (
        f"id: {event.seq}\n"
        f"event: {event.kind}\n"
        f"{epoch_field}"
        f"{timestamp}"
        f"data: {json.dumps(event.payload, ensure_ascii=False)}\n\n"
    )


#: Depth of a global subscriber queue. The badge needs the newest state, not
#: a complete history: the client refetches the inbox on any frame.
_GLOBAL_QUEUE_SIZE = 256

#: Bound of one session subscriber's live queue.
#:
#: Durable frames are also replayed from the store, so dropping one here
#: costs nothing: the stream's cursor re-reads it on the next poll. Ephemeral
#: frames (answer deltas) are live-only and may be lost -- a wedged client
#: must not grow the process or, worse, block the publisher (2026-11-12
#: audit: the session queue was unbounded while the global one was not).
_SESSION_QUEUE_SIZE = _GLOBAL_QUEUE_SIZE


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
        # One list for every global subscriber (the inbox badge stream).
        self._global_subscribers: list[queue.Queue[Event]] = []
        # Per-process epoch: every frame carries it, so a reconnecting client
        # can tell a restart (new epoch → refetch the snapshot) from a quiet
        # stream (same epoch → the cursor is still meaningful).
        self.epoch: str = uuid.uuid4().hex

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
        self._fan_out(event)
        return event

    def publish_ephemeral(self, session_id: str, kind: str, payload: dict[str, Any]) -> Event:
        """Fan one event out to live subscribers WITHOUT writing it to the store.

        Streaming answer chunks arrive ~20 times a second per session; stored,
        they grew the journal (and every export) until the client's event cap
        was reached within minutes. An ephemeral frame is delivered to the live
        queues exactly like a stored one, but it is never replayed: after a
        reload the client renders the settled assistant message instead.

        The frame keeps the SSE shape. Its seq is the last durable seq of the
        session, so the id: field can never move the client's cursor past an
        event the store does not hold. A subscriber in another process does not
        see these frames — only the store is shared, and that is the trade.

        Args:
            session_id: Session identifier.
            kind: Event kind (live-only kinds such as answer_delta).
            payload: JSON-serializable event payload.

        Returns:
            The ephemeral Event (ephemeral=True).

        """
        created_at = datetime.now(UTC).isoformat()
        event = Event(
            session_id=session_id,
            seq=self._store.max_event_seq(session_id),
            kind=kind,
            payload=payload,
            created_at=created_at,
            ephemeral=True,
        )
        self._fan_out(event)
        return event

    def _fan_out(self, event: Event) -> None:
        """Deliver one event to the live session queues and the inbox queues."""
        with self._lock:
            queues = list(self._subscribers.get(event.session_id, ()))
            inbox_queues = list(self._global_subscribers) if event.kind in self.INBOX_KINDS else []
        for q in queues:
            try:
                q.put_nowait(event)
            except queue.Full:
                # Drop the oldest, never block the publisher: a subscriber
                # that stopped reading must not stall the run (durable frames
                # come back through the store cursor on the next poll).
                with suppress(queue.Empty):
                    q.get_nowait()
                with suppress(queue.Full):
                    q.put_nowait(event)
        for q in inbox_queues:
            try:
                q.put_nowait(event)
            except queue.Full:
                # Drop the OLDEST: the newest state is what the badge needs.
                with suppress(queue.Empty):
                    q.get_nowait()
                with suppress(queue.Full):
                    q.put_nowait(event)

    #: Kinds a global subscriber needs: the inbox badge changes on exactly
    #: these, and the per-session stream is not open for other sessions.
    #: hitl_resolved matters as much as hitl_pending: without it a second tab
    #: keeps showing a gate somebody else already answered.
    INBOX_KINDS = frozenset({"hitl_pending", "hitl_resolved", "done", "error", "verdict"})

    def subscribe_all(self) -> queue.Queue[Event]:
        """Attach a queue receiving the inbox-worthy events of EVERY session.

        Bounded: a client that stops reading (a wedged proxy) must not grow
        the process by the events of every session. A dropped frame is safe —
        the badge refetches the inbox on the next one.
        """
        q: queue.Queue[Event] = queue.Queue(maxsize=_GLOBAL_QUEUE_SIZE)
        with self._lock:
            self._global_subscribers.append(q)
        return q

    def unsubscribe_all(self, q: queue.Queue[Event]) -> None:
        """Detach a global queue (idempotent)."""
        with self._lock:
            if q in self._global_subscribers:
                self._global_subscribers.remove(q)

    def stream_global(self, stop: Callable[[], bool] | None = None) -> Iterator[Event | None]:
        """Inbox events across sessions, from the live queue and the store.

        The queue only sees events published by THIS process. In the split
        api/worker deployment a gate opened by the worker never reached the
        API's badge, so the inbox stayed stale until its slow poll. The store
        cursor (SQLite rowid) is shared by every process, so the stream polls
        it next to the queue: live frames stay instant, cross-process frames
        arrive within one poll interval.
        """
        should_stop = stop or (lambda: False)
        # The cursors must be read BEFORE subscribing: an event written between
        # the subscription and the cursor read is in neither the queue nor the
        # cursor's future, so it would never be delivered.
        last_rowid = self._store.max_event_rowid()
        last_notification_id = self._store.max_notification_id()
        last_cursor = self._store.event_row_identity(last_rowid) if last_rowid else None
        q = self.subscribe_all()
        last_seq: dict[str, int] = {}
        last_heartbeat = time.monotonic()
        try:
            while not should_stop():
                delivered = False
                # Same-process publish: deliver without waiting for the poll.
                try:
                    event = q.get(timeout=_POLL_INTERVAL_S)
                except queue.Empty:
                    pass
                else:
                    if event.seq > last_seq.get(event.session_id, 0):
                        last_seq[event.session_id] = event.seq
                        yield event
                        delivered = True
                # Other processes (worker) publish into the same store.
                rows = self._store.events_after_rowid(last_rowid)
                if (
                    not rows
                    and last_cursor is not None
                    and self._store.event_row_identity(last_rowid) != last_cursor
                ):
                    # A deleted session rewinds the rowid and the next insert
                    # reuses it: restart from the beginning and let the
                    # per-session seq filter drop what was already delivered.
                    last_rowid, last_cursor = 0, None
                    rows = self._store.events_after_rowid(0)
                for row in rows:
                    # The page is unfiltered so the cursor moves past every row
                    # read, including the ones the badge ignores (a kind filter
                    # in SQL would rescan the tail on every poll). Skipping a
                    # frame is harmless: the client refetches the inbox.
                    last_rowid = int(row["event_rowid"])
                    last_cursor = (str(row["session_id"]), int(row["seq"]))
                    if str(row["kind"]) not in self.INBOX_KINDS:
                        continue
                    session_id = str(row["session_id"])
                    seq = int(row["seq"])
                    # A per-session seq is allocated at append and monotonic, so
                    # an already-seen seq is a duplicate (a live frame the poll
                    # re-read after a cursor reset), never a newer event.
                    if seq <= last_seq.get(session_id, 0):
                        continue
                    last_seq[session_id] = seq
                    yield Event(
                        session_id=session_id,
                        seq=seq,
                        kind=str(row["kind"]),
                        payload=json.loads(row["payload"]),
                        created_at=str(row["created_at"]),
                    )
                    delivered = True
                # A notice (job done, schedule fired) is a table row, not a
                # journal event: the badge still has to wake for it.
                for notice in self._store.notifications_after(last_notification_id):
                    last_notification_id = max(last_notification_id, int(notice["id"]))
                    yield Event(
                        session_id=str(notice["session_id"]),
                        seq=0,
                        kind="notification",
                        payload={
                            "id": int(notice["id"]),
                            "kind": str(notice["kind"]),
                        },
                        created_at=str(notice["created_at"]),
                    )
                    delivered = True
                if not delivered and time.monotonic() - last_heartbeat >= HEARTBEAT_INTERVAL_S:
                    last_heartbeat = time.monotonic()
                    yield None
        finally:
            self.unsubscribe_all(q)

    def subscribe(self, session_id: str) -> queue.Queue[Event]:
        """Attach a live queue for ``session_id``; returns it (unsub via :meth:`unsubscribe`).

        Bounded, like the global queue: a client that stops reading loses the
        oldest frames instead of growing the process (durable ones are replayed
        from the store, so the stream recovers).
        """
        q: queue.Queue[Event] = queue.Queue(maxsize=_SESSION_QUEUE_SIZE)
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

    def replay(self, session_id: str, after_seq: int = 0) -> Replay:
        """Return stored events with ``seq > after_seq`` plus continuity metadata (§8).

        ``truncated`` flag is true only when the
        cursor is real but the store no longer holds the events right after it
        — ``earliest_seq > after_seq + 1``. An empty tail behind a contiguous
        cursor stays ``truncated=False``, so a client can tell a gap from
        silence. A full replay (``after_seq=0``) is never truncated.
        """
        rows = self._store.get_events(session_id, after_seq=after_seq)
        events = [
            Event(
                session_id=row["session_id"],
                seq=row["seq"],
                kind=row["kind"],
                payload=json.loads(row["payload"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]
        if after_seq <= 0:
            # Full replay: the first event is the earliest stored seq, so no
            # extra query is needed and the cursor cannot be behind the store.
            earliest = events[0].seq if events else None
            truncated = False
        else:
            earliest = self._store.earliest_event_seq(session_id)
            truncated = earliest is not None and earliest > after_seq + 1
        return Replay(events, truncated=truncated, earliest_seq=earliest, epoch=self.epoch)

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
            page = self.replay(session_id, after_seq)
            if page.truncated:
                # The cursor fell behind the store: say so once, explicitly,
                # then follow the live stream. The synthetic event carries the
                # client's own cursor as its id, so it never claims to be an
                # event the client has not seen.
                yield Event(
                    session_id=session_id,
                    seq=after_seq,
                    kind=REPLAY_GAP_KIND,
                    payload={
                        "from_seq": after_seq,
                        "earliest_seq": page.earliest_seq,
                        "epoch": page.epoch,
                    },
                    created_at=datetime.now(UTC).isoformat(),
                )
            for event in page:
                last_seq = event.seq
                yield event
            while not should_stop():
                batch = self._next_events(session_id, q, last_seq)
                if not batch:
                    yield None  # heartbeat tick
                    continue
                for event in batch:
                    # An ephemeral frame has no stored seq: it is delivered,
                    # but the replay cursor stays on the last durable event.
                    if not event.ephemeral:
                        last_seq = event.seq
                    yield event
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

    def _next_events(
        self,
        session_id: str,
        q: queue.Queue[Event] | None,
        last_seq: int,
    ) -> list[Event]:
        """Wait for the next page of events; empty list on heartbeat timeout.

        The store is polled first: events published by another process (the
        split api/worker deployment) never reach this process's live queue,
        and returning the whole page avoids re-reading and re-parsing the
        same tail once per event. The live queue then covers ephemeral frames
        (answer deltas), which are never stored.
        """
        deadline = time.monotonic() + HEARTBEAT_INTERVAL_S
        while time.monotonic() < deadline:
            stored = self.replay(session_id, after_seq=last_seq)
            if stored:
                return list(stored)
            if q is None:
                time.sleep(_POLL_INTERVAL_S)
                continue
            try:
                event = q.get(timeout=_POLL_INTERVAL_S)
            except queue.Empty:
                continue
            if event.ephemeral:
                # Live-only frames carry no stored seq, so the cursor check
                # below would drop them; deliver unconditionally.
                return [event]
            if event.seq > last_seq:
                return [event]
            # T10.7: the live queue may re-deliver an event that was already
            # replayed from the store (published between the replay and the
            # subscribe). Drop the stale duplicate and poll again.
        return []
