"""Trace polling — live Nextflow progress from ``trace.txt`` (WP3, tech-spec §8).

While a pipeline run blocks in ``run_pipeline``, a background thread tails the
Nextflow trace file (``-with-trace <work_dir>/trace.txt``) and turns newly
appended rows into :class:`TraceEvent` deltas. Only ``trace.txt`` is parsed —
parsing ``nextflow.log`` is explicitly forbidden (§8: fragile across Nextflow
versions).

Robustness:

- the trace file may not exist yet when polling starts (Nextflow creates it
  lazily) — missing file is not an error, polling just continues;
- rows are emitted only when fully written: a trailing fragment without a
  newline (partial write) is buffered and parsed on the next poll;
- the TSV header is located first and column positions are resolved by name,
  so extra/renamed columns do not break parsing; rows with an unexpected
  column count are skipped.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Generator, Sequence
from dataclasses import dataclass
from pathlib import Path

__all__ = ["StepProgress", "TraceEvent", "read_trace", "summarize_progress", "tail_trace"]

#: Columns of the Nextflow trace TSV mapped onto TraceEvent fields. Several
#: spellings are accepted because the header changed across Nextflow versions
#: (``process`` → ``name``, ``peak_rss`` → ``peak_rss_mib``, ``time`` →
#: ``duration``).
_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "process": ("process", "name"),
    "tag": ("tag",),
    "status": ("status",),
    "percent_cpu": ("%cpu",),
    "peak_rss": ("peak_rss_mib", "peak_rss"),
    "elapsed": ("time", "duration"),
}

_HEADER_PREFIX = "task_id"

#: Numeric trace cell: optional decimal number + optional unit (``%``, ``MB``...).
_CELL_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(%|KB|MB|GB|TB)?\s*$")

#: Multipliers to MiB for RSS units (Nextflow writes e.g. ``512.5 MB``).
_TO_MIB = {"KB": 1 / 1024, "MB": 1.0, "GB": 1024.0, "TB": 1024.0**2}


@dataclass
class TraceEvent:
    """One completed task row from the Nextflow trace file (§8).

    Attributes:
        process: Nextflow process name (e.g. ``FASTQC``).
        tag: Sample/read-pair tag, often empty.
        status: Task status (``CACHED|COMPLETED|FAILED|...``).
        percent_cpu: CPU percentage as reported by Nextflow, or ``None``.
        peak_rss: Peak RSS in MiB, or ``None``.
        elapsed: Human-readable task wall time (Nextflow ``time`` column).
        raw: The original trace line, kept verbatim for audit.

    """

    process: str
    tag: str
    status: str
    percent_cpu: float | None
    peak_rss: float | None
    elapsed: str
    raw: str


def _parse_float(value: str, *, to_mib: bool = False) -> float | None:
    """Parse a numeric trace cell; ``-``/empty/invalid → ``None``.

    Units are stripped: ``%cpu`` cells carry ``%`` (``250.0%``); RSS cells
    carry a size unit (``512.5 MB``) which is normalized to MiB when
    ``to_mib`` is set.
    """
    match = _CELL_RE.match(value)
    if match is None:
        return None
    number = float(match.group(1))
    unit = match.group(2)
    if to_mib and unit in _TO_MIB:
        number *= _TO_MIB[unit]
    return number


def _column_index(header: list[str]) -> dict[str, int]:
    """Map TraceEvent field names to positions in the trace header row."""
    index: dict[str, int] = {}
    for field, aliases in _COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in header:
                index[field] = header.index(alias)
                break
    return index


def _parse_row(line: str, columns: dict[str, int]) -> TraceEvent | None:
    """Parse one trace data row; ``None`` when it does not match the header."""
    cells = line.rstrip("\n").split("\t")
    if len(cells) <= max(columns.values(), default=0):
        return None

    def cell(field: str) -> str:
        position = columns.get(field)
        return cells[position] if position is not None else ""

    return TraceEvent(
        process=cell("process").strip(),
        tag=cell("tag").strip(),
        status=cell("status").strip(),
        percent_cpu=_parse_float(cell("percent_cpu")),
        peak_rss=_parse_float(cell("peak_rss"), to_mib=True),
        elapsed=cell("elapsed").strip(),
        raw=line.rstrip("\n"),
    )


#: Task statuses that count as a completed process in a trace summary.
_COMPLETED_STATUSES = frozenset({"COMPLETED", "CACHED"})
#: Task statuses that count as a failed process in a trace summary.
_FAILED_STATUSES = frozenset({"FAILED", "ABORTED"})


@dataclass(frozen=True)
class StepProgress:
    """Aggregate progress of one Nextflow step from its trace rows.

    The trace file only lists finished tasks, so ``total`` stays unknown unless
    the caller supplies an estimate; ``completed``, ``failed``, ``current`` and
    ``by_process`` are always facts from the rows themselves.
    """

    completed: int
    failed: int
    total: int | None
    current: str | None
    by_process: dict[str, int]


def summarize_progress(
    events: Sequence[TraceEvent], *, expected: int | None = None
) -> StepProgress:
    """Summarize trace events into the live progress payload of one step."""
    completed = 0
    failed = 0
    by_process: dict[str, int] = {}
    current: str | None = None
    for event in events:
        status = event.status.upper()
        if status in _COMPLETED_STATUSES:
            completed += 1
            if event.process:
                by_process[event.process] = by_process.get(event.process, 0) + 1
                current = event.process
        elif status in _FAILED_STATUSES:
            failed += 1
    return StepProgress(
        completed=completed,
        failed=failed,
        total=expected,
        current=current,
        by_process=by_process,
    )


def tail_trace(
    trace_path: Path,
    stop: Callable[[], bool],
    interval_s: float = 5.0,
) -> Generator[TraceEvent, None, None]:
    """Poll a Nextflow trace file and yield new rows as deltas (WP3, §8).

    The generator reads only bytes appended since the previous poll, so each
    completed trace row is yielded exactly once. Polling repeats every
    ``interval_s`` seconds (default 5, §8) until ``stop()`` returns ``True``.

    Args:
        trace_path: Path to ``trace.txt`` (``RunHandle.trace_path``); may not
            exist yet — the file is picked up as soon as Nextflow creates it.
        stop: Polling stop condition (run finished/cancelled); checked before
            every poll and after every sleep.
        interval_s: Seconds between polls (§8: 5).

    Yields:
        :class:`TraceEvent` for every newly completed trace row, in file order.

    """
    offset = 0
    pending = ""  # trailing fragment of a partially written row
    columns: dict[str, int] | None = None

    while not stop():
        if trace_path.exists():
            size = trace_path.stat().st_size
            if size < offset:  # truncated/recreated trace — start over
                offset, pending, columns = 0, "", None
            with trace_path.open("r", encoding="utf-8", errors="replace") as handle:
                handle.seek(offset)
                chunk = handle.read()
                offset = handle.tell()
            lines = (pending + chunk).split("\n")
            pending = lines.pop()  # no trailing newline → partial row, hold it
            for line in lines:
                if not line.strip():
                    continue
                if columns is None:
                    if not line.startswith(_HEADER_PREFIX):
                        continue  # rows before the header cannot be mapped
                    columns = _column_index(line.rstrip("\n").split("\t"))
                    continue
                event = _parse_row(line, columns)
                if event is not None:
                    yield event
        time.sleep(interval_s)


def read_trace(trace_path: str | Path) -> list[TraceEvent]:
    """Parse all completed rows of a trace file at once (WP4 healing).

    One-shot variant of :func:`tail_trace` used to build a
    :class:`~loom.healing.strategies.FailureContext` after a failed run:
    the whole file is read and every parseable data row is returned in file
    order. A missing file (Nextflow creates the trace lazily) or a file
    without a header yields an empty list.

    Args:
        trace_path: Path to ``trace.txt`` (``RunHandle.trace_path``).

    Returns:
        Parsed :class:`TraceEvent` rows; empty when nothing is parseable.

    """
    path = Path(trace_path)
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    if not lines or not lines[0].startswith(_HEADER_PREFIX):
        return []
    columns = _column_index(lines[0].split("\t"))
    events: list[TraceEvent] = []
    for line in lines[1:]:
        if not line.strip():
            continue
        event = _parse_row(line, columns)
        if event is not None:
            events.append(event)
    return events
