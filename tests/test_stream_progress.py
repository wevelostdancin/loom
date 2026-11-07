"""Aggregate progress from Nextflow trace rows (frontier audit A9)."""

from __future__ import annotations

from loom.runner.stream import TraceEvent, summarize_progress


def _event(process: str, status: str, tag: str = "") -> TraceEvent:
    return TraceEvent(
        process=process,
        tag=tag,
        status=status,
        percent_cpu=None,
        peak_rss=None,
        elapsed="",
        raw="",
    )


def test_summarize_counts_completed_and_failed_by_process() -> None:
    events = [
        _event("FASTP", "COMPLETED"),
        _event("FASTP", "COMPLETED"),
        _event("STAR", "FAILED"),
        _event("SALMON", "CACHED"),
    ]

    progress = summarize_progress(events, expected=6)

    assert progress.completed == 3
    assert progress.failed == 1
    assert progress.total == 6
    assert progress.current == "SALMON"
    assert progress.by_process == {"FASTP": 2, "SALMON": 1}


def test_unknown_statuses_are_ignored() -> None:
    progress = summarize_progress([_event("FASTP", "RUNNING"), _event("STAR", "COMPLETED")])

    assert progress.completed == 1
    assert progress.failed == 0
    assert progress.total is None
