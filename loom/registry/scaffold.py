"""Scaffold a pipeline manifest (§6.1) that is valid before it is filled in.

Adding a real pipeline used to mean hand-writing ~40 lines of YAML and finding
out about a typo at analysis time. ``loom pipeline new`` copies the *shape* of an
already-reviewed manifest of the same analysis type (nailed-down Nextflow
revision, input types, thresholds, outputs, resources), renames it, and
validates the result through :class:`~loom.registry.loader.PipelineSpec` before
writing anything. Nothing is invented: when no manifest of that type exists yet
the scaffold is minimal and says which fields a domain expert must fill.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

from loom.registry.enums import AnalysisType
from loom.registry.loader import PipelineSpec, load_pipeline

#: Manifest the scaffold copies when several share an analysis type (the first
#: one in ``sorted()`` order is used, so the choice is deterministic).
MANIFEST_NAME = "pipeline.yaml"

#: Registry the scaffold reads templates from when ``pipelines_dir`` has none.
DEFAULT_PIPELINES_DIR = "pipelines"

#: Fields a scaffold always resets instead of inheriting from the template.
_FRESH_FIELDS = (
    "name",
    "description",
    "analysis_type",
    "organism_scope",
    "nextflow",
    "tier",
    "status",
)

_README = """# {slug}

{description}

Создано `loom pipeline new` из шаблона типа `{analysis_type}`.

## Что заполнить

1. `organism_scope` и `input_types` — под реальные данные статьи.
2. `nextflow.revision` — пин на версию, на которой статью воспроизводили.
3. `parameters` — только те, что статья указывает явно; для остальных
   `passthrough_params: true` (флаги уйдут в Nextflow как есть).
4. `expected_outputs` — глобы файлов, из которых считаются метрики.
5. `thresholds` — пороги из статьи (ключ: `overlap_de_genes`,
   `log2fc_correlation`, `overlap_taxa_genus` — по типу анализа).
6. После проверки утвердить черновик (кнопка «Утвердить» в UI или
   `POST /pipelines/{slug}/approve`). В Core — только осознанно:
   `POST /pipelines/{slug}/promote`.

## Проверка

```bash
loom validate {manifest}
loom reproduce papers/<slug>/paper.yaml --dry-run   # после заполнения paper.yaml
```
"""


def _existing_shape(pipelines_dir: Path, analysis_type: AnalysisType) -> dict[str, Any] | None:
    """Raw payload of the first shipped manifest of ``analysis_type``.

    Used as a template so the scaffold inherits a pinned Nextflow revision and
    thresholds that a reviewer already checked, instead of inventing versions.
    """
    for path in sorted(pipelines_dir.glob(f"*/{MANIFEST_NAME}")):
        try:
            payload = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(payload, dict) and payload.get("analysis_type") == analysis_type.value:
            return payload
    return None


def _minimal_payload(slug: str, analysis_type: AnalysisType) -> dict[str, Any]:
    """Smallest manifest that validates — every TODO is explicit in the YAML."""
    return {
        "schema_version": 1,
        "name": slug,
        "version": "0.1.0",
        "description": f"{slug}: TODO — одна строка о том, что считает пайплайн",
        "analysis_type": analysis_type.value,
        "organism_scope": [],
        "input_types": [],
        "reference_required": True,
        "nextflow": {"pipeline": "TODO/nf-core-pipeline", "revision": "TODO"},
        "parameters": [],
        "thresholds": {},
        "expected_outputs": [
            {"name": "multiqc_report", "path": "results/multiqc/*.html", "format": "html"}
        ],
    }


def scaffold_pipeline(
    slug: str,
    *,
    analysis_type: AnalysisType,
    pipelines_dir: str | Path = "pipelines",
    nextflow: str | None = None,
    revision: str | None = None,
    organism_scope: Sequence[str] = (),
    description: str | None = None,
    force: bool = False,
) -> Path:
    """Write a valid ``pipelines/<slug>/pipeline.yaml`` plus a short README.

    Args:
        slug: Pipeline name; must satisfy the manifest name pattern.
        analysis_type: Analysis type the scaffold is shaped after.
        pipelines_dir: Registry directory that receives ``<slug>/``.
        nextflow: nf-core pipeline; defaults to the template's pin.
        revision: Pinned revision; defaults to the template's pin.
        organism_scope: Organisms the pipeline applies to.
        description: One-line description; defaults to a TODO marker.
        force: Overwrite an existing ``<slug>/pipeline.yaml``.

    Returns:
        Path of the written manifest.

    Raises:
        FileExistsError: The manifest exists and ``force`` is false.
        ValueError: The resulting manifest does not validate (bad slug, a
            missing Nextflow pin, an unknown threshold key, ...).

    """
    root = Path(pipelines_dir) / slug
    manifest = root / MANIFEST_NAME
    if manifest.exists() and not force:
        raise FileExistsError(
            f"{manifest} already exists — pass --force to overwrite it, or choose another slug"
        )

    # Inherit from the target registry, then from the shipped one: scaffolding
    # into `--dir /tmp/x` should still pick up the reviewed nf-core pin.
    template = (
        _existing_shape(Path(pipelines_dir), analysis_type)
        or _existing_shape(Path(DEFAULT_PIPELINES_DIR), analysis_type)
        or _minimal_payload(slug, analysis_type)
    )
    payload = {key: value for key, value in template.items() if key not in _FRESH_FIELDS}
    payload.update(
        {
            "schema_version": 1,
            "name": slug,
            "version": template.get("version", "0.1.0"),
            "description": description or f"{slug}: TODO — одна строка о том, что считает пайплайн",
            "analysis_type": analysis_type.value,
            "organism_scope": list(organism_scope),
            # A new manifest is not trusted yet: it is invisible to the
            # selector and cannot run until it is reviewed and approved.
            "tier": "optional",
            "status": "draft",
            "nextflow": {
                "pipeline": nextflow or template.get("nextflow", {}).get("pipeline", ""),
                "revision": revision or template.get("nextflow", {}).get("revision", ""),
            },
        }
    )

    # Validate first, write second: a scaffold that fails the loader would just
    # move the error to analysis time.
    spec = PipelineSpec.model_validate(payload)

    root.mkdir(parents=True, exist_ok=True)
    header = (
        f"# pipelines/{slug}/pipeline.yaml — schema §6.1\n"
        f"# Создано `loom pipeline new --analysis-type {analysis_type.value}`.\n"
        "# TODO-поля помечены в README.md рядом.\n"
    )
    manifest.write_text(
        header + yaml.safe_dump(spec.model_dump(mode="json"), sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    if not (root / "README.md").exists() or force:
        (root / "README.md").write_text(
            _README.format(
                slug=slug,
                description=spec.description,
                analysis_type=analysis_type.value,
                manifest=manifest,
            ),
            encoding="utf-8",
        )

    # Round-trip through the loader so a green scaffold is evidence, not hope.
    load_pipeline(manifest)
    return manifest


__all__ = ["DEFAULT_PIPELINES_DIR", "MANIFEST_NAME", "scaffold_pipeline"]
