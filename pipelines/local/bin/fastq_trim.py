#!/usr/bin/env python3
"""fastq-trim-local: quality/length trimming of paired-end FASTQ (stdlib only).

Trims low-quality bases from both ends of every read (Phred >= min-quality
kept), drops reads shorter than min-length, writes one gzipped FASTQ per
sample/mate and a per-file stats table. Summary lines go to stdout so the
agent's read_logs carries the numbers into its report.
"""

from __future__ import annotations

import argparse
import gzip
import sys
from collections.abc import Iterable
from pathlib import Path

from fastq_common import collect_files, iter_fastq, sample_mate

_JOURNAL_COLUMNS = (
    "sample",
    "file",
    "reads_before",
    "reads_after",
    "reads_dropped",
    "bases_before",
    "bases_after",
    "mean_length_after",
)


def _trim_read(sequence: str, quality: str, min_quality: int) -> tuple[str, str] | None:
    """Trim bases below min_quality from both ends; None means the read is empty."""
    start = 0
    end = len(sequence)
    while start < end and ord(quality[start]) - 33 < min_quality:
        start += 1
    while end > start and ord(quality[end - 1]) - 33 < min_quality:
        end -= 1
    return sequence[start:end], quality[start:end]


def trim_file(
    path: Path, out_path: Path, min_quality: int, min_length: int
) -> dict[str, float | int | str]:
    """Trim one FASTQ file, write the trimmed copy and return its counters."""
    reads_before = reads_after = quality_dropped = length_dropped = 0
    bases_before = bases_after = 0
    with gzip.open(out_path, "wt", encoding="utf-8") as sink:
        for header, sequence, plus, quality in iter_fastq(path):
            reads_before += 1
            bases_before += len(sequence)
            trimmed = _trim_read(sequence, quality, min_quality)
            if trimmed is None:
                quality_dropped += 1
                continue
            trimmed_sequence, trimmed_quality = trimmed
            if len(trimmed_sequence) < min_length:
                length_dropped += 1
                continue
            reads_after += 1
            bases_after += len(trimmed_sequence)
            sink.write(f"{header}\n{trimmed_sequence}\n{plus}\n{trimmed_quality}\n")
    sample, _mate = sample_mate(path)
    mean_length = round(bases_after / reads_after, 2) if reads_after else 0.0
    return {
        "sample": sample,
        "file": out_path.name,
        "reads_before": reads_before,
        "reads_after": reads_after,
        "reads_dropped": reads_before - reads_after,
        "bases_before": bases_before,
        "bases_after": bases_after,
        "mean_length_after": mean_length,
        "_quality_dropped": quality_dropped,
        "_length_dropped": length_dropped,
    }


def _write_table(rows: Iterable[dict[str, float | int | str]], path: Path) -> None:
    with path.open("w", encoding="utf-8") as handle:
        handle.write("\t".join(_JOURNAL_COLUMNS) + "\n")
        for row in rows:
            handle.write("\t".join(str(row[column]) for column in _JOURNAL_COLUMNS) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Trim FASTQ reads by quality and length")
    parser.add_argument("--fastq", required=True, help="FASTQ file or a directory of them")
    parser.add_argument("--min-quality", type=int, default=20)
    parser.add_argument("--min-length", type=int, default=50)
    parser.add_argument("--outdir", default=".")
    args = parser.parse_args(argv)

    output = Path(args.outdir)
    output.mkdir(parents=True, exist_ok=True)
    files = collect_files(args.fastq)
    rows = []
    for path in files:
        sample, mate = sample_mate(path)
        suffix = f"_R{mate}" if mate is not None else ""
        out_path = output / f"{sample}{suffix}.trimmed.fastq.gz"
        row = trim_file(path, out_path, args.min_quality, args.min_length)
        rows.append(row)
        print(
            f"trim: {path.name} -> {out_path.name}: "
            f"reads {row['reads_before']} -> {row['reads_after']}, "
            f"dropped {row['reads_dropped']} "
            f"(quality {row['_quality_dropped']}, length {row['_length_dropped']}), "
            f"mean length {row['mean_length_after']}"
        )
    _write_table(rows, output / "trim_stats.tsv")
    samples = sorted({str(row["sample"]) for row in rows})
    print(f"fastq-trim-local: {len(files)} file(s), {len(samples)} sample(s): {', '.join(samples)}")
    print(f"stats: {output / 'trim_stats.tsv'}")
    for path in sorted(output.glob("*.trimmed.fastq.gz")):
        print(f"trimmed: {path.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
