"""Tests for the fastq probe and dataset discovery (docs/pilot.md §3-5)."""

from __future__ import annotations

import gzip
from pathlib import Path

from loom.intake.discover import discover_dataset
from loom.intake.probe import probe_fastq


def write_gzip(path: Path, text: str) -> None:
    path.write_bytes(gzip.compress(text.encode("utf-8")))


def test_probe_gzip_reads_median_length_and_filename_hint(tmp_path: Path) -> None:
    path = tmp_path / "sample_R1.fastq.gz"
    write_gzip(path, "@read1/1\nACGTACGT\n+\nIIIIIIII\n" * 3)

    probe = probe_fastq(path)

    assert probe.valid
    assert probe.gzip
    assert probe.n_reads_sampled == 3
    assert probe.read_length == 8
    assert probe.first_read_id == "read1/1"
    assert probe.layout_hint == "paired"


def test_probe_tolerates_a_truncated_tail_and_a_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "single.fastq"
    path.write_text("@r1\nACGT\n+\nIIII\n@r2\nACGT\n+\nII", encoding="utf-8")

    probe = probe_fastq(path)

    assert probe.valid
    assert not probe.gzip
    assert probe.n_reads_sampled == 1
    assert probe.read_length == 4
    assert probe.first_read_id == "r1"
    assert probe.layout_hint is None

    missing = probe_fastq(tmp_path / "missing.fastq.gz")
    assert not missing.valid
    assert missing.n_reads_sampled == 0
    assert missing.read_length is None


def test_discover_pairs_all_suffix_styles_only_when_both_exist(tmp_path: Path) -> None:
    for name in (
        "a_R1.fastq.gz",
        "a_R2.fastq.gz",
        "b_1.fastq",
        "b_2.fastq",
        "c.1.fastq",
        "c.2.fastq",
        "dread1.fastq",
        "dread2.fastq",
        "orphan_R1.fastq",
        "sheet.csv",
        "notes.txt",
    ):
        (tmp_path / name).write_text("", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "nested_R1.fastq").write_text("", encoding="utf-8")

    files = discover_dataset(tmp_path)

    assert len(files.fastqs) == 9
    assert [path.name for path in files.samplesheets] == ["sheet.csv"]
    assert [path.name for path in files.others] == ["notes.txt"]
    assert [(r1.name, r2.name) for r1, r2 in files.pairs] == [
        ("a_R1.fastq.gz", "a_R2.fastq.gz"),
        ("b_1.fastq", "b_2.fastq"),
        ("c.1.fastq", "c.2.fastq"),
        ("dread1.fastq", "dread2.fastq"),
    ]
