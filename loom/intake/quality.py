"""Read-level quality metrics for the profile report (docs/agent-auto.md §3.1).

Cheap by construction: a capped sample of records, no alignment, no tooling.
Every number here is an estimate over the sampled reads.
"""

from __future__ import annotations

import gzip
import statistics
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import IO, cast

__all__ = ["ADAPTER_SEQUENCES", "ReadQuality", "measure_reads"]

_GZIP_MAGIC = b"\x1f\x8b"
_CANONICAL = frozenset("ACGT")
_Q30_PHRED = 30
_DUP_PREFIX = 16
#: One line longer than this is not FASTQ; never buffer it in memory.
_MAX_LINE = 1_000_000
#: Total bytes sampled per file: a newline-free blob must not be read whole.
_MAX_BYTES = 64 * 1024 * 1024

#: Illumina/Nextera adapters trimmed by fastp by default. A hit means the reads
#: were not trimmed before they reached the platform.
ADAPTER_SEQUENCES = (
    "AGATCGGAAGAGC",
    "CTGTCTCTTATA",
    "AGATCGGAAGAGCGTCGTGTAGGGAAAGAGTGT",
)


@dataclass(frozen=True)
class ReadQuality:
    """What a capped sample of one FASTQ says about read quality."""

    path: Path
    valid: bool = False
    n_reads_sampled: int = 0
    read_length: int | None = None
    mean_quality: float | None = None
    q30_fraction: float | None = None
    gc_fraction: float | None = None
    adapter_hit: bool = False
    duplication_estimate: float | None = None
    error: str | None = None


def _open_binary(path: Path) -> IO[bytes]:
    handle = path.open("rb")
    magic = handle.read(2)
    handle.seek(0)  # GzipFile reads the stream from its start
    if magic == _GZIP_MAGIC:
        return cast(IO[bytes], gzip.GzipFile(fileobj=handle))
    return handle


def _phred(character: str) -> int:
    return max(ord(character) - 33, 0)


def measure_reads(path: str | Path, sample_reads: int = 1000) -> ReadQuality:
    """Measure quality/GC/adapters/duplication on up to sample_reads records.

    Missing, unreadable and empty files return an invalid measurement with an
    error instead of raising: the profile report turns that into a risk.
    """
    target = Path(path)
    try:
        handle = _open_binary(target)
    except OSError:
        return ReadQuality(path=target, error="unreadable")

    lengths: list[int] = []
    qualities: list[int] = []
    gc = 0
    canonical = 0
    adapter_hit = False
    prefixes: list[str] = []

    consumed = 0
    try:
        with handle:
            for _ in range(sample_reads):
                header = handle.readline(_MAX_LINE)
                raw_sequence = handle.readline(_MAX_LINE)
                plus = handle.readline(_MAX_LINE)
                raw_quality = handle.readline(_MAX_LINE)
                if not header or not raw_sequence or not plus or not raw_quality:
                    break  # truncated tail: ignore the partial record
                consumed += len(header) + len(raw_sequence) + len(plus) + len(raw_quality)
                if consumed > _MAX_BYTES:
                    break
                if not header.startswith(b"@") or not plus.startswith(b"+"):
                    return ReadQuality(path=target, error="malformed")
                sequence = raw_sequence.decode("ascii", "replace").strip().upper()
                quality = raw_quality.decode("ascii", "replace").strip()
                if not sequence:
                    break
                if len(sequence) != len(quality):
                    return ReadQuality(path=target, error="malformed")
                lengths.append(len(sequence))
                qualities.extend(_phred(char) for char in quality)
                for base in sequence:
                    if base in _CANONICAL:
                        canonical += 1
                        if base in ("G", "C"):
                            gc += 1
                if not adapter_hit and any(adapter in sequence for adapter in ADAPTER_SEQUENCES):
                    adapter_hit = True
                prefixes.append(sequence[:_DUP_PREFIX])
    except (OSError, EOFError, zlib.error):
        return ReadQuality(path=target, error="unreadable")

    if not lengths:
        return ReadQuality(path=target, error="empty")

    q30 = sum(1 for value in qualities if value >= _Q30_PHRED)
    return ReadQuality(
        path=target,
        valid=True,
        n_reads_sampled=len(lengths),
        read_length=int(statistics.median(lengths)),
        mean_quality=round(sum(qualities) / len(qualities), 2) if qualities else None,
        q30_fraction=round(q30 / len(qualities), 4) if qualities else None,
        gc_fraction=round(gc / canonical, 4) if canonical else None,
        adapter_hit=adapter_hit,
        duplication_estimate=(
            round(1 - len(set(prefixes)) / len(prefixes), 4) if len(prefixes) > 1 else 0.0
        ),
    )
