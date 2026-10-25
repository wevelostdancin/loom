#!/usr/bin/env python3
"""Tiny, dependency-free RNA-seq stages for the synthetic test pipeline.

This is deliberately not an aligner: reads are assigned by an exact 31-mer
match against a miniature transcriptome. It keeps the pipeline honest about
the platform contract (FASTQ -> counts -> DE table -> report) while remaining
fast enough to run on an 8 GB laptop.
"""

from __future__ import annotations

import argparse
import csv
import html
import math
import statistics
from collections import Counter
from pathlib import Path

KMER = 31


def read_fasta(path: Path) -> dict[str, str]:
    genes: dict[str, str] = {}
    name: str | None = None
    chunks: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(">"):
            if name is not None:
                genes[name] = "".join(chunks)
            name = line[1:].split()[0]
            chunks = []
        else:
            chunks.append(line)
    if name is not None:
        genes[name] = "".join(chunks)
    if not genes:
        raise ValueError(f"no FASTA records in {path}")
    return genes


def read_fastq(path: Path) -> list[tuple[str, str]]:
    reads: list[tuple[str, str]] = []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for index in range(0, len(lines) - 3, 4):
        if not lines[index].startswith("@"):
            continue
        reads.append((lines[index + 1].strip().upper(), lines[index + 3].strip()))
    return reads


def build_kmer_index(genes: dict[str, str]) -> dict[str, str]:
    index: dict[str, str] = {}
    for gene, sequence in genes.items():
        for start in range(0, max(0, len(sequence) - KMER + 1)):
            index.setdefault(sequence[start : start + KMER], gene)
    return index


def write_tsv(path: Path, header: list[str], rows: list[list[object]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def cmd_quant(args: argparse.Namespace) -> None:
    genes = read_fasta(args.reference)
    index = build_kmer_index(genes)
    reads = read_fastq(args.fastq)
    counts: Counter[str] = Counter()
    total_quality = 0
    quality_bases = 0
    gc_bases = 0
    length_bases = 0
    processed = 0
    mapped = 0

    for sequence, quality in reads:
        if len(sequence) < args.min_length or len(sequence) < KMER:
            continue
        processed += 1
        length_bases += len(sequence)
        total_quality += sum(max(0, ord(char) - 33) for char in quality)
        quality_bases += len(quality)
        gc_bases += sequence.count("G") + sequence.count("C")
        gene = index.get(sequence[:KMER])
        if gene is not None:
            counts[gene] += 1
            mapped += 1

    qc_row = [
        args.sample,
        len(reads),
        mapped,
        round(length_bases / processed, 3) if processed else 0.0,
        round(total_quality / quality_bases, 2) if quality_bases else 0.0,
        round(gc_bases / length_bases, 4) if length_bases else 0.0,
    ]
    write_tsv(
        args.qc,
        [
            "sample",
            "total_reads",
            "mapped_reads",
            "mean_read_length",
            "mean_quality",
            "gc_fraction",
        ],
        [qc_row],
    )
    write_tsv(
        args.counts,
        ["gene_id", "count"],
        [[gene, counts.get(gene, 0)] for gene in sorted(genes)],
    )


def _sample_from_name(path: Path, prefix: str) -> str:
    name = path.stem
    if not name.startswith(prefix):
        raise ValueError(f"unexpected file name {path.name!r}; expected prefix {prefix!r}")
    return name[len(prefix) :]


def cmd_merge_counts(args: argparse.Namespace) -> None:
    per_sample: dict[str, dict[str, int]] = {}
    for path in args.counts:
        sample = _sample_from_name(path, "counts_")
        with path.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle, delimiter="\t"))
        per_sample[sample] = {row["gene_id"]: int(row["count"]) for row in rows}
    if not per_sample:
        raise ValueError("no per-sample count files supplied")
    genes = sorted(set.intersection(*(set(values) for values in per_sample.values())))
    samples = sorted(per_sample)
    write_tsv(
        args.out,
        ["gene_id", *samples],
        [[gene, *[per_sample[sample].get(gene, 0) for sample in samples]] for gene in genes],
    )


def cmd_merge_qc(args: argparse.Namespace) -> None:
    rows: list[dict[str, str]] = []
    for path in args.qc:
        with path.open(encoding="utf-8", newline="") as handle:
            rows.extend(csv.DictReader(handle, delimiter="\t"))
    rows.sort(key=lambda row: row.get("sample", ""))
    if not rows:
        raise ValueError("no QC files supplied")
    fields = list(rows[0])
    write_tsv(args.out, fields, [[row[field] for field in fields] for row in rows])


def _welch_p_value(left: list[float], right: list[float]) -> float:
    if len(left) < 2 or len(right) < 2:
        return 1.0
    variance_left = statistics.variance(left)
    variance_right = statistics.variance(right)
    standard_error = math.sqrt(variance_left / len(left) + variance_right / len(right))
    if standard_error == 0:
        return 1.0 if statistics.mean(left) == statistics.mean(right) else 0.0
    z = abs(statistics.mean(left) - statistics.mean(right)) / standard_error
    # Normal approximation: no scipy/Student-t dependency in the tiny fixture.
    return math.erfc(z / math.sqrt(2.0))


def _benjamini_hochberg(p_values: list[float]) -> list[float]:
    count = len(p_values)
    order = sorted(range(count), key=lambda index: p_values[index])
    adjusted = [1.0] * count
    running = 1.0
    for rank, index in enumerate(reversed(order), start=1):
        position = count - rank + 1
        value = min(running, p_values[index] * count / position)
        adjusted[index] = value
        running = value
    return adjusted


def cmd_diff(args: argparse.Namespace) -> None:
    conditions: dict[str, str] = {}
    with args.samplesheet.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            conditions[row["sample"]] = row["condition"]
    with args.counts.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        samples = [field for field in (reader.fieldnames or []) if field != "gene_id"]
        counts = list(reader)
    control = [sample for sample in samples if conditions.get(sample) == "control"]
    stress = [sample for sample in samples if conditions.get(sample) == "stress"]
    if not control or not stress:
        raise ValueError(f"need control and stress samples, got {conditions}")

    all_rows: list[list[object]] = []
    p_values: list[float] = []
    for row in counts:
        gene = row["gene_id"]
        control_values = [float(row[sample]) for sample in control]
        stress_values = [float(row[sample]) for sample in stress]
        control_mean = statistics.mean(control_values)
        stress_mean = statistics.mean(stress_values)
        log2fc = math.log2((stress_mean + 1.0) / (control_mean + 1.0))
        p_value = _welch_p_value(control_values, stress_values)
        all_rows.append([gene, (control_mean + stress_mean) / 2, log2fc, p_value, p_value])
        p_values.append(p_value)

    adjusted = _benjamini_hochberg(p_values)
    for row, padj in zip(all_rows, adjusted, strict=True):
        row[4] = padj
    header = ["gene_id", "base_mean", "log2fc", "pvalue", "padj"]
    write_tsv(args.all_genes, header, all_rows)

    significant = [
        row
        for row in all_rows
        if abs(float(row[2])) >= args.log2fc_threshold and float(row[1]) >= 5.0
    ]
    write_tsv(args.de_genes, header, significant)


def cmd_report(args: argparse.Namespace) -> None:
    with args.qc.open(encoding="utf-8", newline="") as handle:
        qc_rows = list(csv.DictReader(handle, delimiter="\t"))
    with args.counts.open(encoding="utf-8", newline="") as handle:
        counts_reader = csv.reader(handle, delimiter="\t")
        header = next(counts_reader, [])
        gene_count = sum(1 for _ in counts_reader)
    with args.de_genes.open(encoding="utf-8", newline="") as handle:
        de_rows = list(csv.DictReader(handle, delimiter="\t"))

    qc_html = "".join(
        "<tr>" + "".join(f"<td>{html.escape(str(value))}</td>" for value in row.values()) + "</tr>"
        for row in qc_rows
    )
    de_html = "".join(
        "<tr>" + "".join(f"<td>{html.escape(str(value))}</td>" for value in row.values()) + "</tr>"
        for row in de_rows
    )
    qc_header = "".join(f"<th>{html.escape(name)}</th>" for name in (qc_rows[0] if qc_rows else {}))
    de_header = "".join(f"<th>{html.escape(name)}</th>" for name in (de_rows[0] if de_rows else {}))
    report = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Synthetic RNA-seq QC</title>
<style>body{{font:14px/1.5 system-ui,sans-serif;margin:2rem;color:#222}}table{{border-collapse:collapse;margin:1rem 0}}td,th{{border:1px solid #ccc;padding:4px 8px;text-align:left}}th{{background:#f1f1f1}}</style>
</head><body>
<h1>Synthetic RNA-seq QC</h1>
<p>{len(header) - 1 if header else 0} samples, {gene_count} genes, {len(de_rows)} DE genes at the configured threshold.</p>
<h2>Read QC</h2><table><thead><tr>{qc_header}</tr></thead><tbody>{qc_html}</tbody></table>
<h2>Differential expression</h2><table><thead><tr>{de_header}</tr></thead><tbody>{de_html}</tbody></table>
</body></html>
"""
    args.out.write_text(report, encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    quant = sub.add_parser("quant")
    quant.add_argument("--fastq", type=Path, required=True)
    quant.add_argument("--reference", type=Path, required=True)
    quant.add_argument("--sample", required=True)
    quant.add_argument("--min-length", type=int, default=30)
    quant.add_argument("--qc", type=Path, required=True)
    quant.add_argument("--counts", type=Path, required=True)
    quant.set_defaults(func=cmd_quant)

    merge_counts = sub.add_parser("merge-counts")
    merge_counts.add_argument("--counts", nargs="+", type=Path, required=True)
    merge_counts.add_argument("--out", type=Path, required=True)
    merge_counts.set_defaults(func=cmd_merge_counts)

    merge_qc = sub.add_parser("merge-qc")
    merge_qc.add_argument("--qc", nargs="+", type=Path, required=True)
    merge_qc.add_argument("--out", type=Path, required=True)
    merge_qc.set_defaults(func=cmd_merge_qc)

    diff = sub.add_parser("diff")
    diff.add_argument("--counts", type=Path, required=True)
    diff.add_argument("--samplesheet", type=Path, required=True)
    diff.add_argument("--log2fc-threshold", type=float, default=1.0)
    diff.add_argument("--all-genes", type=Path, required=True)
    diff.add_argument("--de-genes", type=Path, required=True)
    diff.set_defaults(func=cmd_diff)

    report = sub.add_parser("report")
    report.add_argument("--qc", type=Path, required=True)
    report.add_argument("--counts", type=Path, required=True)
    report.add_argument("--de-genes", type=Path, required=True)
    report.add_argument("--out", type=Path, required=True)
    report.set_defaults(func=cmd_report)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
