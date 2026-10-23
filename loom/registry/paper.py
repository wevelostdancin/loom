"""Paper manifest: a published analysis described as a runnable experiment.

A *paper manifest* is the bridge between a scientific article and a Loom run.
It carries the citation metadata, reuses :class:`~loom.registry.loader.AnalysisSpec`
for the technical part (pipeline, inputs, reference, parameters, expected
results) and adds the provenance a reproduction needs: DOI, title, authors.

Layout on disk (one directory per paper)::

    papers/<slug>/
        paper.yaml          # this model
        expected/           # optional: DE gene list, log2FC table, ...
        README.md           # how the authors' data maps onto the inputs

The manifest is declarative only: it never downloads data or starts a run.
Validation of the referenced files happens in :mod:`loom.reproduce`.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from loom.registry.loader import SCHEMA_VERSION, AnalysisSpec, _check_schema_version


class PaperMeta(BaseModel):
    """Citation block of a paper manifest.

    ``doi`` is optional (preprints, internal reports) but strongly
    recommended: it is what makes a verdict traceable back to a source.
    """

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1)
    doi: str | None = None
    url: str | None = None
    authors: list[str] = Field(default_factory=list)
    year: int | None = Field(default=None, ge=1900, le=2100)


class PaperSpec(BaseModel):
    """Validated ``paper.yaml``.

    Attributes:
        schema_version: Manifest schema version (same policy as the registry).
        paper: Citation metadata.
        analysis: The run itself, identical to ``analysis.yaml`` — a paper
            manifest is a superset, not a second dialect.
        smoke: When true the run only proves the execution path (e.g.
            ``-profile test``): an unpinned reference is tolerated and no
            verdict is expected. Validation warns loudly instead of failing.
        notes: Free-form reproduction notes for the operator.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: int
    paper: PaperMeta
    analysis: AnalysisSpec
    smoke: bool = False
    notes: str | None = None


def load_paper(path: str | Path) -> PaperSpec:
    """Load and validate a ``paper.yaml``.

    Args:
        path: Path to the manifest.

    Returns:
        The validated manifest.

    Raises:
        SchemaVersionError: Unknown ``schema_version``.
        ValueError: The file is not a YAML mapping, or a referenced required
            field is missing.
    """
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a YAML mapping at the top level")
    version = data.get("schema_version")
    if isinstance(version, int):
        _check_schema_version(version)
    analysis = data.get("analysis")
    if isinstance(analysis, dict):
        # One version per file: the nested analysis block inherits the
        # manifest's schema_version instead of repeating it.
        analysis.setdefault(
            "schema_version", version if isinstance(version, int) else SCHEMA_VERSION
        )
    return PaperSpec.model_validate(data)
