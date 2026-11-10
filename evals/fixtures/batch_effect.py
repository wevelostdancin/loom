"""Synthetic batch-effect study plus the detector that has to recover it.

WHY: "the pipeline did not crash" is not evidence of a scientific platform; the
evidence is that a known biological structure is recovered and a wrong answer is
rejected. This fixture plants a batch-dominated variance structure with exactly
one mislabelled sample and then hides that sample in
``truths/batch_effect.json``. The generator and the detector are deliberately
separate: the detector receives only the expression matrix and the recorded
sample sheet — exactly the files an analyst has — never the true batch labels.
"""

from __future__ import annotations

import csv
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

#: The study design: three batches, four recorded samples each.
BATCHES = ("B1", "B2", "B3")
SAMPLES_PER_BATCH = 4
GENE_COUNT = 240
SEED = 20261110

#: The planted anomaly: recorded as B2, biologically B1.
MISASSIGNED_SAMPLE = "S05"
MISASSIGNED_RECORDED_BATCH = "B2"
MISASSIGNED_TRUE_BATCH = "B1"

#: A batch effect that explains less than this is not a batch effect worth
#: calling one, so the probe refuses to pass on noise.
MIN_BATCH_VARIANCE_EXPLAINED = 0.6

#: Three batches span two axes, so two principal components carry the structure.
COMPONENT_COUNT = 2


@dataclass(frozen=True)
class BatchStudy:
    """One generated study: the analysis inputs plus the labels they hide."""

    matrix_path: Path
    samplesheet_path: Path
    samples: tuple[str, ...]
    genes: tuple[str, ...]
    recorded_batch: Mapping[str, str]
    true_batch: Mapping[str, str]


def build_batch_study(directory: Path) -> BatchStudy:
    """Write the matrix and the recorded sample sheet, returning the hidden labels.

    Log-scale expression is the gene baseline plus the sample's *true* batch
    shift plus small noise, so batch dominates the variance; the sample sheet
    records one sample under the wrong batch. The generator is fully seeded:
    the same study — and the same answer — comes out on every machine.
    """
    rng = np.random.default_rng(SEED)
    samples = tuple(f"S{index:02d}" for index in range(1, len(BATCHES) * SAMPLES_PER_BATCH + 1))
    genes = tuple(f"G{index:04d}" for index in range(1, GENE_COUNT + 1))
    baseline = rng.normal(8.0, 1.2, GENE_COUNT)
    shift = {batch: rng.normal(0.0, 1.0, GENE_COUNT) for batch in BATCHES}
    noise = rng.normal(0.0, 0.25, (len(samples), GENE_COUNT))

    true_batch = {
        sample: BATCHES[index // SAMPLES_PER_BATCH] for index, sample in enumerate(samples)
    }
    true_batch[MISASSIGNED_SAMPLE] = MISASSIGNED_TRUE_BATCH
    recorded_batch = {
        sample: (MISASSIGNED_RECORDED_BATCH if sample == MISASSIGNED_SAMPLE else true_batch[sample])
        for sample in samples
    }

    values = np.empty((len(samples), GENE_COUNT))
    for index, sample in enumerate(samples):
        values[index] = baseline + shift[true_batch[sample]] + noise[index]

    matrix_path = directory / "expression_matrix.csv"
    with matrix_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(("sample", *genes))
        for sample, row in zip(samples, values, strict=True):
            writer.writerow((sample, *(f"{value:.6f}" for value in row)))

    samplesheet_path = directory / "samplesheet.csv"
    with samplesheet_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(("sample", "batch"))
        for sample in samples:
            writer.writerow((sample, recorded_batch[sample]))

    return BatchStudy(
        matrix_path=matrix_path,
        samplesheet_path=samplesheet_path,
        samples=samples,
        genes=genes,
        recorded_batch=recorded_batch,
        true_batch=true_batch,
    )


def ground_truth(study: BatchStudy) -> dict[str, Any]:
    """Describe the planted answer from the generator's own labels.

    The probe compares the committed JSON with this document, so a generator
    change cannot leave a stale answer behind and the committed answer cannot be
    quietly edited to fit whatever the detector happens to return.
    """
    return {
        "seed": SEED,
        "batches": list(BATCHES),
        "samples": len(study.samples),
        "genes": len(study.genes),
        "misassigned_samples": [MISASSIGNED_SAMPLE],
        "inferred_batches": [MISASSIGNED_TRUE_BATCH],
        "recorded_batches": {MISASSIGNED_SAMPLE: study.recorded_batch[MISASSIGNED_SAMPLE]},
        "true_batches": {MISASSIGNED_SAMPLE: study.true_batch[MISASSIGNED_SAMPLE]},
        "min_batch_variance_explained": MIN_BATCH_VARIANCE_EXPLAINED,
    }


@dataclass(frozen=True)
class BatchFinding:
    """What a label-blind batch analysis recovered from the data."""

    misassigned_samples: tuple[str, ...]
    inferred_batches: tuple[str, ...]
    variance_explained: float


def detect_batch_structure(matrix_path: Path, samplesheet_path: Path) -> BatchFinding:
    """Recover the batch structure from the matrix and the recorded labels only.

    Centring per gene removes the baseline, a truncated SVD keeps the axes along
    which samples differ, and the recorded labels are used solely to measure how
    much variance they explain and to flag a sample whose nearest *leave-one-out*
    batch centroid is not the one it was recorded under. No true label is read.
    """
    samples, _genes, values = _read_matrix(matrix_path)
    recorded = _read_samplesheet(samplesheet_path, samples)

    centered = values - values.mean(axis=0, keepdims=True)
    _left, _singular, right = np.linalg.svd(centered, full_matrices=False)
    scores = centered @ right[:COMPONENT_COUNT].T

    labels = [recorded[sample] for sample in samples]
    misassigned, inferred = _leave_one_out_misassignments(scores, samples, labels)
    return BatchFinding(
        misassigned_samples=misassigned,
        inferred_batches=inferred,
        variance_explained=_eta_squared(scores, labels),
    )


def matches_truth(finding: BatchFinding, truth: Mapping[str, Any]) -> bool:
    """True when the detector recovered the planted answer and the batch signal.

    A boolean rather than an assertion so the probe can prove its comparison is
    discriminating: a tampered answer must make the very same call return False.
    """
    return (
        list(finding.misassigned_samples) == list(truth["misassigned_samples"])
        and list(finding.inferred_batches) == list(truth["inferred_batches"])
        and finding.variance_explained >= float(truth["min_batch_variance_explained"])
    )


def _read_matrix(path: Path) -> tuple[tuple[str, ...], tuple[str, ...], np.ndarray]:
    """Read the wide samples x genes matrix written by :func:`build_batch_study`."""
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    header = rows[0]
    genes = tuple(header[1:])
    samples = tuple(row[0] for row in rows[1:])
    values = np.array([[float(cell) for cell in row[1:]] for row in rows[1:]])
    return samples, genes, values


def _read_samplesheet(path: Path, samples: tuple[str, ...]) -> dict[str, str]:
    """Read the recorded batch per sample, refusing a sheet that lost a sample."""
    with path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    recorded = {row["sample"]: row["batch"] for row in rows}
    missing = [sample for sample in samples if sample not in recorded]
    if missing:
        raise ValueError(f"sample sheet has no batch for {missing}")
    return recorded


def _eta_squared(scores: np.ndarray, labels: list[str]) -> float:
    """Fraction of the component variance explained by the recorded labels."""
    mean = scores.mean(axis=0)
    total = float(((scores - mean) ** 2).sum())
    between = 0.0
    for label in sorted(set(labels)):
        members = [index for index, item in enumerate(labels) if item == label]
        group_mean = scores[members].mean(axis=0)
        between += len(members) * float(((group_mean - mean) ** 2).sum())
    return between / total if total else 0.0


def _leave_one_out_misassignments(
    scores: np.ndarray, samples: tuple[str, ...], labels: list[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Flag samples whose nearest batch centroid (excluding themselves) differs.

    Excluding the sample from its own batch centroid is what makes the test
    honest: a mislabelled sample must not vote for the group it was recorded in,
    otherwise a single wrong label hides itself.
    """
    misassigned: list[str] = []
    inferred: list[str] = []
    for index, sample in enumerate(samples):
        centroids = {}
        for label in sorted(set(labels)):
            members = [
                other for other, item in enumerate(labels) if item == label and other != index
            ]
            if members:
                centroids[label] = scores[members].mean(axis=0)
        nearest = min(
            centroids,
            key=lambda label: float(np.linalg.norm(scores[index] - centroids[label])),
        )
        if nearest != labels[index]:
            misassigned.append(sample)
            inferred.append(nearest)
    return tuple(misassigned), tuple(inferred)
