"""Scientific reproducibility metrics beyond the MVP overlap/correlation pair.

These pin the claims the metrics make: a rank correlation that survives
outliers, a direction check that catches flipped effects, a variant F1 and a
scale-free assembly N50 ratio. Each metric returns None when it cannot be
computed, and the verdict never counts an incomputable metric as met.
"""

from __future__ import annotations

import pytest

from loom.provenance.verdict import (
    AssemblyN50RatioMetric,
    ConcordantDirectionMetric,
    SpearmanLog2FcMetric,
    VariantF1Metric,
    Verdict,
    compute_verdict,
    metrics_for,
)
from loom.registry.enums import AnalysisType


def test_spearman_is_exact_for_a_monotone_non_linear_relationship() -> None:
    """x cubed is monotone but far from linear: ranks agree, Pearson does not."""
    genes = [f"g{index}" for index in range(6)]
    expected = {gene: float(index) for index, gene in enumerate(genes)}
    produced = {gene: float(index) ** 3 for index, gene in enumerate(genes)}

    value = SpearmanLog2FcMetric().compute({"log2fc": expected}, {"log2fc": produced})

    assert value == pytest.approx(1.0)


def test_spearman_is_minus_one_for_an_inverted_order() -> None:
    expected = {"a": -2.0, "b": -1.0, "c": 1.0, "d": 2.0}
    produced = {"a": 2.0, "b": 1.0, "c": -1.0, "d": -2.0}

    value = SpearmanLog2FcMetric().compute({"log2fc": expected}, {"log2fc": produced})

    assert value == pytest.approx(-1.0)


def test_spearman_shares_average_ranks_for_ties() -> None:
    expected = {"a": 1.0, "b": 1.0, "c": 2.0, "d": 3.0}
    produced = {"a": 1.0, "b": 1.0, "c": 2.0, "d": 3.0}

    value = SpearmanLog2FcMetric().compute({"log2fc": expected}, {"log2fc": produced})

    assert value == pytest.approx(1.0)


def test_spearman_needs_two_common_genes() -> None:
    assert SpearmanLog2FcMetric().compute({"log2fc": {"a": 1.0}}, {"log2fc": {"a": 1.0}}) is None
    assert SpearmanLog2FcMetric().compute({}, {}) is None


def test_concordant_direction_catches_a_flipped_effect() -> None:
    expected = {"a": 1.0, "b": 2.0, "c": -1.0}
    produced = {"a": 5.0, "b": 3.0, "c": 4.0}  # c flipped sign

    value = ConcordantDirectionMetric().compute({"log2fc": expected}, {"log2fc": produced})

    assert value == pytest.approx(2 / 3)


def test_concordant_direction_ignores_zero_effects() -> None:
    expected = {"a": 1.0, "b": 0.0}
    produced = {"a": 2.0, "b": 0.0}

    value = ConcordantDirectionMetric().compute({"log2fc": expected}, {"log2fc": produced})

    assert value == pytest.approx(1.0)


def test_variant_f1_is_one_for_an_identical_set() -> None:
    variants = ["chr1:100:A:T", "chr2:200:C:G"]

    value = VariantF1Metric().compute({"variants": variants}, {"variants": variants})

    assert value == pytest.approx(1.0)


def test_variant_f1_rewards_precision_and_recall_together() -> None:
    expected = ["chr1:100:A:T", "chr2:200:C:G"]
    produced = ["chr1:100:A:T", "chr3:300:G:A"]

    value = VariantF1Metric().compute({"variants": expected}, {"variants": produced})

    assert value == pytest.approx(0.5)


def test_variant_f1_is_zero_when_nothing_matches() -> None:
    value = VariantF1Metric().compute({"variants": ["chr1:100:A:T"]}, {"variants": ["chr9:9:G:C"]})

    assert value == pytest.approx(0.0)


def test_assembly_n50_ratio_is_scale_free_and_symmetric() -> None:
    metric = AssemblyN50RatioMetric()

    assert metric.compute({"n50": 1000}, {"n50": 1000}) == pytest.approx(1.0)
    assert metric.compute({"n50": 1000}, {"n50": 500}) == pytest.approx(0.5)
    assert metric.compute({"n50": 500}, {"n50": 1000}) == pytest.approx(0.5)
    assert metric.compute({"n50": 0}, {"n50": 1000}) is None


def test_the_new_metrics_are_bound_to_their_analysis_types() -> None:
    rnaseq = {metric.name for metric in metrics_for(AnalysisType.RNASEQ_DE)}
    variants = {metric.name for metric in metrics_for(AnalysisType.VARIANT_CALLING)}
    assembly = {metric.name for metric in metrics_for(AnalysisType.GENOME_ASSEMBLY)}

    assert {"spearman_log2fc", "concordant_direction_fraction"} <= rnaseq
    assert "variant_f1" in variants
    assert "assembly_n50_ratio" in assembly


def test_a_rank_correlation_alone_can_make_a_verdict() -> None:
    """A pipeline that declares only the new threshold gets a real verdict."""
    genes = [f"g{index}" for index in range(5)]
    expected = {gene: float(index) for index, gene in enumerate(genes)}
    produced = {gene: float(index) * 2 for index, gene in enumerate(genes)}

    result = compute_verdict(
        {"log2fc": expected},
        {"log2fc": produced},
        {"spearman_log2fc": 0.9},
        analysis_type=AnalysisType.RNASEQ_DE,
    )

    assert result.verdict is Verdict.REPRODUCED
    assert [row.name for row in result.metrics] == ["spearman_log2fc"]


def test_an_incomputable_metric_is_never_counted_as_met() -> None:
    result = compute_verdict(
        {"variants": []},
        {"variants": ["chr1:100:A:T"]},
        {"variant_f1": 0.8},
        analysis_type=AnalysisType.VARIANT_CALLING,
    )

    assert result.verdict is Verdict.NOT_REPRODUCED_UNEXPLAINED
    assert result.metrics[0].value is None
    assert result.metrics[0].passed is False


# ---------------------------------------------------------------------------
# Declared metrics: expected_results.metrics without a code change
# ---------------------------------------------------------------------------


def test_a_declared_metric_is_compared_with_the_min_direction() -> None:
    ground_truth = {"metrics": {"custom_auc": 0.9}}
    outputs = {"metrics": {"custom_auc": 0.95}}

    result = compute_verdict(ground_truth, outputs, {"custom_auc": 0.9})

    assert result.verdict is Verdict.REPRODUCED
    row = result.metrics[0]
    assert row.name == "custom_auc"
    assert row.value == pytest.approx(0.95)
    assert row.threshold == pytest.approx(0.9)
    assert row.passed is True
    assert row.direction == "min"


def test_a_declared_metric_below_its_threshold_fails() -> None:
    ground_truth = {"metrics": {"custom_auc": 0.9}}
    outputs = {"metrics": {"custom_auc": 0.5}}

    result = compute_verdict(ground_truth, outputs, {"custom_auc": 0.9})

    assert result.verdict is Verdict.NOT_REPRODUCED_UNEXPLAINED
    assert result.metrics[0].passed is False


def test_a_declared_metric_without_data_is_not_passed() -> None:
    ground_truth = {"metrics": {"custom_auc": 0.9}}
    outputs = {"metrics": {}}

    result = compute_verdict(ground_truth, outputs, {"custom_auc": 0.9})

    assert result.metrics[0].value is None
    assert result.metrics[0].passed is False
    assert result.verdict is Verdict.NOT_REPRODUCED_UNEXPLAINED


def test_a_registered_metric_is_not_repeated_as_declared() -> None:
    ground_truth = {"de_genes": "A,B", "metrics": {"overlap_de_genes": 1.0}}
    outputs = {"de_genes": "A,B", "metrics": {"overlap_de_genes": 1.0}}

    result = compute_verdict(
        ground_truth,
        outputs,
        {"overlap_de_genes": 0.9},
        analysis_type=AnalysisType.RNASEQ_DE,
    )

    assert [row.name for row in result.metrics] == ["overlap_de_genes"]
    assert result.verdict is Verdict.REPRODUCED


def test_declared_and_registered_metrics_must_both_pass() -> None:
    ground_truth = {"de_genes": "A,B", "metrics": {"custom_auc": 0.9}}
    outputs = {"de_genes": "A,B", "metrics": {"custom_auc": 0.5}}

    result = compute_verdict(
        ground_truth,
        outputs,
        {"overlap_de_genes": 0.9, "custom_auc": 0.9},
        analysis_type=AnalysisType.RNASEQ_DE,
    )

    assert result.verdict is Verdict.NOT_REPRODUCED_UNEXPLAINED
    assert {row.name for row in result.metrics} == {"overlap_de_genes", "custom_auc"}
