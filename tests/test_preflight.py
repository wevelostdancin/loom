"""Refusal before compute for unanalysable data (docs/pilot.md D6)."""

from __future__ import annotations

from loom.decision.preflight import refuse_unless_analysable
from loom.explore.models import DecisionAction
from loom.intake.profile import build_profile
from loom.intake.snapshot import build_snapshot

FASTQ = "@read1\nACGTACGT\n+\nIIIIIIII\n"


def write_pair(root) -> None:
    (root / "S1_R1.fastq").write_text(FASTQ, encoding="utf-8")
    (root / "S1_R2.fastq").write_text(FASTQ, encoding="utf-8")


def test_analysable_data_is_not_refused(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_pair(dataset)

    snapshot = build_snapshot(dataset)
    profile = build_profile(dataset)

    assert refuse_unless_analysable(snapshot, profile) is None


def test_a_folder_without_reads_is_refused_terminal(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "notes.txt").write_text("nothing here", encoding="utf-8")

    decision = refuse_unless_analysable(build_snapshot(dataset), build_profile(dataset))

    assert decision is not None
    assert decision.action is DecisionAction.REFUSE
    assert decision.gate == "admission"
    assert decision.blocked_on == "no_reads"
    assert decision.snapshot_id.startswith("snap-")
    assert "FASTQ" in decision.reasons[0]


def test_unreadable_reads_are_refused(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "broken.fastq").write_text("not a fastq", encoding="utf-8")

    decision = refuse_unless_analysable(build_snapshot(dataset), build_profile(dataset))

    assert decision is not None
    assert decision.blocked_on == "unreadable_reads"


def test_empty_reads_are_refused(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "empty.fastq").write_text("", encoding="utf-8")

    decision = refuse_unless_analysable(build_snapshot(dataset), build_profile(dataset))

    assert decision is not None
    assert decision.blocked_on == "empty_reads"


def test_orphan_mates_are_refused(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "S1_R1.fastq").write_text(FASTQ, encoding="utf-8")

    decision = refuse_unless_analysable(build_snapshot(dataset), build_profile(dataset))

    assert decision is not None
    assert decision.blocked_on == "orphan_reads"
    assert decision.options


def test_a_snapshot_without_samples_is_refused(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_pair(dataset)
    snapshot = build_snapshot(dataset).model_copy(update={"sample_ids": []})

    decision = refuse_unless_analysable(snapshot, build_profile(dataset))

    assert decision is not None
    assert decision.blocked_on == "no_samples"
