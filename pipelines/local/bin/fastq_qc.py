#!/usr/bin/env python3
"""fastq-qc-local: read-level QC metrics for (gzipped) FASTQ (stdlib only).

Per file: reads, bases, Q30 fraction, mean per-base quality, GC fraction,
adapter contamination (a known adapter core at the start of the read) and the
duplicate fraction over the first sample-reads reads. Writes summary.tsv and
per_sample.json; the headline numbers also go to stdout for read_logs.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable
from pathlib import Path

from fastq_common import ADAPTER_CORES, collect_files, iter_fastq, sample_mate

SUMMARY_COLUMNS = (
    "sample",
    "file",
    "reads",
    "bases",
    "mean_read_length",
    "q30_fraction",
    "mean_quality",
    "gc_fraction",
    "adapter_fraction",
    "duplication_rate",
)


def qc_file(path: Path, sample_reads: int) -> dict[str, float | int | str]:
    """Compute the QC metrics of one FASTQ file."""
    reads = bases = q30_bases = quality_sum = gc_bases = adapter_reads = 0
    seen: set[str] = set()
    sampled = 0
    for _header, sequence, _plus, quality in iter_fastq(path):
        reads += 1
        length = len(sequence)
        bases += length
        quality_sum += sum(ord(char) - 33 for char in quality)
        q30_bases += sum(1 for char in quality if ord(char) - 33 >= 30)
        upper = sequence.upper()
        gc_bases += upper.count("G") + upper.count("C")
        if upper.startswith(ADAPTER_CORES):
            adapter_reads += 1
        if sampled < sample_reads:
            sampled += 1
            seen.add(sequence)
    duplicates = 1.0 - (len(seen) / sampled) if sampled else 0.0
    sample, _mate = sample_mate(path)
    return {
        "sample": sample,
        "file": path.name,
        "reads": reads,
        "bases": bases,
        "mean_read_length": round(bases / reads, 2) if reads else 0.0,
        "q30_fraction": round(q30_bases / bases, 4) if bases else 0.0,
        "mean_quality": round(quality_sum / bases, 2) if bases else 0.0,
        "gc_fraction": round(gc_bases / bases, 4) if bases else 0.0,
        "adapter_fraction": round(adapter_reads / reads, 4) if reads else 0.0,
        "duplication_rate": round(duplicates, 4),
    }


def _aggregate(rows: list[dict[str, float | int | str]]) -> dict[str, dict[str, float | int]]:
    """Pool the file rows per sample (weighted by reads/bases, not a mean of means)."""
    totals: dict[str, dict[str, float | int]] = {}
    for row in rows:
        sample = str(row["sample"])
        bucket = totals.setdefault(
            sample,
            {"reads": 0, "bases": 0, "q30_bases": 0.0, "quality_sum": 0.0, "gc_bases": 0.0,
             "adapter_reads": 0.0, "duplication": 0.0},
        )
        reads = int(row["reads"])
        bases = int(row["bases"])
        bucket["reads"] = int(bucket["reads"]) + reads
        bucket["bases"] = int(bucket["bases"]) + bases
        bucket["q30_bases"] = float(bucket["q30_bases"]) + float(row["q30_fraction"]) * bases
        bucket["quality_sum"] = float(bucket["quality_sum"]) + float(row["mean_quality"]) * bases
        bucket["gc_bases"] = float(bucket["gc_bases"]) + float(row["gc_fraction"]) * bases
        bucket["adapter_reads"] = float(bucket["adapter_reads"]) + float(row["adapter_fraction"]) * reads
        bucket["duplication"] = float(bucket["duplication"]) + float(row["duplication_rate"]) * reads
    summary: dict[str, dict[str, float | int]] = {}
    for sample, bucket in totals.items():
        reads = int(bucket["reads"])
        bases = int(bucket["bases"])
        summary[sample] = {
            "reads": reads,
            "bases": bases,
            "q30_fraction": round(float(bucket["q30_bases"]) / bases, 4) if bases else 0.0,
            "mean_quality": round(float(bucket["quality_sum"]) / bases, 2) if bases else 0.0,
            "gc_fraction": round(float(bucket["gc_bases"]) / bases, 4) if bases else 0.0,
            "adapter_fraction": round(float(bucket["adapter_reads"]) / reads, 4) if reads else 0.0,
            "duplication_rate": round(float(bucket["duplication"]) / reads, 4) if reads else 0.0,
        }
    return summary


def _write_summary(rows: Iterable[dict[str, float | int | str]], path: Path) -> None:
    with path.open("w", encoding="utf-8") as handle:
        handle.write("\t".join(SUMMARY_COLUMNS) + "\n")
        for row in rows:
            handle.write("\t".join(str(row[column]) for column in SUMMARY_COLUMNS) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-level QC metrics for FASTQ files")
    parser.add_argument("--fastq", required=True, help="FASTQ file or a directory of them")
    parser.add_argument("--sample-reads", type=int, default=10000)
    parser.add_argument("--outdir", default=".")
    args = parser.parse_args(argv)

    output = Path(args.outdir)
    output.mkdir(parents=True, exist_ok=True)
    files = collect_files(args.fastq)
    rows = [qc_file(path, args.sample_reads) for path in files]
    per_sample = _aggregate(rows)
    _write_summary(rows, output / "summary.tsv")
    payload = {
        "metrics": {
            "reads_total": sum(int(row["reads"]) for row in rows),
            "q30_fraction": round(
                sum(float(row["q30_fraction"]) * int(row["bases"]) for row in rows)
                / max(sum(int(row["bases"]) for row in rows), 1),
                4,
            ),
            "gc_fraction": round(
                sum(float(row["gc_fraction"]) * int(row["bases"]) for row in rows)
                / max(sum(int(row["bases"]) for row in rows), 1),
                4,
            ),
            "adapter_contamination": round(
                sum(float(row["adapter_fraction"]) * int(row["reads"]) for row in rows)
                / max(sum(int(row["reads"]) for row in rows), 1),
                4,
            ),
            "duplication_rate": round(
                sum(float(row["duplication_rate"]) * int(row["reads"]) for row in rows)
                / max(sum(int(row["reads"]) for row in rows), 1),
                4,
            ),
        },
        "samples": per_sample,
        "files": rows,
    }
    (output / "per_sample.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"fastq-qc-local: {len(files)} file(s), {len(per_sample)} sample(s)")
    for sample, metrics in sorted(per_sample.items()):
        print(
            f"qc: {sample}: reads {metrics['reads']}, Q30 {metrics['q30_fraction']}, "
            f"mean Q {metrics['mean_quality']}, GC {metrics['gc_fraction']}, "
            f"adapters {metrics['adapter_fraction']}, duplicates {metrics['duplication_rate']}"
        )
    print(f"summary: {output / 'summary.tsv'}")
    print(f"per_sample: {output / 'per_sample.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
