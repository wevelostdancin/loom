"""Pipeline registry: enums, schemas, YAML loaders, references and index (§6–7)."""

from loom.registry.enums import AnalysisType
from loom.registry.index import PipelineSummary, RegistryIndex
from loom.registry.loader import (
    AnalysisSpec,
    PipelineSpec,
    ReferenceKey,
    load_analysis,
    load_pipeline,
    validate_analysis_against_pipeline,
)
from loom.registry.references import (
    ReferenceEntry,
    find_reference,
    load_references,
)

__all__ = [
    "AnalysisSpec",
    "AnalysisType",
    "PipelineSpec",
    "PipelineSummary",
    "ReferenceEntry",
    "ReferenceKey",
    "RegistryIndex",
    "find_reference",
    "load_analysis",
    "load_pipeline",
    "load_references",
    "validate_analysis_against_pipeline",
]
