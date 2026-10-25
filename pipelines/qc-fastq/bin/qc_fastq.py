#!/usr/bin/env python3
"""Deterministic FASTQ quality assessment (stdlib only).

The metrics are deliberately simple and honest: Q30 fraction, mean Phred
quality, duplicate-sequence rate and adapter contamination over a bounded read
sample, plus the total read count. This is not FastQC; it is the smallest QC
that can gate a pilot run without pulling containers or unpinned references.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
from pathlib import Path

ADAPTERS = ("AGATCGGAAGAGC", "CTGTCTCTTATA", "GTGACTGGAGTTCAGACGTGT")


def _phred(qual: bytes) -> int:
    return max(0, min(41, qual - 33))


def _read_fastq(path: Path, max_reads: int, min_length: int) -> dict:
    reads = 0
    evaluated = 0
    bases = 0
    q30_bases = 0
    quality_sum = 0
    sequences: set[str] = set()
    adapter_hits = 0
    with path.open("rb") as handle:
        while True:
            header = handle.readline()
            if not header:
                break
            seq = handle.readline().strip()
            plus = handle.readline()
            qual = handle.readline().strip()
            if not plus or len(seq) != len(qual):
                continue
            reads += 1
            if evaluated >= max_reads:
                continue
            if len(seq) < min_length:
                continue
            evaluated += 1
            bases += len(qual)
            quality_sum += sum(_phred(byte) for byte in qual)
            q30_bases += sum(1 for byte in qual if _phred(byte) >= 30)
            sequences.add(seq[:80])
            upper = seq.upper().decode("ascii", errors="ignore")
            if any(adapter in upper for adapter in ADAPTERS):
                adapter_hits += 1
    return {
        "path": str(path),
        "reads_total": reads,
        "reads_evaluated": evaluated,
        "bases": bases,
        "q30_fraction": (q30_bases / bases) if bases else None,
        "per_base_quality": (quality_sum / bases) if bases else None,
        "duplication_rate": (1.0 - (len(sequences) / evaluated)) if evaluated else None,
        "adapter_contamination": (adapter_hits / evaluated) if evaluated else None,
    }


def _resolve(base: Path, raw: str) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else (base / path)


def _load_samplesheet(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _report(summary: dict, html_path: Path) -> None:
    rows = "".join(
        f"<tr><td>{html.escape(sample['sample'])}</td><td>{sample['reads_total']}</td>"
        f"<td>{_fmt(sample['q30_fraction'])}</td><td>{_fmt(sample['per_base_quality'])}</td>"
        f"<td>{_fmt(sample['duplication_rate'])}</td>"
        f"<td>{_fmt(sample['adapter_contamination'])}</td></tr>"
        for sample in summary["per_sample"]
    )
    html_path.write_text(
        "<!doctype html><html><head><meta charset='utf-8'><title>Loom QC</title>"
        "<style>body{font:14px system-ui;margin:32px}table{border-collapse:collapse}"
        "td,th{border-bottom:1px solid #ddd;padding:6px 12px;text-align:left}</style>"
        "</head><body><h1>FASTQ quality assessment</h1>"
        f"<p>reads total: {summary['reads_total']}; Q30: {_fmt(summary['q30_fraction'])}; "
        f"mean quality: {_fmt(summary['per_base_quality'])}</p>"
        "<table><thead><tr><th>sample</th><th>reads</th><th>Q30</th>"
        "<th>mean Q</th><th>duplication</th><th>adapters</th></tr></thead>"
        f"<tbody>{rows}</tbody></table></body></html>",
        encoding="utf-8",
    )


def _fmt(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samplesheet", required=True)
    parser.add_argument("--min-read-length", type=int, default=30)
    parser.add_argument("--sample-reads", type=int, default=20000)
    parser.add_argument("--outdir", default=".")
    args = parser.parse_args()

    samplesheet = Path(args.samplesheet).resolve()
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    rows = _load_samplesheet(samplesheet)
    if not rows:
        raise SystemExit("qc-fastq: samplesheet is empty")
    results = []
    for row in rows:
        name = row.get("sample") or Path(row.get("fastq_1", "sample")).stem
        fastq = _resolve(samplesheet.parent, row.get("fastq_1", ""))
        results.append({"sample": name, **_read_fastq(fastq, args.sample_reads, args.min_read_length)})
    summary = {
        "reads_total": sum(item["reads_total"] for item in results),
        "q30_fraction": _mean([item["q30_fraction"] for item in results if item["q30_fraction"] is not None]),
        "per_base_quality": _mean(
            [item["per_base_quality"] for item in results if item["per_base_quality"] is not None]
        ),
        "duplication_rate": _mean(
            [item["duplication_rate"] for item in results if item["duplication_rate"] is not None]
        ),
        "adapter_contamination": _mean(
            [item["adapter_contamination"] for item in results if item["adapter_contamination"] is not None]
        ),
        "per_sample": results,
    }
    (outdir / "qc_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    _report(summary, outdir / "qc_report.html")


if __name__ == "__main__":
    main()
