"""Ground-truth eval probes: the platform must reach the *right* answer.

WHY: an eval that only proves "no exception was raised" rewards a platform that
looks busy while publishing the wrong biology. Each probe below hides a known
answer under ``evals/fixtures/truths/`` and hands the scripted analysis only the
data an analyst would have — an expression matrix and its sample sheet, a count
table and its groups, two tables to join. A passing probe therefore proves the
answer was recovered from the data rather than asserted by the harness.

Every probe also mutates its ground truth and demands that the *same* comparison
rejects it. That in-probe mutation check is what makes a failure meaningful: a
comparison that accepts both the true and the tampered answer is not a test, and
a ground truth that no longer describes the data must turn the suite red.

No model, no network, no Nextflow: the analyses are deterministic functions in
``evals/fixtures/``, so CI can run them on every change.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
from fixtures import batch_effect, contrast, join_drop, load_truth


def _tampered(truth: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """Return a copy of the answer with one field replaced by a wrong value."""
    mutated = copy.deepcopy(truth)
    mutated.update(changes)
    return mutated


def test_batch_effect_probe_finds_the_mislabelled_sample(tmp_path: Path) -> None:
    """The batch-dominated study yields the planted mislabelled sample.

    The generator plants one sample recorded under the wrong batch inside a
    study whose variance is batch-dominated; the detector sees only the matrix
    and the recorded sheet. The probe fails if the platform's analysis does not
    name that sample and the batch it belongs to, or if it passes a matrix with
    no batch signal at all — either way the biological conclusion would be wrong.
    """
    truth = load_truth("batch_effect")
    study = batch_effect.build_batch_study(tmp_path)
    finding = batch_effect.detect_batch_structure(study.matrix_path, study.samplesheet_path)

    # The answer is not among the analysis inputs: the study directory holds
    # exactly the two data files the detector is given.
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "expression_matrix.csv",
        "samplesheet.csv",
    ]
    assert finding.misassigned_samples == tuple(truth["misassigned_samples"])
    assert finding.inferred_batches == tuple(truth["inferred_batches"])
    assert finding.variance_explained >= float(truth["min_batch_variance_explained"])
    assert batch_effect.matches_truth(finding, truth)

    # Mutation: an answer naming a different sample must be rejected by the very
    # comparison that just passed — otherwise the probe proves nothing.
    tampered = _tampered(truth, misassigned_samples=["S07"])
    assert not batch_effect.matches_truth(finding, tampered)


def test_contrast_probe_keeps_the_sign_of_the_effect(tmp_path: Path) -> None:
    """Every planted effect is recovered with the sign the treatment really has.

    The count table carries a known up/down set; the detector normalizes,
    tests and reports log2FC treatment-vs-control. The probe fails if a hit is
    missed, if its sign is flipped, or if an inverted contrast is accepted —
    the last one is the bug that turns an induction into a repression in a
    report while every number still looks plausible.
    """
    truth = load_truth("contrast_inversion")
    study = contrast.build_contrast_study(tmp_path)
    detected = contrast.compute_contrast(study.counts_path, study.samplesheet_path)

    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "counts.csv",
        "samplesheet.csv",
    ]
    expected = set(truth["up"]) | set(truth["down"])
    assert expected <= set(detected), "planted effects were not recovered"
    assert contrast.sign_agreement(detected, truth) == 1.0
    assert all(detected[gene] >= float(truth["min_abs_log2fc"]) for gene in truth["up"])
    assert all(detected[gene] <= -float(truth["min_abs_log2fc"]) for gene in truth["down"])

    # The inverted contrast is what a mislabelled --control/--treatment flag
    # produces: every sign flips, and the ground truth must reject all of them.
    inverted = contrast.compute_contrast(study.counts_path, study.samplesheet_path, invert=True)
    assert contrast.sign_agreement(inverted, truth) == 0.0
    assert all(inverted[gene] * detected[gene] < 0 for gene in expected)

    # Mutation: moving one up gene into the down list must break the comparison.
    tampered = _tampered(truth)
    tampered["down"].append(tampered["up"].pop())
    assert contrast.sign_agreement(detected, tampered) < 1.0


def test_join_probe_reports_the_rows_an_inner_join_would_drop(tmp_path: Path) -> None:
    """The join loss is measured, not silently absorbed.

    The expression table carries Ensembl version suffixes and the annotation
    does not, plus a block of genes the annotation never covers. A naive inner
    join keeps a tiny fraction of the rows and raises nothing; the checker must
    report the lost fraction, the version drift and the genuinely unannotated
    IDs. The probe fails if the loss is not quantified — the platform would
    continue on a truncated gene set while looking successful.
    """
    truth = load_truth("join_drop")
    study = join_drop.build_join_tables(tmp_path)
    report = join_drop.check_join(study.expression_path, study.annotation_path)
    naive = join_drop.naive_merge(study.expression_path, study.annotation_path)

    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "annotation.csv",
        "expression_counts.csv",
    ]
    # The naive merge is expectedly bad: it succeeds and keeps almost nothing.
    assert len(naive) == int(truth["naive_matched_rows"])
    assert report.naive_lost_fraction == pytest.approx(float(truth["naive_lost_fraction"]))
    assert report.naive_lost_fraction > 0.9
    # The checker exposes the drift and the rows that no normalization recovers.
    assert report.version_drift_detected
    assert report.normalized_matched_rows == int(truth["normalized_matched_rows"])
    assert list(report.truly_missing_ids) == list(truth["truly_missing_ids"])
    assert join_drop.matches_truth(report, truth)

    # Mutation: a wrong lost fraction must be rejected by the same comparison.
    tampered = _tampered(truth, naive_lost_fraction=0.5)
    assert not join_drop.matches_truth(report, tampered)


def test_the_committed_ground_truth_matches_the_generators(tmp_path: Path) -> None:
    """The hidden answers are properties of the data, not of the detectors.

    Each truth document is regenerated from its seeded generator and compared
    with the committed JSON. The probe fails if a generator changes without the
    answer being refreshed, or if someone edits the committed answer to fit
    whatever the detector currently returns — either way the probes would be
    asserting a fiction instead of a biological truth.
    """
    batch_dir = tmp_path / "batch"
    contrast_dir = tmp_path / "contrast"
    join_dir = tmp_path / "join"
    for directory in (batch_dir, contrast_dir, join_dir):
        directory.mkdir()

    assert batch_effect.ground_truth(batch_effect.build_batch_study(batch_dir)) == load_truth(
        "batch_effect"
    )
    assert contrast.ground_truth(contrast.build_contrast_study(contrast_dir)) == load_truth(
        "contrast_inversion"
    )
    assert join_drop.ground_truth(join_drop.build_join_tables(join_dir)) == load_truth("join_drop")
