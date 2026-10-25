"""Curated nf-core discovery index.

This is deliberately a **short** index: it exists so a user can discover the
small set of nf-core pipelines that are relevant to the laboratory and request
one as a draft. It is not an import of all ~157 nf-core pipelines - putting a
large, overlapping catalog in front of the selector is the failure mode the
curated registry is designed to avoid.

The version is the latest release known when this file was written. A draft
always carries it as a pin, but a domain expert confirms the exact release
during approval; an explicit revision in the request overrides it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from loom.registry.enums import AnalysisType

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


@dataclass(frozen=True)
class CatalogEntry:
    """Discovery metadata for one nf-core pipeline."""

    slug: str
    description: str
    latest_version: str
    analysis_type: AnalysisType
    input_types: tuple[str, ...]
    reference_required: bool

    @property
    def name(self) -> str:
        """Upstream project name, e.g. nf-core/chipseq."""
        return f"nf-core/{self.slug}"


CATALOG: tuple[CatalogEntry, ...] = (
    CatalogEntry(
        "fetchngs",
        "Загрузка FASTQ и метаданных из SRA/ENA/DDBJ по списку accession-номеров.",
        "1.12.0",
        AnalysisType.DATA_RETRIEVAL,
        ("accession_list",),
        False,
    ),
    CatalogEntry(
        "seqinspector",
        "Контроль качества сырых FASTQ: FastQC, FastQ Screen, MultiQC.",
        "1.0.0",
        AnalysisType.QC_ASSESSMENT,
        ("fastq",),
        False,
    ),
    CatalogEntry(
        "fastqc",
        "Базовый QC FASTQ-файлов (FastQC + MultiQC).",
        "0.1.0",
        AnalysisType.QC_ASSESSMENT,
        ("fastq",),
        False,
    ),
    CatalogEntry(
        "rnaseq",
        "Bulk RNA-seq: QC, выравнивание, количественная оценка экспрессии.",
        "3.27.0",
        AnalysisType.RNASEQ_DE,
        ("fastq", "counts_matrix"),
        True,
    ),
    CatalogEntry(
        "sarek",
        "Germline и somatic variant calling для WGS/WES (BAM/CRAM/FASTQ).",
        "3.5.0",
        AnalysisType.VARIANT_CALLING,
        ("fastq", "bam", "cram"),
        True,
    ),
    CatalogEntry(
        "ampliseq",
        "16S/ITS ампликонный анализ микробиома (DADA2, таксономия).",
        "2.12.0",
        AnalysisType.METAGENOMICS_16S,
        ("fastq",),
        True,
    ),
    CatalogEntry(
        "mag",
        "Сборка и биннинг полных метагеномов.",
        "3.0.0",
        AnalysisType.METAGENOMICS_ASSEMBLY,
        ("fastq",),
        False,
    ),
    CatalogEntry(
        "scrnaseq",
        "Single-cell RNA-seq: выравнивание, подсчёт, базовая аннотация.",
        "4.0.0",
        AnalysisType.SCRNA_SEQ,
        ("fastq", "counts_matrix"),
        True,
    ),
    CatalogEntry(
        "chipseq",
        "ChIP-seq: выравнивание, peak calling, аннотация и QC.",
        "2.0.0",
        AnalysisType.EPIGENOMICS,
        ("fastq",),
        True,
    ),
    CatalogEntry(
        "atacseq",
        "ATAC-seq: выравнивание, peak calling, differential accessibility.",
        "2.1.0",
        AnalysisType.EPIGENOMICS,
        ("fastq",),
        True,
    ),
    CatalogEntry(
        "methylseq",
        "Бисульфитное секвенирование: выравнивание и метилирование CpG.",
        "2.6.0",
        AnalysisType.EPIGENOMICS,
        ("fastq",),
        True,
    ),
    CatalogEntry(
        "rnafusion",
        "Fusion-анализ RNA-seq (STAR-Fusion, arriba, FusionCatcher).",
        "3.0.0",
        AnalysisType.RNASEQ_DE,
        ("fastq",),
        True,
    ),
)

_BY_SLUG = {entry.slug: entry for entry in CATALOG}


def normalize_pipeline_name(name: str) -> str:
    """Return the nf-core slug from 'nf-core/<slug>' or a bare '<slug>'.

    Only safe slugs are accepted; a slash or path segment from the request can
    never become a registry directory.
    """
    value = name.strip()
    if value.startswith("nf-core/"):
        slug = value[len("nf-core/") :]
    elif value.startswith("nfcore/"):
        slug = value[len("nfcore/") :]
    elif "/" in value:
        raise ValueError(f"expected 'nf-core/<name>' or '<name>', got {name!r}")
    else:
        slug = value
    if not _SLUG_RE.fullmatch(slug):
        raise ValueError(f"invalid nf-core pipeline name: {name!r}")
    return slug


def get_catalog_entry(name: str) -> CatalogEntry | None:
    """Look up a pipeline in the curated index (accepts 'nf-core/<name>')."""
    return _BY_SLUG.get(normalize_pipeline_name(name))


def list_catalog() -> list[CatalogEntry]:
    """All discovery entries in curated order."""
    return list(CATALOG)


def search_catalog(query: str = "") -> list[CatalogEntry]:
    """Case-insensitive substring search over name, description and type."""
    needle = query.strip().lower()
    if not needle:
        return list(CATALOG)
    return [
        entry
        for entry in CATALOG
        if needle in entry.slug
        or needle in entry.name.lower()
        or needle in entry.description.lower()
        or needle in entry.analysis_type.value
    ]


__all__ = [
    "CATALOG",
    "CatalogEntry",
    "get_catalog_entry",
    "list_catalog",
    "normalize_pipeline_name",
    "search_catalog",
]
