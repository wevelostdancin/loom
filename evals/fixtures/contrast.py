"""Synthetic two-group count table plus the contrast detector that must sign it.

WHY: a differential-expression answer is worthless if the contrast is inverted —
a gene induced by the treatment is reported as repressed, and the biological
conclusion flips while every number still looks plausible. This fixture plants a
known up/down set, hides it in ``truths/contrast_inversion.json`` and gives the
detector only the count table and the sample sheet, so a probe can demand that
each recovered gene carries the right sign and that the inverted contrast is
rejected rather than accepted.
"""

from __future__ import annotations

import csv
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from scipy import stats
from statsmodels.stats.multitest import multipletests

SEED = 20261111
GENE_COUNT = 240
CONTROL_SAMPLES = ("C1", "C2", "C3", "C4")
TREATMENT_SAMPLES = ("T1", "T2", "T3", "T4")

#: Genes the treatment really changes, in each direction.
UP_GENE_COUNT = 18
DOWN_GENE_COUNT = 18
#: A two-fold change (|log2FC| = 1) is the bar a reported hit has to clear.
EFFECT_LOG2 = 2.0
MIN_ABS_LOG2FC = 1.0
ALPHA = 0.05


@dataclass(frozen=True)
class ContrastStudy:
    """One generated study: the analysis inputs plus the planted effects."""

    counts_path: Path
    samplesheet_path: Path
    genes: tuple[str, ...]
    control_samples: tuple[str, ...]
    treatment_samples: tuple[str, ...]
    effects: Mapping[str, float]


def build_contrast_study(directory: Path) -> ContrastStudy:
    """Write the counts and the sample sheet, returning the planted effects.

    Counts are Poisson draws around a per-gene baseline scaled by the planted
    fold change and a per-sample library size, so the fold change is real signal
    and not a constant baked into the table. The seed fixes every draw: the same
    up/down set comes out on every machine.
    """
    rng = np.random.default_rng(SEED)
    genes = tuple(f"G{index:04d}" for index in range(1, GENE_COUNT + 1))
    samples = (*CONTROL_SAMPLES, *TREATMENT_SAMPLES)

    baseline = rng.uniform(60.0, 400.0, GENE_COUNT)
    order = rng.permutation(GENE_COUNT)
    effect = np.zeros(GENE_COUNT)
    effect[order[:UP_GENE_COUNT]] = EFFECT_LOG2
    effect[order[UP_GENE_COUNT : UP_GENE_COUNT + DOWN_GENE_COUNT]] = -EFFECT_LOG2
    size_factors = rng.uniform(0.8, 1.2, len(samples))

    # The effect is real only in the treatment arm; applying it to both arms
    # would generate a table with no contrast at all.
    group_effect = np.zeros((len(samples), GENE_COUNT))
    group_effect[len(CONTROL_SAMPLES) :] = effect[None, :]
    means = baseline[None, :] * np.power(2.0, group_effect)
    counts = rng.poisson(means * size_factors[:, None])

    counts_path = directory / "counts.csv"
    with counts_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(("gene", *samples))
        for index, gene in enumerate(genes):
            writer.writerow((gene, *(int(counts[row, index]) for row in range(len(samples)))))

    samplesheet_path = directory / "samplesheet.csv"
    with samplesheet_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(("sample", "group"))
        for sample in samples:
            writer.writerow((sample, "control" if sample in CONTROL_SAMPLES else "treatment"))

    return ContrastStudy(
        counts_path=counts_path,
        samplesheet_path=samplesheet_path,
        genes=genes,
        control_samples=CONTROL_SAMPLES,
        treatment_samples=TREATMENT_SAMPLES,
        effects={gene: float(effect[index]) for index, gene in enumerate(genes)},
    )


def ground_truth(study: ContrastStudy) -> dict[str, Any]:
    """Describe the planted answer as the signed gene lists a report would carry."""
    return {
        "seed": SEED,
        "contrast": "treatment_vs_control",
        "up": [gene for gene, effect in study.effects.items() if effect > 0],
        "down": [gene for gene, effect in study.effects.items() if effect < 0],
        "min_abs_log2fc": MIN_ABS_LOG2FC,
        "alpha": ALPHA,
    }


def compute_contrast(
    counts_path: Path, samplesheet_path: Path, *, invert: bool = False
) -> dict[str, float]:
    """Return log2 fold change for every significant gene, treatment over control.

    ``invert`` swaps the groups, which is exactly what a mislabelled
    ``--control``/``--treatment`` flag does to a report; the probe uses it to prove
    the sign check catches the flip instead of blessing it.
    """
    genes, samples, counts = _read_counts(counts_path)
    groups = _read_groups(samplesheet_path, samples)
    control = tuple(sample for sample in samples if groups[sample] == "control")
    treatment = tuple(sample for sample in samples if groups[sample] == "treatment")
    if invert:
        control, treatment = treatment, control

    control_index = [samples.index(sample) for sample in control]
    treatment_index = [samples.index(sample) for sample in treatment]

    library_sizes = counts.sum(axis=0)
    cpm = counts / library_sizes * 1_000_000.0
    log_cpm = np.log2(cpm + 1.0)

    control_values = log_cpm[:, control_index]
    treatment_values = log_cpm[:, treatment_index]
    log2fc = treatment_values.mean(axis=1) - control_values.mean(axis=1)
    p_values = stats.ttest_ind(treatment_values, control_values, axis=1, equal_var=False).pvalue
    # A gene with zero variance in both groups produces NaN; it is not a hit.
    p_values = np.nan_to_num(p_values, nan=1.0)
    adjusted = multipletests(p_values, alpha=ALPHA, method="fdr_bh")[1]

    significant = (adjusted < ALPHA) & (np.abs(log2fc) >= MIN_ABS_LOG2FC)
    return {
        gene: float(log2fc[index]) for index, gene in enumerate(genes) if bool(significant[index])
    }


def sign_agreement(log2fc: Mapping[str, float], truth: Mapping[str, Any]) -> float:
    """Fraction of ground-truth genes whose detected sign matches the truth.

    1.0 means every planted effect was recovered in the right direction; 0.0 is
    what an inverted contrast scores, which is the failure this probe exists to
    make loud.
    """
    expected = {gene: 1 for gene in truth["up"]}
    expected.update({gene: -1 for gene in truth["down"]})
    if not expected:
        return 0.0
    agreed = sum(1 for gene, sign in expected.items() if gene in log2fc and log2fc[gene] * sign > 0)
    return agreed / len(expected)


def _read_counts(path: Path) -> tuple[tuple[str, ...], tuple[str, ...], np.ndarray]:
    """Read the genes x samples count table written by :func:`build_contrast_study`."""
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    header = rows[0]
    samples = tuple(header[1:])
    genes = tuple(row[0] for row in rows[1:])
    counts = np.array([[float(cell) for cell in row[1:]] for row in rows[1:]])
    return genes, samples, counts


def _read_groups(path: Path, samples: tuple[str, ...]) -> dict[str, str]:
    """Read the group per sample, refusing a sheet that lost a sample."""
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    groups = {row["sample"]: row["group"] for row in rows}
    missing = [sample for sample in samples if sample not in groups]
    if missing:
        raise ValueError(f"sample sheet has no group for {missing}")
    return groups
