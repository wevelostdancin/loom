"""Registry index for the pipeline selector (tech-spec §7).

The selector classifies a task against the curated **core** registry using
``name + description + analysis_type + input_types``. :class:`RegistryIndex`
scans the pipelines directory, validates every ``pipeline.yaml`` via
:func:`loom.registry.loader.load_pipeline`, and exposes compact summaries
for the LLM prompt plus full specs for execution.

Only pipelines with ``tier: core`` **and** ``status: approved`` are visible
to the selector. Optional pipelines can be run explicitly from
``analysis.yaml``; drafts cannot run at all. The full catalog stays available
through :meth:`all_entries` for the management UI.

Error policy: one invalid ``pipeline.yaml`` must not destroy the whole
index — it is collected into ``errors()`` and the pipeline is simply absent
from ``all_entries()``. A duplicate pipeline *name*, however, is a registry
integrity violation and raises immediately.
"""

from __future__ import annotations

import logging
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict

from loom.core.config import LoomConfig
from loom.registry.enums import AnalysisType
from loom.registry.loader import (
    PipelineSpec,
    PipelineState,
    PipelineStatus,
    PipelineTier,
    load_pipeline,
)

logger = logging.getLogger(__name__)

#: Filename scanned inside each pipeline directory.
PIPELINE_FILENAME = "pipeline.yaml"


class PipelineSummary(BaseModel):
    """Selector/UI-facing projection of a pipeline (§7 classification fields)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    version: str
    description: str
    analysis_type: AnalysisType
    input_types: list[str]
    organism_scope: list[str]
    reference_required: bool
    tier: PipelineTier
    status: PipelineStatus
    #: Explicit listing state (never inferred by the UI): a draft is not
    #: approved, an unavailable pipeline is approved but its local script is
    #: missing, everything else is executable.
    state: PipelineState
    selector_visible: bool
    parameter_count: int
    passthrough_params: bool
    verdict_capable: bool

    @classmethod
    def from_spec(
        cls, spec: PipelineSpec, *, state: PipelineState | None = None
    ) -> PipelineSummary:
        if state is None:
            state = "draft" if not spec.runnable else "executable"
        return cls(
            name=spec.name,
            version=spec.version,
            description=spec.description,
            analysis_type=spec.analysis_type,
            input_types=spec.input_types,
            organism_scope=spec.organism_scope,
            reference_required=spec.reference_required,
            tier=spec.tier,
            status=spec.status,
            state=state,
            selector_visible=spec.selector_visible,
            parameter_count=len(spec.parameters),
            passthrough_params=spec.passthrough_params,
            verdict_capable=spec.verdict_capable,
        )


class RegistryIndex:
    """In-memory index of all valid pipelines under a directory.

    Args:
        path: Pipelines directory; defaults to ``LoomConfig().registry_path``.

    Raises:
        FileNotFoundError: ``path`` does not exist or is not a directory.
        ValueError: Two valid pipelines share the same ``name``.

    """

    def __init__(self, path: str | Path | None = None) -> None:
        if path is None:
            path = LoomConfig().registry_path
        self._path = Path(path)
        if not self._path.is_dir():
            raise FileNotFoundError(f"registry path is not a directory: {self._path}")

        self._specs: dict[str, PipelineSpec] = {}
        self._errors: list[tuple[Path, str]] = []

        for yaml_path in sorted(self._path.rglob(PIPELINE_FILENAME)):
            try:
                spec = load_pipeline(yaml_path)
            except (ValueError, yaml.YAMLError, OSError) as exc:
                # pydantic ValidationError subclasses ValueError; one bad
                # file must not kill the whole index (§7 error policy).
                self._errors.append((yaml_path, str(exc)))
                logger.warning("invalid pipeline spec skipped: %s: %s", yaml_path, exc)
                continue
            if spec.name in self._specs:
                raise ValueError(
                    f"duplicate pipeline name '{spec.name}': "
                    f"{yaml_path} conflicts with an already indexed pipeline"
                )
            self._specs[spec.name] = spec

    @property
    def path(self) -> Path:
        """Directory the index was built from."""
        return self._path

    def errors(self) -> list[tuple[Path, str]]:
        """Collected ``(path, error message)`` for invalid pipeline.yaml files."""
        return list(self._errors)

    def _state(self, spec: PipelineSpec) -> PipelineState:
        """The listing state of one manifest, checked against this checkout.

        A draft is never executable. An approved pipeline whose Nextflow entry
        is a repo-local .nf script is executable only while that script exists:
        a manifest that points at a missing file would otherwise look runnable
        until the run fails at launch.
        """
        if not spec.runnable:
            return "draft"
        source = spec.nextflow.pipeline
        if source.endswith(".nf") and not source.startswith("nf-core/"):
            script = Path(source)
            if not script.is_absolute():
                script = self._path.parent / script
            if not script.is_file():
                return "unavailable"
        return "executable"

    def all_entries(self) -> list[PipelineSummary]:
        """Summaries of every valid pipeline, including optional and draft ones."""
        return [
            PipelineSummary.from_spec(spec, state=self._state(spec))
            for spec in self._specs.values()
        ]

    def all_specs(self) -> list[PipelineSpec]:
        """Full specs of every valid pipeline, including optional and draft ones."""
        return list(self._specs.values())

    def entries(self) -> list[PipelineSummary]:
        """Selector-visible summaries: curated core pipelines that are approved."""
        return [
            PipelineSummary.from_spec(spec, state=self._state(spec))
            for spec in self._specs.values()
            if spec.selector_visible
        ]

    def get(self, name: str) -> PipelineSpec:
        """Full spec by pipeline name (drafts included; use require_runnable to run).

        Raises:
            KeyError: No pipeline with this name in the index.

        """
        try:
            return self._specs[name]
        except KeyError:
            raise KeyError(f"pipeline '{name}' not found in registry index") from None

    def require_runnable(self, name: str) -> PipelineSpec:
        """Full spec for an explicit run; drafts are refused.

        Raises:
            KeyError: No pipeline with this name in the index.
            ValueError: The pipeline is still a draft and must be approved first.

        """
        spec = self.get(name)
        if not spec.runnable:
            raise ValueError(
                f"pipeline '{name}' is a draft and cannot run; approve it first "
                "(POST /pipelines/{name}/approve)"
            )
        return spec

    def by_analysis_type(self, analysis_type: AnalysisType) -> list[PipelineSummary]:
        """Selector-visible summaries filtered by the centralized enum (§6.4)."""
        return [e for e in self.entries() if e.analysis_type == analysis_type]

    def summary_for_llm(self) -> str:
        """Compact text representation of the curated core registry for the selector.

        One line per pipeline: ``name + analysis_type + description +
        input_types`` — exactly the fields the selector classifies on (§7).
        """
        lines = [
            f"- {e.name} ({e.analysis_type.value}): {e.description} "
            f"inputs: {', '.join(e.input_types)}"
            for e in self.entries()
        ]
        return "\n".join(lines)


__all__ = [
    "PIPELINE_FILENAME",
    "PipelineSummary",
    "RegistryIndex",
]
