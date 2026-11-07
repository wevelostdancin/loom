"""Centralized enums for the pipeline registry (tech-spec §6.4).

Pipelines reference only enum values — no free-text analysis types,
so the selector can match deterministically (`rnaseq-de` vs `rnaseq_de`
is impossible by construction).
"""

from enum import StrEnum


class AnalysisType(StrEnum):
    """Type of biological analysis a pipeline performs (§6.4)."""

    RNASEQ_DE = "rnaseq_de"
    METAGENOMICS_16S = "metagenomics_16s"
    METAGENOMICS_ASSEMBLY = "metagenomics_assembly"
    VARIANT_CALLING = "variant_calling"
    GWAS = "gwas"
    QC_ASSESSMENT = "qc_assessment"
    DATA_RETRIEVAL = "data_retrieval"
    SCRNA_SEQ = "scrnaseq"
    EPIGENOMICS = "epigenomics"
    #: Bacterial isolate assembly (bacass) and its functional screening
    #: (funcscan) are not metagenomics: the data is one genome, not a community.
    GENOME_ASSEMBLY = "genome_assembly"
    FUNCTIONAL_SCREENING = "functional_screening"
    #: Sequence typing (MLST) — a small custom step, not a variant-calling run.
    TYPING = "typing"
    #: Raw-read preprocessing (trimming/filtering): a chain step, not an
    #: assessment — it declares no thresholds and produces no verdict.
    PREPROCESSING = "preprocessing"
    #: Аннотация/пан-геном — инструментальные обёртки (prokka, bakta,
    #: funannotate, roary): метрик и порогов не заводим.
    GENOME_ANNOTATION = "genome_annotation"
    PAN_GENOME = "pan_genome"
    # расширяется по карте разнообразия; пайплайн ссылается только на enum
