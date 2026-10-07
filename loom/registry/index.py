"""Registry index for the pipeline selector (tech-spec §7).

The selector classifies a task against the pipeline registry using
``name + description + analysis_type + input_types``. :class:`RegistryIndex`
scans the pipelines directory, validates every ``pipeline.yaml`` via
:func:`loom.registry.loader.load_pipeline`, and exposes compact summaries
for the LLM prompt plus full specs for execution.

Error policy: one invalid ``pipeline.yaml`` must not destroy the whole
index — it is collected into ``errors()`` and the pipeline is simply absent
from ``entries()``. A duplicate pipeline *name*, however, is a registry
integrity violation and raises immediately.
"""

from __future__ import annotations

import logging
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict

from loom.core.config import LoomConfig
from loom.registry.enums import AnalysisType
from loom.registry.loader import PipelineSpec, load_pipeline

logger = logging.getLogger(__name__)

#: Filename scanned inside each pipeline directory.
PIPELINE_FILENAME = "pipeline.yaml"


class PipelineSummary(BaseModel):
    """Selector-facing projection of a pipeline (§7 classification fields)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    version: str
    description: str
    analysis_type: AnalysisType
    input_types: list[str]
    organism_scope: list[str]
    reference_required: bool

    @classmethod
    def from_spec(cls, spec: PipelineSpec) -> PipelineSummary:
        return cls(
            name=spec.name,
            version=spec.version,
            description=spec.description,
            analysis_type=spec.analysis_type,
            input_types=spec.input_types,
            organism_scope=spec.organism_scope,
            reference_required=spec.reference_required,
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

    def entries(self) -> list[PipelineSummary]:
        """Summaries of all valid pipelines, sorted by name."""
        return [PipelineSummary.from_spec(spec) for spec in self._specs.values()]

    def get(self, name: str) -> PipelineSpec:
        """Full spec by pipeline name.

        Raises:
            KeyError: No pipeline with this name in the index.

        """
        try:
            return self._specs[name]
        except KeyError:
            raise KeyError(f"pipeline '{name}' not found in registry index") from None

    def by_analysis_type(self, analysis_type: AnalysisType) -> list[PipelineSummary]:
        """Summaries filtered by the centralized AnalysisType enum (§6.4)."""
        return [e for e in self.entries() if e.analysis_type == analysis_type]

    def summary_for_llm(self) -> str:
        """Compact text representation of the registry for the selector prompt.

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
