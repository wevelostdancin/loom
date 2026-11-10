"""Reproducibility verdicts (WP5, tech-spec §12).

``compute_verdict`` compares pipeline outputs against the ground truth from
``analysis.yaml`` using placeholder MVP metrics and lowers the verdict
according to the WP4 intervention log (§2.6 product-plan):

- ``infrastructural`` / ``cosmetic`` interventions do not lower the verdict;
- ``parametric`` lowers it to ``reproduced_with_interventions``;
- ``structural`` requires human confirmation;
- metrics below thresholds without an explanation →
  ``not_reproduced_unexplained``, with an explanation (e.g. an LLM
  interpretation) → ``not_reproduced_explained``.

Calibration framework: the :class:`Metric` protocol + the metric registry
(:func:`register_metric` / :func:`metrics_for`). Full calibration
(hypergeometric test, bootstrap-CI, genomic inflation λ, UniFrac/Bray-Curtis)
is v1.0 — NOT implemented here (§12).

Placeholder MVP metrics (§12, thresholds from ``pipeline.yaml.thresholds``):

- RNA-seq DE: overlap of DE genes ≥ ``overlap_de_genes`` AND Pearson
  correlation of log2FC ≥ ``log2fc_correlation``;
- 16S: genus-level taxon overlap ≥ ``overlap_taxa_genus``.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from loom.healing.interventions import InterventionType
from loom.registry.enums import AnalysisType

logger = logging.getLogger(__name__)

__all__ = [
    "AssemblyN50RatioMetric",
    "ConcordantDirectionMetric",
    "Log2FcCorrelationMetric",
    "Metric",
    "MetricResult",
    "OverlapDeGenesMetric",
    "SpearmanLog2FcMetric",
    "TaxonGenusOverlapMetric",
    "VariantF1Metric",
    "Verdict",
    "VerdictCategory",
    "VerdictResult",
    "compute_qc_verdict",
    "compute_verdict",
    "metrics_for",
    "register_metric",
]


class VerdictCategory(StrEnum):
    """What question a verdict answers (§12 extension for QC)."""

    REPRODUCIBILITY = "reproducibility"
    QUALITY = "quality"


class Verdict(StrEnum):
    """Reproducibility and data-quality verdicts (§12)."""

    REPRODUCED = "reproduced"
    REPRODUCED_WITH_INTERVENTIONS = "reproduced_with_interventions"
    REQUIRES_HUMAN_CONFIRMATION = "requires_human_confirmation"
    NOT_REPRODUCED_EXPLAINED = "not_reproduced_explained"
    NOT_REPRODUCED_UNEXPLAINED = "not_reproduced_unexplained"
    #: Data-quality verdicts (QC pipeline): never mixed with reproducibility.
    QC_PASS = "qc_pass"
    QC_WARN = "qc_warn"
    QC_FAIL = "qc_fail"
    QC_UNVERIFIABLE = "qc_unverifiable"


@dataclass(frozen=True)
class MetricResult:
    """Outcome of one metric computation against its threshold (§12).

    Attributes:
        name: Metric name (registry key).
        value: Computed metric value; ``None`` when the metric could not be
            computed (missing data on either side) — reported as ``n/a``.
        threshold: Required minimum from ``pipeline.yaml.thresholds``.
        passed: ``value`` is not ``None`` and meets the threshold.

    """

    name: str
    value: float | None
    threshold: float
    passed: bool
    #: min = higher is better; max = lower is better (duplication, adapters).
    direction: str = "min"


@dataclass(frozen=True)
class VerdictResult:
    """Verdict plus the evidence it was derived from (§12).

    Attributes:
        verdict: One of the five §12 verdicts.
        metrics: Per-metric results (evidence for the report, §14.2).
        interventions_count: Number of interventions in the WP4 log.
        explanation: Human-readable reason when the verdict is
            ``not_reproduced_explained``; ``None`` otherwise.
        divergence: Evidence of how the outputs differ from the ground truth
            (see :func:`explain_divergence`). Deliberately NOT an
            explanation: a divergence is a symptom, and promoting a symptom
            to "explained" would hide the case the report calls the
            interesting one.

    """

    verdict: Verdict
    metrics: tuple[MetricResult, ...]
    interventions_count: int
    explanation: str | None = None
    category: VerdictCategory = VerdictCategory.REPRODUCIBILITY
    divergence: str | None = None


@runtime_checkable
class Metric(Protocol):
    """Calibration framework contract (§12): one reproducibility metric.

    A metric reads named entries from the ground truth and the outputs and
    returns a single number, or ``None`` when it cannot be computed (missing
    or malformed data — the verdict logic treats it as "not met").

    Attributes:
        name: Registry key (also the report row label).
        threshold_key: Key in ``pipeline.yaml.thresholds`` holding the
            required minimum for this metric.

    """

    name: str
    threshold_key: str

    def compute(self, ground_truth: Mapping[str, Any], outputs: Mapping[str, Any]) -> float | None:
        """Compute the metric value, or ``None`` when not computable."""
        ...  # pragma: no cover


# --- metric registry (calibration framework, §12) -----------------------------


_METRICS: dict[str, Metric] = {}
_ANALYSIS_TYPE_METRICS: dict[str, tuple[str, ...]] = {}


def register_metric(metric: Metric, analysis_types: Iterable[str | AnalysisType] = ()) -> None:
    """Add a metric to the registry and bind it to analysis types (§12).

    Args:
        metric: The metric implementation.
        analysis_types: :class:`~loom.registry.enums.AnalysisType` values (or
            their string values) whose pipelines use this metric.

    """
    _METRICS[metric.name] = metric
    for analysis_type in analysis_types:
        key = analysis_type.value if isinstance(analysis_type, AnalysisType) else str(analysis_type)
        bound = _ANALYSIS_TYPE_METRICS.get(key, ())
        if metric.name not in bound:
            _ANALYSIS_TYPE_METRICS[key] = (*bound, metric.name)


def metrics_for(analysis_type: str | AnalysisType | None) -> list[Metric]:
    """Metrics bound to an analysis type; all registered metrics when ``None``.

    Args:
        analysis_type: :class:`~loom.registry.enums.AnalysisType` value or its
            string form; ``None`` → every registered metric.

    Returns:
        Metrics in registration order (deterministic for reports/tests).

    """
    if analysis_type is None:
        return list(_METRICS.values())
    key = analysis_type.value if isinstance(analysis_type, AnalysisType) else str(analysis_type)
    names = _ANALYSIS_TYPE_METRICS.get(key, ())
    return [_METRICS[name] for name in names if name in _METRICS]


# --- placeholder MVP metrics (§12) ---------------------------------------------


def _as_labels(value: Any) -> set[str] | None:
    """Coerce a ground-truth/outputs entry into a label set.

    Accepts a label set/sequence (the file-backed expected-results form,
    :mod:`loom.provenance.expected`) or one comma/newline-separated string
    (``analysis.yaml.ground_truth`` is ``dict[str, str]``, §6.2).
    """
    if isinstance(value, str):
        parts = [part.strip() for part in value.replace("\n", ",").split(",")]
        return {part for part in parts if part}
    if isinstance(value, Iterable) and not isinstance(value, (str, bytes, Mapping)):
        return {str(item) for item in value}
    return None


class OverlapDeGenesMetric:
    """Fraction of ground-truth DE genes reproduced (§12: ≥ ``overlap_de_genes``).

    Expects ``ground_truth["de_genes"]`` and ``outputs["de_genes"]`` — gene
    label sets (see :func:`_as_labels`).
    """

    name = "overlap_de_genes"
    threshold_key = "overlap_de_genes"

    def compute(self, ground_truth: Mapping[str, Any], outputs: Mapping[str, Any]) -> float | None:
        """|ground truth ∩ outputs| / |ground truth|; ``None`` without data."""
        expected = _as_labels(ground_truth.get("de_genes"))
        produced = _as_labels(outputs.get("de_genes"))
        if not expected or produced is None:
            return None
        return len(expected & produced) / len(expected)


class Log2FcCorrelationMetric:
    """Pearson correlation of log2FC over common genes (§12: ≥ ``log2fc_correlation``).

    Expects ``ground_truth["log2fc"]`` and ``outputs["log2fc"]`` — mappings
    ``gene → log2FC``. Needs at least 2 common genes to be computable.
    """

    name = "log2fc_correlation"
    threshold_key = "log2fc_correlation"

    def compute(self, ground_truth: Mapping[str, Any], outputs: Mapping[str, Any]) -> float | None:
        """Pearson r over common genes; ``None`` with fewer than 2 points."""
        expected = ground_truth.get("log2fc")
        produced = outputs.get("log2fc")
        if not isinstance(expected, Mapping) or not isinstance(produced, Mapping):
            return None
        common = sorted(set(expected) & set(produced))
        if len(common) < 2:
            return None
        xs = [float(expected[gene]) for gene in common]
        ys = [float(produced[gene]) for gene in common]
        return _pearson(xs, ys)


class TaxonGenusOverlapMetric:
    """Genus-level taxon overlap for 16S analyses (§12: ≥ ``overlap_taxa_genus``).

    Expects ``ground_truth["taxa_genus"]`` and ``outputs["taxa_genus"]`` —
    genus label sets (see :func:`_as_labels`).
    """

    name = "overlap_taxa_genus"
    threshold_key = "overlap_taxa_genus"

    def compute(self, ground_truth: Mapping[str, Any], outputs: Mapping[str, Any]) -> float | None:
        """|ground truth ∩ outputs| / |ground truth|; ``None`` without data."""
        expected = _as_labels(ground_truth.get("taxa_genus"))
        produced = _as_labels(outputs.get("taxa_genus"))
        if not expected or produced is None:
            return None
        return len(expected & produced) / len(expected)


class Q30FractionMetric:
    """Fraction of bases at Phred >= 30 (min threshold)."""

    name = "q30_fraction"
    threshold_key = "q30_fraction_min"
    direction = "min"

    def compute(self, ground_truth: Mapping[str, Any], outputs: Mapping[str, Any]) -> float | None:
        value = outputs.get("q30_fraction")
        return _as_float(value)


class PerBaseQualityMetric:
    """Mean per-base quality (min threshold)."""

    name = "per_base_quality"
    threshold_key = "per_base_quality_min"
    direction = "min"

    def compute(self, ground_truth: Mapping[str, Any], outputs: Mapping[str, Any]) -> float | None:
        return _as_float(outputs.get("per_base_quality"))


class DuplicationRateMetric:
    """Read duplication fraction (max threshold)."""

    name = "duplication_rate"
    threshold_key = "duplication_rate_max"
    direction = "max"

    def compute(self, ground_truth: Mapping[str, Any], outputs: Mapping[str, Any]) -> float | None:
        return _as_float(outputs.get("duplication_rate"))


class AdapterContaminationMetric:
    """Adapter contamination fraction (max threshold)."""

    name = "adapter_contamination"
    threshold_key = "adapter_contamination_max"
    direction = "max"

    def compute(self, ground_truth: Mapping[str, Any], outputs: Mapping[str, Any]) -> float | None:
        return _as_float(outputs.get("adapter_contamination"))


def _as_float(value: Any) -> float | None:
    """A finite float from a metric cell, or None.

    NaN and the infinities are refused: a metric that cannot be compared is
    "not computed", and a non-finite value would later reach a JSON encoder
    that (correctly) refuses it.
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    """Pearson correlation coefficient; ``None`` for zero variance."""
    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True))
    var_x = sum((x - mean_x) ** 2 for x in xs)
    var_y = sum((y - mean_y) ** 2 for y in ys)
    if var_x == 0.0 or var_y == 0.0:
        return None
    return cov / math.sqrt(var_x * var_y)


def _ranks(values: Sequence[float]) -> list[float]:
    """Average ranks (1-based) of a sequence; ties share their mean rank."""
    order = sorted(range(len(values)), key=lambda index: values[index])
    ranks = [0.0] * len(values)
    index = 0
    while index < len(order):
        end = index
        while end + 1 < len(order) and values[order[end + 1]] == values[order[index]]:
            end += 1
        average = (index + end) / 2.0 + 1.0
        for position in range(index, end + 1):
            ranks[order[position]] = average
        index = end + 1
    return ranks


def _spearman(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Spearman rank correlation; None when either side has no variance."""
    return _pearson(_ranks(list(xs)), _ranks(list(ys)))


class SpearmanLog2FcMetric:
    """Rank correlation of log2FC over common genes (§12 extension).

    Pearson on log2FC is dominated by a handful of extreme genes; the rank
    correlation asks whether the ORDER of effects agrees, which is what a
    reproduction of a differential-expression result actually claims.
    """

    name = "spearman_log2fc"
    threshold_key = "spearman_log2fc"

    def compute(self, ground_truth: Mapping[str, Any], outputs: Mapping[str, Any]) -> float | None:
        """Spearman rho over common genes; None with fewer than 2 points."""
        expected = ground_truth.get("log2fc")
        produced = outputs.get("log2fc")
        if not isinstance(expected, Mapping) or not isinstance(produced, Mapping):
            return None
        common = sorted(set(expected) & set(produced))
        if len(common) < 2:
            return None
        try:
            xs = [float(expected[gene]) for gene in common]
            ys = [float(produced[gene]) for gene in common]
        except (TypeError, ValueError):
            return None
        return _spearman(xs, ys)


class ConcordantDirectionMetric:
    """Fraction of common genes whose log2FC keeps its sign (§12 extension).

    A reproduction that finds the same genes but flips their direction is not
    a reproduction of the biology: this metric catches exactly that case,
    which neither the overlap nor the correlation can express on its own.
    """

    name = "concordant_direction_fraction"
    threshold_key = "concordant_direction_fraction"

    def compute(self, ground_truth: Mapping[str, Any], outputs: Mapping[str, Any]) -> float | None:
        """Agreeing signs over genes with a non-zero effect; None without data."""
        expected = ground_truth.get("log2fc")
        produced = outputs.get("log2fc")
        if not isinstance(expected, Mapping) or not isinstance(produced, Mapping):
            return None
        common = sorted(set(expected) & set(produced))
        pairs: list[tuple[float, float]] = []
        for gene in common:
            try:
                left = float(expected[gene])
                right = float(produced[gene])
            except (TypeError, ValueError):
                continue
            if left == 0.0 or right == 0.0:
                continue
            pairs.append((left, right))
        if not pairs:
            return None
        agree = sum(1 for left, right in pairs if (left > 0.0) == (right > 0.0))
        return agree / len(pairs)


class VariantF1Metric:
    """F1 of called variants against the expected set (§12 extension).

    Precision and recall matter differently to a caller; the F1 is the single
    number a threshold can carry, and the caller keeps both sides in the
    metric evidence (the report shows the value it was computed from).
    """

    name = "variant_f1"
    threshold_key = "variant_f1"

    def compute(self, ground_truth: Mapping[str, Any], outputs: Mapping[str, Any]) -> float | None:
        """F1 over variant identities (chrom:pos:ref:alt); None without data."""
        expected = _as_labels(ground_truth.get("variants"))
        produced = _as_labels(outputs.get("variants"))
        if not expected or produced is None:
            return None
        if not produced:
            return 0.0
        true_positive = len(expected & produced)
        if true_positive == 0:
            return 0.0
        precision = true_positive / len(produced)
        recall = true_positive / len(expected)
        return 2 * precision * recall / (precision + recall)


class AssemblyN50RatioMetric:
    """Agreement of the assembly N50 with the published value (§12 extension).

    A ratio (smaller / larger) is scale-free: assemblies of different
    completeness are compared on how close they are, and 1.0 is exact.
    """

    name = "assembly_n50_ratio"
    threshold_key = "assembly_n50_ratio"

    def compute(self, ground_truth: Mapping[str, Any], outputs: Mapping[str, Any]) -> float | None:
        """min(n50) / max(n50); None when either side is missing or non-positive."""
        expected = _as_float(ground_truth.get("n50"))
        produced = _as_float(outputs.get("n50"))
        if expected is None or produced is None or expected <= 0.0 or produced <= 0.0:
            return None
        return min(expected, produced) / max(expected, produced)


register_metric(OverlapDeGenesMetric(), (AnalysisType.RNASEQ_DE,))
register_metric(Log2FcCorrelationMetric(), (AnalysisType.RNASEQ_DE,))
register_metric(SpearmanLog2FcMetric(), (AnalysisType.RNASEQ_DE,))
register_metric(ConcordantDirectionMetric(), (AnalysisType.RNASEQ_DE,))
register_metric(TaxonGenusOverlapMetric(), (AnalysisType.METAGENOMICS_16S,))
register_metric(VariantF1Metric(), (AnalysisType.VARIANT_CALLING,))
register_metric(AssemblyN50RatioMetric(), (AnalysisType.GENOME_ASSEMBLY,))
register_metric(
    Q30FractionMetric(),
    (AnalysisType.QC_ASSESSMENT,),
)
register_metric(
    PerBaseQualityMetric(),
    (AnalysisType.QC_ASSESSMENT,),
)
register_metric(
    DuplicationRateMetric(),
    (AnalysisType.QC_ASSESSMENT,),
)
register_metric(
    AdapterContaminationMetric(),
    (AnalysisType.QC_ASSESSMENT,),
)


# --- verdict computation (§12) ---------------------------------------------------


def _intervention_types(interventions: Sequence[Mapping[str, Any]]) -> set[InterventionType]:
    """Classify an intervention log (``Intervention.as_dict()`` records, WP4).

    Unknown type strings are treated as ``structural`` (conservative: an
    unclassifiable intervention must not silently keep the verdict high).
    """
    types: set[InterventionType] = set()
    for record in interventions:
        raw = record.get("type")
        # ``dict.get`` yields ``Any | None``: normalize to ``str`` before the
        # enum lookup (StrEnum validates ``str``, not arbitrary objects).
        text = raw if isinstance(raw, str) else str(raw)
        try:
            types.add(InterventionType(text))
        except ValueError:
            logger.warning("unknown intervention type %r — treated as structural", raw)
            types.add(InterventionType.STRUCTURAL)
    return types


# --- QC verdicts (data quality, disabled by default in the pilot) -------------


_QC_MIN_READS = 1000


def _is_qc(analysis_type: str | AnalysisType | None) -> bool:
    if analysis_type is None:
        return False
    value = analysis_type.value if isinstance(analysis_type, AnalysisType) else str(analysis_type)
    return value == AnalysisType.QC_ASSESSMENT.value


def _severely_failed(metric: Metric, value: float, threshold: float) -> bool:
    direction = str(getattr(metric, "direction", "min"))
    if direction == "max":
        return value > threshold * 1.1
    return value < threshold * 0.9


def compute_qc_verdict(
    outputs: Mapping[str, Any],
    thresholds: Mapping[str, float],
) -> VerdictResult:
    """Quality verdict: pass / warn / fail / unverifiable (§12 extension).

    QC asks whether the data are usable, not whether a published result was
    reproduced. The two categories never share a verdict value.
    """
    results: list[MetricResult] = []
    for metric in metrics_for(AnalysisType.QC_ASSESSMENT):
        threshold = thresholds.get(metric.threshold_key)
        if threshold is None:
            continue
        value = metric.compute({}, outputs)
        direction = str(getattr(metric, "direction", "min"))
        passed = value is not None and (
            value >= threshold if direction == "min" else value <= threshold
        )
        results.append(
            MetricResult(
                name=metric.name,
                value=value,
                threshold=float(threshold),
                passed=passed,
                direction=direction,
            )
        )

    reads = _as_float(outputs.get("reads_total"))
    rows = tuple(results)
    if reads is not None and reads < _QC_MIN_READS:
        return VerdictResult(
            verdict=Verdict.QC_UNVERIFIABLE,
            metrics=rows,
            interventions_count=0,
            category=VerdictCategory.QUALITY,
        )
    computed = [row for row in rows if row.value is not None]
    if not computed:
        return VerdictResult(
            verdict=Verdict.QC_UNVERIFIABLE,
            metrics=rows,
            interventions_count=0,
            category=VerdictCategory.QUALITY,
        )
    metrics_by_name = {metric.name: metric for metric in metrics_for(AnalysisType.QC_ASSESSMENT)}
    severe = any(
        not row.passed
        and row.value is not None
        and row.name in metrics_by_name
        and _severely_failed(metrics_by_name[row.name], row.value, row.threshold)
        for row in rows
    )
    if all(row.passed for row in rows) and len(computed) == len(rows):
        verdict = Verdict.QC_PASS
    elif all(not row.passed for row in rows) or severe:
        verdict = Verdict.QC_FAIL
    else:
        verdict = Verdict.QC_WARN
    return VerdictResult(
        verdict=verdict,
        metrics=rows,
        interventions_count=0,
        category=VerdictCategory.QUALITY,
    )


def _declared_metrics(
    ground_truth: Mapping[str, Any],
    outputs: Mapping[str, Any],
    thresholds: Mapping[str, float],
) -> list[MetricResult]:
    """Metrics a pipeline declares by name instead of registering in code.

    A paper can report a bar for a number no built-in metric knows (an AUC, a
    contamination fraction). The name travels in `thresholds` (the caller
    merges `analysis.expected_results.metrics`) and the measured value in
    `outputs["metrics"]`. Only names no registered metric claims are read
    here; an unknown name without data is reported as `n/a` and not passed,
    never skipped into a passing verdict.
    """
    declared = ground_truth.get("metrics")
    produced = outputs.get("metrics")
    if not isinstance(declared, Mapping) or not isinstance(produced, Mapping):
        return []
    claimed = {metric.name for metric in _METRICS.values()}
    claimed.update(metric.threshold_key for metric in _METRICS.values())
    results: list[MetricResult] = []
    for name in sorted(thresholds):
        if name in claimed:
            continue
        threshold = float(thresholds[name])
        value = _as_float(produced.get(name))
        results.append(
            MetricResult(
                name=str(name),
                value=value,
                threshold=threshold,
                passed=value is not None and value >= threshold,
                direction="min",
            )
        )
    return results


def compute_verdict(
    ground_truth: Mapping[str, Any],
    outputs: Mapping[str, Any],
    thresholds: Mapping[str, float],
    interventions: Sequence[Mapping[str, Any]] | None = None,
    *,
    analysis_type: str | AnalysisType | None = None,
    explained: str | None = None,
    metric_overrides: Mapping[str, float] | None = None,
    divergence: str | None = None,
) -> VerdictResult:
    """Compute the reproducibility verdict (§12; plan §2 WP5).

    Logic (in order):

    1. any ``structural`` intervention → ``requires_human_confirmation``;
    2. all metrics met (and at least one computable) → ``reproduced``, or
       ``reproduced_with_interventions`` when a ``parametric`` intervention
       was applied (``infrastructural``/``cosmetic`` do not lower);
    3. otherwise → ``not_reproduced_explained`` when ``explained`` is given,
       else ``not_reproduced_unexplained``.

    Metrics whose ``threshold_key`` is absent from ``thresholds`` are skipped
    (a pipeline declares only the thresholds it uses). If NO metric is
    computable the thresholds count as not met (§12: honest default).

    Args:
        ground_truth: Expected results (``analysis.yaml.ground_truth``, §6.2).
        outputs: Produced results (metric-specific entries).
        thresholds: ``pipeline.yaml.thresholds`` (§6.1), optionally already
            merged with per-run overrides (the caller owns that merge).
        interventions: WP4 log — ``Intervention.as_dict()`` records.
        analysis_type: Selects the metric set (§6.4); ``None`` → all
            registered metrics.
        explained: Explanation of a failure (e.g. an LLM interpretation);
            non-``None`` → ``not_reproduced_explained`` on metric failure.
        metric_overrides: Per-run threshold overrides (e.g.
            ``analysis.expected_results.metrics``) merged over ``thresholds``;
            they take precedence on the same key.

    Returns:
        :class:`VerdictResult` with the verdict and per-metric evidence.

    Raises:
        ValueError: ``ground_truth`` is empty — a verdict without a ground
            truth would be meaningless (§12).

    """
    qc = _is_qc(analysis_type)
    if not ground_truth and not qc:
        raise ValueError("ground_truth is empty: a verdict requires expected results (§12)")
    if qc:
        effective_qc_thresholds = dict(thresholds)
        if metric_overrides:
            effective_qc_thresholds.update(metric_overrides)
        return compute_qc_verdict(outputs, effective_qc_thresholds)

    types = _intervention_types(interventions or [])
    if InterventionType.STRUCTURAL in types:
        return VerdictResult(
            verdict=Verdict.REQUIRES_HUMAN_CONFIRMATION,
            metrics=(),
            interventions_count=len(interventions or []),
        )

    effective_thresholds = dict(thresholds)
    if metric_overrides:
        effective_thresholds.update(metric_overrides)

    results: list[MetricResult] = []
    for metric in metrics_for(analysis_type):
        threshold = effective_thresholds.get(metric.threshold_key)
        if threshold is None:
            logger.debug("metric %s skipped: no threshold %r", metric.name, metric.threshold_key)
            continue
        value = metric.compute(ground_truth, outputs)
        results.append(
            MetricResult(
                name=metric.name,
                value=value,
                threshold=float(threshold),
                passed=value is not None and value >= threshold,
            )
        )

    # A pipeline may declare its own metric names (expected_results.metrics)
    # without a code change; they are compared with the same min direction.
    results.extend(_declared_metrics(ground_truth, outputs, effective_thresholds))

    all_met = bool(results) and all(result.passed for result in results)
    count = len(interventions or [])
    if all_met:
        verdict = (
            Verdict.REPRODUCED_WITH_INTERVENTIONS
            if InterventionType.PARAMETRIC in types
            else Verdict.REPRODUCED
        )
        return VerdictResult(verdict=verdict, metrics=tuple(results), interventions_count=count)
    if explained is not None:
        return VerdictResult(
            verdict=Verdict.NOT_REPRODUCED_EXPLAINED,
            metrics=tuple(results),
            interventions_count=count,
            explanation=explained,
            divergence=divergence,
        )
    return VerdictResult(
        verdict=Verdict.NOT_REPRODUCED_UNEXPLAINED,
        metrics=tuple(results),
        interventions_count=count,
        # Evidence travels with the verdict, but the verdict stays
        # unexplained: a divergence describes the symptom, not the cause.
        divergence=divergence,
    )


def _numeric_pairs(
    ground_truth: Mapping[str, Any], outputs: Mapping[str, Any]
) -> list[tuple[str, dict[str, float], dict[str, float]]]:
    """(name, truth table, output table) for every comparable numeric map."""
    pairs: list[tuple[str, dict[str, float], dict[str, float]]] = []
    for name, truth in ground_truth.items():
        produced = outputs.get(name)
        if not isinstance(truth, Mapping) or not isinstance(produced, Mapping):
            continue
        left = {str(k): float(v) for k, v in truth.items() if _as_float(v) is not None}
        right = {str(k): float(v) for k, v in produced.items() if _as_float(v) is not None}
        if left and right:
            pairs.append((str(name), left, right))
    return pairs


def explain_divergence(ground_truth: Mapping[str, Any], outputs: Mapping[str, Any]) -> str | None:
    """Why two result tables disagree, in one factual sentence, or None.

    Deterministic on purpose. It reads the same tables the metrics read and
    reports only what it can prove: which keys are missing, how many shared
    keys changed sign, and the largest magnitude drift. An explanation the
    data supports is checkable; a model-written one is not.

    Returns None when nothing comparable exists: an empty sentence would turn
    an unexplained failure into a fake explanation.
    """
    pairs = _numeric_pairs(ground_truth, outputs)
    if not pairs:
        return None
    parts: list[str] = []
    for name, truth, produced in pairs:
        shared = sorted(set(truth) & set(produced))
        missing = len(set(truth) - set(produced))
        extra = len(set(produced) - set(truth))
        if not shared:
            # Nothing was compared, so nothing may be claimed about signs or
            # drift: "same signs" over an empty intersection is a fabrication.
            parts.append(f"{name}: no comparable keys ({missing} missing, {extra} extra)")
            continue
        flips = sum(
            1
            for key in shared
            if truth[key] * produced[key] < 0 and truth[key] != 0 and produced[key] != 0
        )
        drift = max(abs(truth[key] - produced[key]) for key in shared)
        # A zero has no sign: the clause only holds when every compared value
        # is non-zero.
        if flips:
            signs = f", {flips} sign flip(s)"
        elif all(truth[key] != 0 and produced[key] != 0 for key in shared):
            signs = ", same signs"
        else:
            signs = ", sign not comparable"
        parts.append(
            f"{name}: {len(shared)}/{len(truth)} keys shared"
            + (f", {missing} missing" if missing else "")
            + (f", {extra} extra" if extra else "")
            + signs
            + f", max |Δ| {drift:.3g}"
        )
    return "; ".join(parts)
