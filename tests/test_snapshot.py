"""DatasetSnapshot: what exactly was analysed (docs/pilot.md D1, §6.2)."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest
from pydantic import ValidationError

from loom.intake.snapshot import DatasetSnapshot, build_snapshot, check_snapshot

FASTQ_R1 = "@read1\nACGTACGT\n+\nIIIIIIII\n"
FASTQ_R2 = "@read1\nTGCATGCA\n+\nIIIIIIII\n"


def write_pair(root: Path, sample: str = "S1") -> None:
    (root / f"{sample}_R1.fastq").write_text(FASTQ_R1, encoding="utf-8")
    (root / f"{sample}_R2.fastq").write_text(FASTQ_R2, encoding="utf-8")


def write_sheet(root: Path, sample: str = "S1") -> None:
    (root / "samplesheet.csv").write_text(
        f"sample,fastq_1,fastq_2\n{sample},{sample}_R1.fastq,{sample}_R2.fastq\n",
        encoding="utf-8",
    )


def test_snapshot_records_files_hashes_roles_and_samples(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_pair(dataset)
    write_sheet(dataset)

    snapshot = build_snapshot(dataset, task_text="E. coli WGS")

    assert snapshot.snapshot_id.startswith("snap-")
    assert snapshot.declared_assay == "wgs"
    assert snapshot.assay_source == "task_text"
    assert snapshot.sample_ids == ("S1",)
    assert snapshot.pairing == (("S1_R1.fastq", "S1_R2.fastq"),)
    assert snapshot.blockers == ()

    roles = {file.path: file.role.value for file in snapshot.files}
    assert roles["S1_R1.fastq"] == "fastq"
    assert roles["samplesheet.csv"] == "samplesheet"
    assert all(len(file.sha256) == 64 for file in snapshot.files)
    assert all(file.size > 0 for file in snapshot.files)


def test_snapshot_never_records_absolute_paths(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_pair(dataset)
    write_sheet(dataset)

    snapshot = build_snapshot(dataset)
    payload = snapshot.model_dump_json()

    assert str(tmp_path) not in payload
    assert all(not file.path.startswith("/") for file in snapshot.files)
    assert snapshot.data_dir_name == "dataset"


def test_snapshot_is_stable_and_has_a_manifest_hash(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_pair(dataset)

    first = build_snapshot(dataset)
    second = build_snapshot(dataset)

    assert first.manifest_sha256 == second.manifest_sha256
    assert first.snapshot_id == second.snapshot_id
    assert len(first.manifest_sha256) == 64


def test_snapshot_detects_a_changed_file(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_pair(dataset)
    snapshot = build_snapshot(dataset)

    (dataset / "S1_R1.fastq").write_text(FASTQ_R1 + FASTQ_R1, encoding="utf-8")
    recheck = check_snapshot(snapshot, dataset)

    assert recheck.unchanged is False
    assert recheck.changed_paths == ["S1_R1.fastq"]
    assert recheck.manifest_sha256 != snapshot.manifest_sha256


def test_snapshot_detects_added_and_removed_files(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_pair(dataset)
    snapshot = build_snapshot(dataset)

    (dataset / "S1_R2.fastq").unlink()
    (dataset / "extra.fastq").write_text(FASTQ_R1, encoding="utf-8")
    recheck = check_snapshot(snapshot, dataset)

    assert recheck.unchanged is False
    assert set(recheck.changed_paths) == {"S1_R2.fastq", "extra.fastq"}


def test_missing_reads_are_a_blocker(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "notes.txt").write_text("nothing to analyse", encoding="utf-8")

    snapshot = build_snapshot(dataset)

    assert "no_fastq" in snapshot.blockers
    assert snapshot.sample_ids == ()
    assert snapshot.declared_assay is None
    assert snapshot.assay_source == "none"


def test_unreadable_and_empty_reads_are_blockers(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "broken.fastq").write_text("not a fastq record at all", encoding="utf-8")
    (dataset / "empty.fastq").write_text("", encoding="utf-8")

    snapshot = build_snapshot(dataset)

    assert "unreadable_fastq" in snapshot.blockers
    assert "empty_fastq" in snapshot.blockers


def test_gzip_reads_are_probed_by_magic_bytes(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    with gzip.open(dataset / "S1.fastq.gz", "wt", encoding="utf-8") as handle:
        handle.write(FASTQ_R1)

    snapshot = build_snapshot(dataset)
    file = next(item for item in snapshot.files if item.path == "S1.fastq.gz")

    assert file.role.value == "fastq"
    assert file.readable is True
    assert snapshot.sample_ids == ("S1",)
    assert snapshot.blockers == ()


def test_a_lone_mate_is_recorded_as_an_orphan(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "S1_R1.fastq").write_text(FASTQ_R1, encoding="utf-8")

    snapshot = build_snapshot(dataset)

    assert "orphan_mates" in snapshot.blockers
    assert snapshot.pairing == ()


def test_samples_come_from_the_samplesheet_when_present(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_pair(dataset, sample="A")
    write_pair(dataset, sample="B")
    write_sheet(dataset, sample="A")

    snapshot = build_snapshot(dataset)

    assert snapshot.sample_ids == ("A",)


def test_snapshot_is_immutable_and_strict() -> None:
    snapshot = DatasetSnapshot(
        snapshot_id="snap-1",
        created_at="2026-10-28T00:00:00+00:00",
        data_dir_name="dataset",
        files=[],
        sample_ids=[],
        pairing=[],
        declared_assay=None,
        assay_source="none",
        blockers=["no_fastq"],
        manifest_sha256="a" * 64,
    )

    with pytest.raises(ValidationError):
        snapshot.snapshot_id = "snap-2"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        DatasetSnapshot.model_validate({**snapshot.model_dump(), "unexpected": 1})
    with pytest.raises(AttributeError):
        snapshot.files.append(snapshot.files[0])  # type: ignore[attr-defined]


def test_a_missing_folder_yields_a_no_fastq_snapshot(tmp_path) -> None:
    snapshot = build_snapshot(tmp_path / "does-not-exist")

    assert snapshot.files == ()
    assert "no_fastq" in snapshot.blockers
    assert snapshot.sample_ids == ()
