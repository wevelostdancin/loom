"""Streaming answer deltas are coalesced and kept out of the journal.

A 1000-chunk answer used to write 1000 rows through the store's single writer
lock. The buffer publishes one concatenated frame per window, and that frame is
ephemeral (R2-A1): it reaches the live SSE queues but never the store, so a
reload replays the settled assistant message instead of its tokens.
"""

from __future__ import annotations

import queue
from pathlib import Path

import pytest

from loom.server.runner_service import _DeltaBuffer
from tests.test_runner_agent import make_service


def test_chunks_within_the_window_become_one_event() -> None:
    published: list[str] = []
    now = [100.0]
    buffer = _DeltaBuffer(published.append, clock=lambda: now[0])

    buffer.push("a")
    now[0] += 0.01
    buffer.push("b")
    now[0] += 0.01
    buffer.push("c")

    assert published == ["a"]
    buffer.flush()
    assert published == ["a", "bc"]


def test_a_large_chunk_flushes_immediately() -> None:
    published: list[str] = []
    buffer = _DeltaBuffer(published.append, clock=lambda: 100.0, max_chars=10)

    buffer.push("x" * 10)

    assert published == ["x" * 10]


def test_an_empty_flush_publishes_nothing() -> None:
    published: list[str] = []

    _DeltaBuffer(published.append, clock=lambda: 0.0).flush()

    assert published == []


def test_the_service_streams_the_coalesced_answer_without_storing_it(tmp_path: Path) -> None:
    """The chunks are a live view: the journal gets no answer_delta row (R2-A1)."""
    _config, store, service = make_service(tmp_path)
    store.create_session("s1", source="test")
    live = service.events.subscribe("s1")

    service._publish_delta("s1", "a" * 600)
    service._publish_delta("s1", "tail")

    first = live.get(timeout=1.0)
    assert first.kind == "answer_delta"
    assert first.ephemeral is True
    assert first.payload["text_delta"] == "a" * 600

    service._flush_deltas("s1")

    tail = live.get(timeout=1.0)
    assert tail.payload["text_delta"] == "tail"
    with pytest.raises(queue.Empty):
        live.get(timeout=0.05)
    assert store.get_events("s1") == []
