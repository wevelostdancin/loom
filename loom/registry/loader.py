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
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from loom.registry.enums import AnalysisType

SCHEMA_VERSION = 1

#: Whether the selector may consider a pipeline at all.
PipelineTier = Literal["core", "optional"]

#: Lifecycle of an on-demand pipeline: drafts are refused at execution time.
PipelineStatus = Literal["approved", "draft"]

#: Execution state a registry listing reports for one manifest: approved and
#: launchable, still a draft, or approved but not executable by this checkout
#: (a repo-local Nextflow script the manifest names is missing).
PipelineState = Literal["executable", "draft", "unavailable"]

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
    """Nextflow project pin (§6.1).

    `pipeline` is either a remote project (`nf-core/rnaseq`) or a
    repository-relative local `.nf` script. A local script is resolved to an
    absolute path by the runner and launched without `-revision`; the revision
    field remains required so every manifest has an explicit source pin.
    """

    model_config = ConfigDict(extra="forbid")

    #: Both values land in the Nextflow argv: a leading '-' or whitespace
    #: would be parsed as a CLI option instead of a pipeline/revision name.
    pipeline: str = Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_./-]*$")
    revision: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_./+-]*$")
    #: Optional per-pipeline Nextflow profile (e.g. "local" for a pipeline
    #: that runs without a container engine). None inherits the deployment
    #: default (LOOM_NEXTFLOW_PROFILE); an empty profile means no -profile.
    profile: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_,.-]*$")


class ParamSpec(BaseModel):
    """Single pipeline parameter declaration (§6.1)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    type: Literal["int", "float", "str", "bool"]
    default: Any = None
    required: bool = False
    range: tuple[float, float] | None = None
    description: str | None = None
    #: Name the parameter takes in the Nextflow params file when it differs
    #: from ``name`` (e.g. loom-side ``min_quality`` -> nf-core's
    #: ``min_trimmed_reads``). ``None`` means "same name".
    maps_to: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]+$")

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
    """Artefact the pipeline is expected to produce (§6.1).

    ``kind`` is ``file`` (verified by size and sha256) or ``dir`` (verified by a
    non-empty deterministic tree manifest/hash); path results that name a
    directory (e.g. ``results/trim``) must say so explicitly.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    path: str
    format: str
    kind: Literal["file", "dir"] = "file"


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
    #: Curated core pipelines are visible to the selector; optional ones are
    #: runnable only from an explicit analysis.yaml.
    tier: PipelineTier = "core"
    #: A draft was requested on demand and is not runnable until approved.
    status: PipelineStatus = "approved"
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

    @property
    def selector_visible(self) -> bool:
        """Whether the LLM selector may choose this pipeline."""
        return self.tier == "core" and self.status == "approved"

    @property
    def runnable(self) -> bool:
        """Whether an explicit analysis.yaml may launch this pipeline."""
        return self.status == "approved"

    @property
    def verdict_capable(self) -> bool:
        """Whether the pipeline declares both thresholds and output globs.

        Thresholds alone are not enough: without expected_outputs the
        provenance extractor has no files to read a metric from.
        """
        return bool(self.thresholds) and bool(self.expected_outputs)

    @field_validator("thresholds")
    @classmethod
    def _threshold_keys_are_metrics(
        cls, value: dict[str, float], info: ValidationInfo
    ) -> dict[str, float]:
        """Reject threshold keys no metric of this analysis_type consumes.

        A typo (e.g. overlap_de_gene) would otherwise pass validation, match
        no metric, and persist a negative verdict for every run of the
        pipeline (12) — a configuration mistake becomes an audit record.
        """
        analysis_type = (info.data or {}).get("analysis_type")
        if not value or analysis_type is None:
            return value
        # Lazy import: loom.provenance.verdict imports this module's enum.
        from loom.provenance.verdict import metrics_for

        known = {metric.threshold_key for metric in metrics_for(analysis_type)}
        unknown = sorted(set(value) - known)
        if unknown:
            raise ValueError(
                f"unknown threshold key(s): {', '.join(unknown)}; for "
                f"analysis_type '{analysis_type}' known keys are: "
                f"{', '.join(sorted(known)) or 'none'}"
            )
        return value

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
        # Two parameters mapping to the same Nextflow key silently collapse
        # (last one wins) in the params file.
        mapped = [p.maps_to or p.name for p in self.parameters]
        collisions = sorted({key for key in mapped if mapped.count(key) > 1})
        if collisions:
            raise ValueError(f"duplicate nextflow parameter keys: {', '.join(collisions)}")
        reserved = sorted(set(mapped) & {"outdir", "reference"})
        if reserved:
            raise ValueError(
                f"parameter name(s) {', '.join(reserved)} are reserved by the params-file builder"
            )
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
    #: Chain id the session must execute as a DAG of pipeline steps
    #: (docs/superpowers/specs/2026-11-04-planned-execution-design.md). The
    #: explicit id replaces chain auto-selection, which cannot decide between
    #: two chains of the same data kind. null → no chain (single pipeline path).
    chain: str | None = None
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

    @model_validator(mode="after")
    def _pipeline_or_chain(self) -> AnalysisSpec:
        """A manifest names one execution path — a pipeline or a chain.

        Both at once would leave two competing plans for one run: the chain's
        steps already name their pipelines, so the choice must be explicit.
        """
        if self.pipeline is not None and self.chain is not None:
            raise ValueError(
                "analysis.yaml must name either 'pipeline' or 'chain', not both "
                f"(pipeline={self.pipeline!r}, chain={self.chain!r})"
            )
        return self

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
    from loom.runner.params import validate_params

    errors: list[str] = []
    if pipeline.reference_required and analysis.reference is None:
        errors.append(
            f"pipeline '{pipeline.name}' requires a reference, but analysis.reference is null"
        )
    try:
        validate_params(pipeline, analysis.parameters)
    except ValueError as exc:
        message = str(exc)
        prefix = "parameter validation failed: "
        if message.startswith(prefix):
            message = message[len(prefix) :]
        errors.extend(part for part in message.split("; ") if part)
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
    "PipelineState",
    "PipelineStatus",
    "PipelineTier",
    "ReferenceKey",
    "ResourcesSpec",
    "SchemaVersionError",
    "load_analysis",
    "load_pipeline",
    "validate_analysis_against_pipeline",
]
