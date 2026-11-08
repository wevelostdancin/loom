"""Streaming answer deltas are coalesced before they reach the store.

A 1000-chunk answer used to write 1000 rows through the store's single writer
lock. The buffer publishes one concatenated event per window; the event
contract (a real seq, stored payload) is unchanged.
"""

from __future__ import annotations

from pathlib import Path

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


def test_the_service_stores_the_coalesced_answer(tmp_path: Path) -> None:
    _config, store, service = make_service(tmp_path)
    store.create_session("s1", source="test")

    service._publish_delta("s1", "a" * 600)
    service._publish_delta("s1", "tail")

    rows = [row for row in store.get_events("s1") if row["kind"] == "answer_delta"]
    assert len(rows) == 1

    service._flush_deltas("s1")

    rows = [row for row in store.get_events("s1") if row["kind"] == "answer_delta"]
    assert len(rows) == 2
    assert "tail" in rows[1]["payload"]
