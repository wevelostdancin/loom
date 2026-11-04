#!/usr/bin/env python3
"""Generate the synthetic paired-end FASTQ set used by the live demo.

Deterministic (fixed seed): two E. coli WGS samples, 600 reads of 60 bp per
mate. EC1 is clean; EC2 carries an Illumina adapter at the start of ~12% of
the reads and low-quality 3-prime tails, so QC and trimming have something to
say.

Usage: python3 examples/synthetic-fastq/generate_data.py
"""

from __future__ import annotations

import gzip
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parent
READS = 600
READ_LENGTH = 60
GENOME_LENGTH = 8000
ADAPTER = "AGATCGGAAGAGCACACGTCTGAACTCCAGTCAC"
BASES = "ACGT"

#: Per-sample quirks: (adapter share, low-quality share, low-quality bases).
SAMPLES = {
    "EC1": (0.0, 0.02, 8),
    "EC2": (0.12, 0.08, 15),
}


def _quality(rng: random.Random, low_bases: int) -> str:
    """READ_LENGTH-char Phred+33 string; the last low_bases are deliberately bad."""
    scores = [rng.choice((36, 37, 38, 39, 40)) for _ in range(READ_LENGTH)]
    for index in range(READ_LENGTH - low_bases, READ_LENGTH):
        scores[index] = rng.randint(2, 12)
    return "".join(chr(score + 33) for score in scores)


def _write(path: Path, records: list[tuple[str, str, str]]) -> None:
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        for header, sequence, quality in records:
            handle.write(f"{header}\n{sequence}\n+\n{quality}\n")


def _revcomp(sequence: str) -> str:
    return sequence.translate(str.maketrans("ACGT", "TGCA"))[::-1]


def main() -> int:
    rng = random.Random(20261104)
    genome = "".join(rng.choice(BASES) for _ in range(GENOME_LENGTH))
    for sample, (adapter_share, low_share, low_bases) in SAMPLES.items():
        records: dict[int, list[tuple[str, str, str]]] = {1: [], 2: []}
        for index in range(READS):
            start = rng.randrange(GENOME_LENGTH - READ_LENGTH)
            fragment = genome[start : start + READ_LENGTH]
            for mate in (1, 2):
                sequence = fragment if mate == 1 else _revcomp(fragment)
                if rng.random() < adapter_share:
                    body = sequence[len(ADAPTER) :]
                    sequence = (ADAPTER + body)[:READ_LENGTH]
                quality = _quality(rng, low_bases if rng.random() < low_share else 0)
                header = f"@EC{index:04d}:{sample}:{mate}"
                records[mate].append((header, sequence, quality))
        for mate, rows in records.items():
            path = ROOT / f"{sample}_R{mate}.fastq.gz"
            _write(path, rows)
            print(f"{path.name}: {len(rows)} reads x {READ_LENGTH} bp")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
