"""Read-level quality metrics for the profile report (docs/agent-auto.md §3.1)."""

from __future__ import annotations

import gzip
from pathlib import Path

from loom.intake.quality import measure_reads


def write_fastq(path: Path, reads: list[tuple[str, str]], *, gz: bool = False) -> None:
    """Write 4-line records: (sequence, quality) pairs."""
    text = "".join(
        f"@read{index}\n{sequence}\n+\n{quality}\n"
        for index, (sequence, quality) in enumerate(reads, start=1)
    )
    if gz:
        path.write_bytes(gzip.compress(text.encode("utf-8")))
    else:
        path.write_text(text, encoding="utf-8")


def test_measure_uniform_high_quality_scores_one(tmp_path: Path) -> None:
    path = tmp_path / "sample_R1.fastq"
    write_fastq(path, [("ACGTACGT", "IIIIIIII")] * 3)

    quality = measure_reads(path)

    assert quality.valid
    assert quality.n_reads_sampled == 3
    assert quality.read_length == 8
    assert quality.q30_fraction == 1.0
    assert quality.mean_quality == 40.0


def test_measure_low_quality_scores_zero(tmp_path: Path) -> None:
    path = tmp_path / "sample_R1.fastq"
    write_fastq(path, [("ACGTACGT", "!!!!!!!!")] * 2)

    quality = measure_reads(path)

    assert quality.q30_fraction == 0.0
    assert quality.mean_quality == 0.0


def test_gc_fraction_counts_only_canonical_bases(tmp_path: Path) -> None:
    path = tmp_path / "sample_R1.fastq"
    write_fastq(path, [("GGNN", "IIII"), ("ATAT", "IIII")])

    quality = measure_reads(path)

    # G/G from "GGNN" over the six canonical bases (N is excluded),
    # then A/T/T/A from the second read.
    assert quality.gc_fraction == 0.3333


def test_adapter_sequence_is_detected(tmp_path: Path) -> None:
    path = tmp_path / "sample_R1.fastq"
    write_fastq(
        path,
        [
            ("AGATCGGAAGAGCACACGTA", "IIIIIIIIIIIIIIIIIIII"),
            ("TTTTTTTTTTTTTTTTTTTT", "IIIIIIIIIIIIIIIIIIII"),
        ],
    )

    assert measure_reads(path).adapter_hit is True

    clean = tmp_path / "clean_R1.fastq"
    write_fastq(clean, [("ACGTACGTACGTACGTACGT", "IIIIIIIIIIIIIIIIIIII")] * 2)
    assert measure_reads(clean).adapter_hit is False


def test_identical_reads_look_duplicated(tmp_path: Path) -> None:
    path = tmp_path / "sample_R1.fastq"
    write_fastq(path, [("ACGTACGTACGT", "IIIIIIIIIIII")] * 4)

    quality = measure_reads(path)

    assert quality.duplication_estimate is not None
    assert quality.duplication_estimate > 0.5


def test_gzip_reads_are_measured(tmp_path: Path) -> None:
    path = tmp_path / "sample_R1.fastq.gz"
    write_fastq(path, [("ACGTACGT", "IIIIIIII")] * 2, gz=True)

    quality = measure_reads(path)

    assert quality.valid
    assert quality.n_reads_sampled == 2
    assert quality.q30_fraction == 1.0


def test_missing_and_empty_files_are_reported_not_raised(tmp_path: Path) -> None:
    missing = measure_reads(tmp_path / "missing.fastq.gz")
    assert not missing.valid
    assert missing.error == "unreadable"

    empty = tmp_path / "empty.fastq"
    empty.write_text("", encoding="utf-8")
    assert_not_raised = measure_reads(empty)
    assert not assert_not_raised.valid
    assert assert_not_raised.error == "empty"


def test_a_corrupt_gzip_stream_is_an_invalid_measurement(tmp_path: Path) -> None:
    path = tmp_path / "bad.fastq.gz"
    path.write_bytes(bytes.fromhex("1f8b0800000000000003") + b"\x00" * 20)

    quality = measure_reads(path)

    assert not quality.valid
    assert quality.error in {"unreadable", "malformed"}


def test_a_fasta_named_as_fastq_is_malformed(tmp_path: Path) -> None:
    path = tmp_path / "fake.fastq"
    path.write_text(">seq1\nACGTACGT\n>seq2\nACGTACGT\n", encoding="utf-8")

    quality = measure_reads(path)

    assert not quality.valid
    assert quality.error == "malformed"


def test_mismatched_quality_length_is_malformed(tmp_path: Path) -> None:
    path = tmp_path / "bad.fastq"
    path.write_text("@r1\nACGT\n+\nII\n", encoding="utf-8")

    quality = measure_reads(path)

    assert not quality.valid
    assert quality.error == "malformed"
