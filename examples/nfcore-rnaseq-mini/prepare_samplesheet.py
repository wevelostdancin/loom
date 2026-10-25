#!/usr/bin/env python3
"""Write an absolute-path samplesheet for the local nf-core mini dataset.

Nextflow resolves samplesheet FASTQ paths from its own launch directory, not
from this repository. The committed manifest therefore points at a generated
absolute-path CSV; this script recreates it after a checkout or data move.
"""

from __future__ import annotations

import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
OUT = DATA / "samplesheet.absolute.csv"

ROWS = [
    ("WT_REP1", "SRR6357070", "reverse"),
    ("RAP1_IAA_30M_REP1", "SRR6357076", "reverse"),
]


def main() -> None:
    for _sample, accession, _strandedness in ROWS:
        for suffix in ("_1", "_2"):
            path = DATA / "reads" / f"{accession}{suffix}.fastq.gz"
            if not path.is_file():
                raise FileNotFoundError(f"missing FASTQ: {path}")
    with OUT.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["sample", "fastq_1", "fastq_2", "strandedness"])
        for sample, accession, strandedness in ROWS:
            writer.writerow(
                [
                    sample,
                    str((DATA / "reads" / f"{accession}_1.fastq.gz").resolve()),
                    str((DATA / "reads" / f"{accession}_2.fastq.gz").resolve()),
                    strandedness,
                ]
            )
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
