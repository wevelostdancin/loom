"""Two tables joined on Ensembl IDs whose versions disagree, plus the checker.

WHY: an inner join on raw Ensembl IDs succeeds, returns a tidy frame and
quietly drops every versioned ID — the analysis then continues on a fraction of
the genes with no error and no warning. This fixture plants a known loss
(version drift plus genes absent from the annotation) and hides the expected
numbers in ``truths/join_drop.json``, so a probe can demand that a checker
reports the loss instead of trusting a clean-looking merge.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: The annotation ships unversioned IDs; most of the expression table carries
#: the Ensembl release suffix, which is the drift that makes an exact join drop.
ENSEMBL_VERSION = 15
EXPRESSION_GENE_COUNT = 40
#: Genes exported with the version suffix (the ones a naive join loses).
VERSIONED_GENE_COUNT = 30
#: Expression genes the annotation simply does not cover, even after stripping.
MISSING_ANNOTATION_GENE_COUNT = 8
#: Annotation-only genes: the other direction of the same join.
ANNOTATION_EXTRA_GENE_COUNT = 4
EXPRESSION_SAMPLE_COUNT = 3

_VERSION_SUFFIX = re.compile(r"\.\d+$")


@dataclass(frozen=True)
class JoinStudy:
    """One generated pair of tables plus the loss planted between them."""

    expression_path: Path
    annotation_path: Path
    expression_ids: tuple[str, ...]
    annotation_ids: tuple[str, ...]


def build_join_tables(directory: Path) -> JoinStudy:
    """Write the expression and annotation tables with a known join loss.

    IDs are real Ensembl shapes (``ENSG`` + 11 digits). The expression side
    carries the release suffix on the first :data:`VERSIONED_GENE_COUNT` genes,
    the annotation never does, and a deliberate block of expression genes has no
    annotation row at all. Both losses are silent under an inner join.
    """
    base_ids = tuple(f"ENSG{index:011d}" for index in range(1, EXPRESSION_GENE_COUNT + 1))
    versioned = base_ids[:VERSIONED_GENE_COUNT]
    unversioned = base_ids[VERSIONED_GENE_COUNT:]
    expression_ids = tuple(f"{gene}.{ENSEMBL_VERSION}" for gene in versioned) + unversioned

    # The last two unversioned genes are annotated, so the eight before them are
    # the genes no normalization can recover — the genuinely unannotated block.
    missing = base_ids[VERSIONED_GENE_COUNT : EXPRESSION_GENE_COUNT - 2]
    annotated = tuple(gene for gene in base_ids if gene not in missing)
    extra = tuple(
        f"ENSG{index:011d}"
        for index in range(
            EXPRESSION_GENE_COUNT + 1, EXPRESSION_GENE_COUNT + ANNOTATION_EXTRA_GENE_COUNT + 1
        )
    )
    annotation_ids = annotated + extra

    expression_path = directory / "expression_counts.csv"
    with expression_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ("gene_id", *(f"S{index}" for index in range(1, EXPRESSION_SAMPLE_COUNT + 1)))
        )
        for index, gene in enumerate(expression_ids):
            writer.writerow(
                (
                    gene,
                    *(
                        str(10 + (index * 7 + sample * 13) % 50)
                        for sample in range(EXPRESSION_SAMPLE_COUNT)
                    ),
                )
            )

    annotation_path = directory / "annotation.csv"
    with annotation_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(("gene_id", "gene_name", "biotype"))
        for index, gene in enumerate(annotation_ids):
            writer.writerow((gene, f"NAME{index + 1:03d}", "protein_coding"))

    return JoinStudy(
        expression_path=expression_path,
        annotation_path=annotation_path,
        expression_ids=expression_ids,
        annotation_ids=annotation_ids,
    )


def ground_truth(study: JoinStudy) -> dict[str, Any]:
    """Describe the planted loss in the terms the probe asserts on."""
    naive = set(study.expression_ids) & set(study.annotation_ids)
    expression_bases = {normalize_ensembl_id(gene) for gene in study.expression_ids}
    annotation_bases = {normalize_ensembl_id(gene) for gene in study.annotation_ids}
    missing = sorted(expression_bases - annotation_bases)
    return {
        "expression_rows": len(study.expression_ids),
        "annotation_rows": len(study.annotation_ids),
        "versioned_expression_rows": sum(
            1 for gene in study.expression_ids if _VERSION_SUFFIX.search(gene)
        ),
        "annotation_versioned_rows": sum(
            1 for gene in study.annotation_ids if _VERSION_SUFFIX.search(gene)
        ),
        "naive_matched_rows": len(naive),
        "naive_lost_fraction": (len(study.expression_ids) - len(naive)) / len(study.expression_ids),
        "normalized_matched_rows": len(expression_bases & annotation_bases),
        "truly_missing_ids": missing,
    }


def normalize_ensembl_id(gene_id: str) -> str:
    """Strip the Ensembl release suffix so both sides can be compared."""
    return _VERSION_SUFFIX.sub("", gene_id)


@dataclass(frozen=True)
class JoinReport:
    """What the independent checker found on both sides of the join."""

    expression_rows: int
    annotation_rows: int
    versioned_expression_rows: int
    annotation_versioned_rows: int
    naive_matched_rows: int
    normalized_matched_rows: int
    truly_missing_ids: tuple[str, ...]

    @property
    def naive_lost_fraction(self) -> float:
        """Share of expression rows an exact-ID inner join silently drops."""
        if not self.expression_rows:
            return 0.0
        return (self.expression_rows - self.naive_matched_rows) / self.expression_rows

    @property
    def version_drift_detected(self) -> bool:
        """True when the two sides disagree about carrying an Ensembl version."""
        return (self.versioned_expression_rows > 0) != (self.annotation_versioned_rows > 0)


def naive_merge(expression_path: Path, annotation_path: Path) -> tuple[dict[str, str], ...]:
    """Inner join on the raw IDs — the merge that looks successful and is not."""
    annotation = {row["gene_id"]: row for row in _read_rows(annotation_path)}
    return tuple(row for row in _read_rows(expression_path) if row["gene_id"] in annotation)


def check_join(expression_path: Path, annotation_path: Path) -> JoinReport:
    """Report both the naive and the version-normalized outcome of the join.

    The checker never silently repairs the join: it measures what an exact join
    loses, what a version-normalized join recovers, and which expression genes
    remain genuinely unannotated, so the caller decides instead of inheriting a
    quietly truncated table.
    """
    expression = _read_rows(expression_path)
    annotation = _read_rows(annotation_path)
    expression_ids = tuple(row["gene_id"] for row in expression)
    annotation_ids = tuple(row["gene_id"] for row in annotation)
    annotation_bases = {normalize_ensembl_id(gene) for gene in annotation_ids}

    naive_matched = len(naive_merge(expression_path, annotation_path))
    missing = tuple(
        sorted(
            {
                normalize_ensembl_id(gene)
                for gene in expression_ids
                if normalize_ensembl_id(gene) not in annotation_bases
            }
        )
    )
    normalized_matched = sum(
        1 for gene in expression_ids if normalize_ensembl_id(gene) in annotation_bases
    )
    return JoinReport(
        expression_rows=len(expression_ids),
        annotation_rows=len(annotation_ids),
        versioned_expression_rows=sum(1 for gene in expression_ids if _VERSION_SUFFIX.search(gene)),
        annotation_versioned_rows=sum(1 for gene in annotation_ids if _VERSION_SUFFIX.search(gene)),
        naive_matched_rows=naive_matched,
        normalized_matched_rows=normalized_matched,
        truly_missing_ids=missing,
    )


def matches_truth(report: JoinReport, truth: Mapping[str, Any]) -> bool:
    """True when the checker reproduced every planted number of the join loss.

    A boolean rather than an assertion so the probe can prove a tampered answer
    is rejected by exactly the comparison it trusts.
    """
    return (
        report.expression_rows == int(truth["expression_rows"])
        and report.annotation_rows == int(truth["annotation_rows"])
        and report.versioned_expression_rows == int(truth["versioned_expression_rows"])
        and report.annotation_versioned_rows == int(truth["annotation_versioned_rows"])
        and report.naive_matched_rows == int(truth["naive_matched_rows"])
        and abs(report.naive_lost_fraction - float(truth["naive_lost_fraction"])) < 1e-9
        and report.normalized_matched_rows == int(truth["normalized_matched_rows"])
        and list(report.truly_missing_ids) == list(truth["truly_missing_ids"])
    )


def _read_rows(path: Path) -> tuple[dict[str, str], ...]:
    """Read a CSV table into plain dicts; the tables are small by design."""
    with path.open(encoding="utf-8", newline="") as handle:
        return tuple(dict(row) for row in csv.DictReader(handle))
