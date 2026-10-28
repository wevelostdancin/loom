"""Tests for dataset profiling (docs/pilot.md §3-5)."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from loom.explore.models import DataKind, Evidence, OrganismRef, ReadLayout
from loom.intake import build_profile


def write_gzip(path: Path, text: str) -> None:
    path.write_bytes(gzip.compress(text.encode("utf-8")))


def fastq(length: int = 10, reads: int = 2) -> str:
    return "".join(f"@r{i}\n{'A' * length}\n+\n{'I' * length}\n" for i in range(reads))


def test_profile_paired_gzip_and_csv_samplesheet(tmp_path: Path) -> None:
    for sample in ("S1", "S2"):
        for mate in ("R1", "R2"):
            write_gzip(tmp_path / f"{sample}_{mate}.fastq.gz", fastq())
    samplesheet = tmp_path / "samples.csv"
    samplesheet.write_text(
        "sample,fastq_1,fastq_2,condition\n"
        "S1,S1_R1.fastq.gz,S1_R2.fastq.gz,control\n"
        "S2,S2_R1.fastq.gz,S2_R2.fastq.gz,treatment\n",
        encoding="utf-8",
    )

    profile = build_profile(tmp_path)

    assert profile.kind is DataKind.RNASEQ
    assert profile.layout is ReadLayout.PAIRED
    assert profile.read_length == 10
    assert profile.n_samples == 2
    assert profile.samples == ["S1", "S2"]
    assert profile.samplesheet == str(samplesheet)
    assert profile.blockers == []
    assert all(isinstance(item, Evidence) for item in profile.evidence)
    assert any(item.source == "samplesheet" for item in profile.evidence)


def test_profile_tsv_samplesheet_and_task_kind(tmp_path: Path) -> None:
    write_gzip(tmp_path / "reads_R1.fastq.gz", fastq())
    write_gzip(tmp_path / "reads_R2.fastq.gz", fastq())
    samplesheet = tmp_path / "samples.tsv"
    samplesheet.write_text(
        "sample\tfastq_1\tfastq_2\tcondition\nS1\treads_R1.fastq.gz\treads_R2.fastq.gz\tcontrol\n",
        encoding="utf-8",
    )

    profile = build_profile(tmp_path, task_text="whole-genome assembly and annotation")

    assert profile.kind is DataKind.WGS
    assert profile.layout is ReadLayout.PAIRED
    assert profile.samples == ["S1"]
    assert profile.samplesheet == str(samplesheet)
    assert profile.blockers == []
    assert any(item.source == "task_text" for item in profile.evidence)


def test_profile_organism_match_confidence_and_margin(tmp_path: Path) -> None:
    for stem in ("escherichia_coli", "bacillus_subtilis"):
        write_gzip(tmp_path / f"{stem}_R1.fastq.gz", fastq())
        write_gzip(tmp_path / f"{stem}_R2.fastq.gz", fastq())
    panel = [
        OrganismRef(
            organism="Escherichia coli",
            assembly="GCF_000005845.2",
            pack="ecoli_k12",
            aliases=["E. coli", "Escherichia coli K-12"],
        ),
        OrganismRef(
            organism="Bacillus subtilis",
            assembly="GCF_000009045.1",
            pack="bsubtilis",
            aliases=["B. subtilis"],
        ),
        OrganismRef(
            organism="Escherichia albertii",
            assembly="GCF_000209265.1",
            pack="ealbertii",
            aliases=["E. albertii"],
        ),
    ]

    profile = build_profile(tmp_path, panel=panel, task_text="assemble GCF_000005845.2")

    assert [match.organism for match in profile.organism_matches] == [
        "Escherichia coli",
        "Bacillus subtilis",
        "Escherichia albertii",
    ]
    top, second, third = profile.organism_matches
    assert top.confidence == pytest.approx(0.9)
    assert top.margin == pytest.approx(0.2)
    assert top.method == "metadata_match"
    assert second.confidence == pytest.approx(0.7)
    assert third.confidence == pytest.approx(0.55)
    assert top.evidence
    assert any("GCF_000005845.2" in item.detail for item in top.evidence)


def test_profile_mixed_layout_and_basename_samples(tmp_path: Path) -> None:
    for stem in ("pair1", "pair2"):
        write_gzip(tmp_path / f"{stem}_R1.fastq.gz", fastq())
        write_gzip(tmp_path / f"{stem}_R2.fastq.gz", fastq())
    write_gzip(tmp_path / "orphan_R1.fastq.gz", fastq())

    profile = build_profile(tmp_path)

    assert profile.layout is ReadLayout.MIXED
    assert profile.samples == ["orphan", "pair1", "pair2"]
    assert profile.n_samples == 3
    assert profile.blockers == ["no_samplesheet", "mixed_layout", "unknown_kind"]


def test_profile_empty_dir_reports_blockers(tmp_path: Path) -> None:
    profile = build_profile(tmp_path)

    assert profile.data_dir == str(tmp_path)
    assert profile.kind is DataKind.UNKNOWN
    assert profile.layout is ReadLayout.UNKNOWN
    assert profile.read_length is None
    assert profile.n_samples == 0
    assert profile.samples == []
    assert profile.samplesheet is None
    assert profile.organism_matches == []
    assert profile.blockers == ["no_fastq", "no_samplesheet", "unknown_kind"]
