"""Pydantic models and YAML loaders for pipeline.yaml / analysis.yaml.

Contract with the domain expert (tech-spec §6.1, §6.2):
- pipeline.yaml describes a reusable pipeline (filled by the domain expert);
- analysis.yaml describes a concrete run of that pipeline.

Schema evolution policy (§6.1): the loader accepts only
``schema_version == SCHEMA_VERSION``. Newer versions require a migration
(``registry/migrations/`` — empty until v2 exists); older versions without
a registered migration are rejected with an explicit error.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from loom.registry.enums import AnalysisType

SCHEMA_VERSION = 1

# Registry of migrations: {from_version: callable(dict) -> dict}.
# Populated when schema v2 appears (registry/migrations/); empty for now.
MIGRATIONS: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {}

_NAME_PATTERN = r"^[a-z0-9-]+$"
_SEMVER_PATTERN = r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"


class SchemaVersionError(ValueError):
    """schema_version differs from the current one and cannot be migrated."""


def _check_schema_version(value: int) -> int:
    if value == SCHEMA_VERSION:
        return value
    if value > SCHEMA_VERSION:
        raise SchemaVersionError(
            f"schema_version {value} requires migration; current: {SCHEMA_VERSION}"
        )
    if value in MIGRATIONS:
        return value  # caller applies migration before model validation
    raise SchemaVersionError(
        f"schema_version {value} is older than current {SCHEMA_VERSION} "
        f"and no migration is registered"
    )


class NextflowSpec(BaseModel):
    """nf-core pipeline pin (§6.1). Revision must be pinned."""

    model_config = ConfigDict(extra="forbid")

    pipeline: str
    revision: str = Field(min_length=1)


class ParamSpec(BaseModel):
    """Single pipeline parameter declaration (§6.1)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    type: Literal["int", "float", "str", "bool"]
    default: Any = None
    required: bool = False
    range: tuple[float, float] | None = None
    description: str | None = None
    #: Name the parameter takes in the Nextflow params file when it differs
    #: from ``name`` (e.g. loom-side ``min_quality`` -> nf-core's
    #: ``min_trimmed_reads``). ``None`` means "same name".
    maps_to: str | None = None

    @model_validator(mode="after")
    def _default_within_range(self) -> ParamSpec:
        if self.default is not None and self.range is not None:
            if self.type not in ("int", "float"):
                raise ValueError(
                    f"parameter '{self.name}': range is only valid for int/float, "
                    f"got type '{self.type}'"
                )
            low, high = self.range
            if not (low <= self.default <= high):
                raise ValueError(
                    f"parameter '{self.name}': default {self.default} "
                    f"is outside range [{low}, {high}]"
                )
        return self


class ExpectedOutput(BaseModel):
    """Artefact the pipeline is expected to produce (§6.1)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    path: str
    format: str


class ResourcesSpec(BaseModel):
    """Compute resources for a run (§6.1)."""

    model_config = ConfigDict(extra="forbid")

    cpus: int = Field(ge=1)
    memory_gb: int = Field(ge=1)


class PipelineSpec(BaseModel):
    """Validated pipeline.yaml (§6.1)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int
    name: str = Field(pattern=_NAME_PATTERN)
    version: str = Field(pattern=_SEMVER_PATTERN)
    description: str
    analysis_type: AnalysisType
    organism_scope: list[str]
    input_types: list[str]
    reference_required: bool
    nextflow: NextflowSpec
    parameters: list[ParamSpec] = Field(default_factory=list)
    thresholds: dict[str, float]
    expected_outputs: list[ExpectedOutput]
    resources: ResourcesSpec | None = None
    #: When true, ``analysis.parameters`` may carry keys not declared in
    #: ``parameters`` and they are forwarded to Nextflow as-is. Needed to
    #: reproduce a published pipeline whose full parameter surface is not
    #: modelled here; declared parameters still get type/range validation.
    passthrough_params: bool = False

    @field_validator("schema_version")
    @classmethod
    def _validate_schema_version(cls, value: int) -> int:
        return _check_schema_version(value)

    @model_validator(mode="after")
    def _unique_param_names(self) -> PipelineSpec:
        names = [p.name for p in self.parameters]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(f"duplicate parameter names: {', '.join(duplicates)}")
        return self


class ReferenceKey(BaseModel):
    """4-key reference identity (§6.5)."""

    model_config = ConfigDict(extra="forbid")

    organism: str
    assembly: str
    source: str
    source_release: str


class HitlSpec(BaseModel):
    """Human-in-the-loop gates for a run (§6.2)."""

    model_config = ConfigDict(extra="forbid")

    approve_plan: bool = False
    approve_params: bool = False
    approve_conclusion: bool = False


class ExpectedResults(BaseModel):
    """Machine-readable expected results for a reproducibility verdict (§12).

    Unlike ``ground_truth`` (a flat ``label -> comma-separated string`` map),
    these values point at files shipped with the paper: a DE gene list, a
    log2FC table, a genus list. Paths are resolved relative to the
    ``analysis.yaml`` (or paper manifest) that declares them.
    """

    model_config = ConfigDict(extra="forbid")

    de_genes: str | None = None
    log2fc: str | None = None
    taxa_genus: str | None = None
    #: Metric name -> threshold override, when the paper reports a bar that
    #: differs from pipeline.yaml.thresholds.
    metrics: dict[str, float] = Field(default_factory=dict)

    @field_validator("metrics")
    @classmethod
    def _thresholds_are_meaningful(cls, value: dict[str, float]) -> dict[str, float]:
        """Reject bars that cannot distinguish reproduced from not reproduced.

        Every metric is an overlap fraction or a correlation in ``[-1, 1]``; a
        threshold of ``0`` would pass on empty/vacuous overlap, so a manifest
        could lower the bar it is judged against.
        """
        for name, threshold in value.items():
            if not 0.0 < threshold <= 1.0:
                raise ValueError(
                    f"expected_results.metrics[{name!r}] = {threshold}: a reproduction "
                    "threshold must be in (0, 1]"
                )
        return value


class AnalysisSpec(BaseModel):
    """Validated analysis.yaml — a concrete run (§6.2)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int
    pipeline: str | None = None  # null → решает selector
    session: str
    inputs: dict[str, str]
    reference: ReferenceKey | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    ground_truth: dict[str, str] | None = None
    expected_results: ExpectedResults | None = None
    hitl: HitlSpec = Field(default_factory=HitlSpec)
    follow_up: None = None  # pipeline chaining — v1.0 (§6.3)

    @field_validator("schema_version")
    @classmethod
    def _validate_schema_version(cls, value: int) -> int:
        return _check_schema_version(value)

    @field_validator("follow_up", mode="before")
    @classmethod
    def _follow_up_must_be_null(cls, value: Any) -> None:
        if value is not None:
            raise ValueError(
                f"follow_up must be null in MVP: pipeline chaining — v1.0, got {value!r}"
            )
        return value


def _load_yaml(path: str | Path) -> dict[str, Any]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a YAML mapping at the top level")
    return data


def load_pipeline(path: str | Path) -> PipelineSpec:
    """Load and validate a pipeline.yaml file (§6.1)."""
    return PipelineSpec.model_validate(_load_yaml(path))


def load_analysis(path: str | Path) -> AnalysisSpec:
    """Load and validate an analysis.yaml file (§6.2)."""
    return AnalysisSpec.model_validate(_load_yaml(path))


def validate_analysis_against_pipeline(analysis: AnalysisSpec, pipeline: PipelineSpec) -> list[str]:
    """Cross-validate analysis parameters against the pipeline spec.

    Returns a list of error messages (empty list = valid). Checks:
    unknown parameter names, missing required parameters, value types,
    numeric ranges, and reference presence when the pipeline requires one.
    """
    errors: list[str] = []
    declared = {p.name: p for p in pipeline.parameters}

    for name in analysis.parameters:
        if name not in declared:
            errors.append(f"unknown parameter '{name}'")

    for name, spec in declared.items():
        if spec.required and name not in analysis.parameters:
            errors.append(f"missing required parameter '{name}'")

    for name, value in analysis.parameters.items():
        param = declared.get(name)
        if param is None:
            continue
        if param.type == "bool":
            if not isinstance(value, bool):
                errors.append(f"parameter '{name}': expected bool, got {type(value).__name__}")
        elif param.type == "int":
            if isinstance(value, bool) or not isinstance(value, int):
                errors.append(f"parameter '{name}': expected int, got {type(value).__name__}")
        elif param.type == "float":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                errors.append(f"parameter '{name}': expected float, got {type(value).__name__}")
        elif param.type == "str" and not isinstance(value, str):
            errors.append(f"parameter '{name}': expected str, got {type(value).__name__}")
        if (
            param.range is not None
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        ):
            low, high = param.range
            if not (low <= value <= high):
                errors.append(f"parameter '{name}': value {value} is outside range [{low}, {high}]")

    if pipeline.reference_required and analysis.reference is None:
        errors.append(
            f"pipeline '{pipeline.name}' requires a reference, but analysis.reference is null"
        )

    return errors


__all__ = [
    "MIGRATIONS",
    "SCHEMA_VERSION",
    "AnalysisSpec",
    "AnalysisType",
    "ExpectedOutput",
    "HitlSpec",
    "NextflowSpec",
    "ParamSpec",
    "PipelineSpec",
    "ReferenceKey",
    "ResourcesSpec",
    "SchemaVersionError",
    "load_analysis",
    "load_pipeline",
    "validate_analysis_against_pipeline",
]
