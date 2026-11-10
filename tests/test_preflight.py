"""Refusal before compute for unanalysable data (docs/pilot.md D6)."""

from __future__ import annotations

from loom.decision.preflight import admission_decision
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

    assert admission_decision(snapshot, profile) is None


def test_a_folder_without_reads_is_refused_terminal(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "notes.txt").write_text("nothing here", encoding="utf-8")

    decision = admission_decision(build_snapshot(dataset), build_profile(dataset))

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

    decision = admission_decision(build_snapshot(dataset), build_profile(dataset))

    assert decision is not None
    assert decision.blocked_on == "unreadable_reads"


def test_empty_reads_are_refused(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "empty.fastq").write_text("", encoding="utf-8")

    decision = admission_decision(build_snapshot(dataset), build_profile(dataset))

    assert decision is not None
    assert decision.blocked_on == "empty_reads"


def test_orphan_mates_are_refused(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "S1_R1.fastq").write_text(FASTQ, encoding="utf-8")

    decision = admission_decision(build_snapshot(dataset), build_profile(dataset))

    assert decision is not None
    assert decision.blocked_on == "orphan_reads"
    assert decision.options


def test_a_cohort_passes_admission_without_asking(tmp_path) -> None:
    """A folder of several samples is a normal dataset, not an ambiguity.

    The single-isolate rule belonged to the pilot: it stopped every RNA-seq
    comparison and every set of isolates for a human who could only delete
    files. The cohort is planned from the profile instead.
    """
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    for sample in ("A", "B", "C"):
        (dataset / f"{sample}_R1.fastq").write_text(FASTQ, encoding="utf-8")
        (dataset / f"{sample}_R2.fastq").write_text(FASTQ, encoding="utf-8")

    snapshot = build_snapshot(dataset)
    profile = build_profile(dataset)

    assert len(snapshot.sample_ids) == 3
    assert profile.n_samples == 3
    assert admission_decision(snapshot, profile) is None


def test_a_mixed_layout_is_an_ask(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_pair(dataset)
    # The same sample also as a single-end file: one sample, two layouts.
    (dataset / "S1.fastq").write_text(FASTQ, encoding="utf-8")

    snapshot = build_snapshot(dataset)
    profile = build_profile(dataset)
    assert "mixed_layout" in profile.blockers

    decision = admission_decision(snapshot, profile)

    assert decision is not None
    assert decision.action is DecisionAction.ASK
    assert "mixed" in decision.reasons[0]


def test_a_snapshot_without_samples_is_refused(tmp_path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_pair(dataset)
    snapshot = build_snapshot(dataset).model_copy(update={"sample_ids": []})

    decision = admission_decision(snapshot, build_profile(dataset))

    assert decision is not None
    assert decision.blocked_on == "no_samples"
