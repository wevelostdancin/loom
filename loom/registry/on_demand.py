"""On-demand nf-core pipelines: draft -> approve -> promote.

The flow is intentionally not automatic:

1. request_pipeline writes tier=optional, status=draft - the selector never
   sees it and the runner refuses to launch it;
2. a domain expert fills parameters, thresholds and expected outputs, then
   approve_pipeline re-validates the manifest and flips status;
3. promote_pipeline is a separate decision that puts the pipeline in the
   curated core, where the selector can use it.

No step installs all nf-core pipelines or makes an unapproved pipeline
selectable.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from loom.registry.catalog import (
    CatalogEntry,
    get_catalog_entry,
    normalize_pipeline_name,
)
from loom.registry.enums import AnalysisType
from loom.registry.index import RegistryIndex
from loom.registry.loader import PipelineSpec

_PINNED_REVISION_RE = re.compile(r"^(?:v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?|[0-9a-f]{7,40})$")
_FLOATING_REVISIONS = frozenset({"latest", "main", "master", "dev", "develop", "head"})
_NO_REFERENCE_TYPES = frozenset({AnalysisType.QC_ASSESSMENT, AnalysisType.DATA_RETRIEVAL})


class PipelineStateError(ValueError):
    """The manifest exists but is in the wrong lifecycle state for this action."""


@dataclass
class DraftResult:
    """A requested draft plus the checks a human should see before approving."""

    path: Path
    spec: PipelineSpec
    checks: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _manifest_path(registry_path: str | Path, name: str) -> tuple[Path, str]:
    slug = normalize_pipeline_name(name)
    root = Path(registry_path)
    if not root.is_dir():
        raise FileNotFoundError(f"registry path is not a directory: {root}")
    return root / slug / "pipeline.yaml", slug


def validate_revision(revision: str | None) -> str:
    if not revision or not revision.strip():
        raise ValueError(
            "revision is required: pin the nf-core release (not 'latest') before "
            "a draft can be created"
        )
    value = revision.strip()
    if value.lower() in _FLOATING_REVISIONS:
        raise ValueError(f"revision {value!r} is not pinned; use a release tag")
    if not _PINNED_REVISION_RE.fullmatch(value):
        raise ValueError(f"revision {value!r} is not pinned; use a release tag or a commit SHA")
    return value


def _default_inputs(analysis_type: AnalysisType) -> list[str]:
    if analysis_type is AnalysisType.DATA_RETRIEVAL:
        return ["accession_list"]
    return ["fastq"]


def _write_spec(path: Path, spec: PipelineSpec, notes: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = "\n".join(f"# {line}" for line in notes) + "\n"
    path.write_text(
        header + yaml.safe_dump(spec.model_dump(mode="json"), sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def request_pipeline(
    registry_path: str | Path,
    name: str,
    *,
    revision: str | None = None,
    analysis_type: AnalysisType | None = None,
    description: str | None = None,
    input_types: list[str] | None = None,
    reference_required: bool | None = None,
    organism_scope: list[str] | None = None,
    requested_by: str = "pilot",
) -> DraftResult:
    """Create a validated, non-selectable draft for an nf-core pipeline.

    Args:
        registry_path: Registry directory that receives '<slug>/pipeline.yaml'.
        name: 'nf-core/<slug>' or a bare slug.
        revision: Pinned upstream release; defaults to the catalog entry's
            known latest release when the pipeline is in the curated index.
        analysis_type: Loom analysis type; defaults to the catalog metadata.
        description: Optional one-line description override.
        input_types: Optional input-type override.
        reference_required: Optional reference gate override.
        organism_scope: Organisms the configured variant applies to. Required
            when the same upstream pipeline already exists for a different
            organism: disjoint scopes create a distinct explicit-run variant.
        requested_by: Actor recorded in the manifest header (audit attribution).

    Raises:
        FileExistsError: A pipeline with this name or directory already exists.
        ValueError: Invalid name, missing/unpinned revision, missing analysis
            type for an uncatalogued pipeline, or a manifest that fails schema
            validation.

    """
    path, slug = _manifest_path(registry_path, name)
    root = Path(registry_path)
    specs = RegistryIndex(root).all_specs()
    if path.exists() or any(spec.name == slug for spec in specs):
        raise FileExistsError(f"pipeline '{slug}' already exists in {root}")
    upstream = f"nf-core/{slug}"
    scope_list = [item.strip() for item in (organism_scope or []) if item.strip()]
    scope = set(scope_list)
    aliases = [spec for spec in specs if spec.nextflow.pipeline == upstream]
    if aliases:
        names = ", ".join(spec.name for spec in aliases)
        if not scope:
            raise FileExistsError(
                f"{upstream} is already represented by {names}; specify organism_scope "
                "to create a distinct explicit-run variant, or reuse the existing entry"
            )
        conflicts = sorted(
            f"{spec.name} ({', '.join(spec.organism_scope) or 'any organism'})"
            for spec in aliases
            if not spec.organism_scope or scope & set(spec.organism_scope)
        )
        if conflicts:
            raise FileExistsError(
                f"{upstream} already covers the requested organism(s) in "
                f"{', '.join(conflicts)}; reuse that entry instead"
            )

    entry: CatalogEntry | None = get_catalog_entry(slug)
    pinned_revision = validate_revision(revision or (entry.latest_version if entry else None))
    resolved_type = analysis_type or (entry.analysis_type if entry else None)
    if resolved_type is None:
        raise ValueError(
            f"analysis_type is required for '{slug}': it is not in the local "
            "nf-core catalog, so Loom cannot infer what the pipeline computes"
        )
    resolved_reference = (
        reference_required
        if reference_required is not None
        else (entry.reference_required if entry else resolved_type not in _NO_REFERENCE_TYPES)
    )
    resolved_inputs = list(
        input_types or (entry.input_types if entry else _default_inputs(resolved_type))
    )
    resolved_description = (
        description
        or (entry.description if entry else None)
        or f"nf-core/{slug}: черновик пайплайна, запрошенный по требованию"
    )

    payload: dict[str, Any] = {
        "schema_version": 1,
        "name": slug,
        "version": "0.1.0",
        "description": resolved_description,
        "analysis_type": resolved_type.value,
        "organism_scope": scope_list,
        "input_types": resolved_inputs,
        "reference_required": resolved_reference,
        "tier": "optional",
        "status": "draft",
        "nextflow": {"pipeline": f"nf-core/{slug}", "revision": pinned_revision},
        "parameters": [],
        "thresholds": {},
        "expected_outputs": [
            {"name": "multiqc_report", "path": "results/multiqc/*.html", "format": "html"}
        ],
        "resources": {"cpus": 4, "memory_gb": 16},
        "passthrough_params": True,
    }
    spec = PipelineSpec.model_validate(payload)

    from loom.provenance.verdict import metrics_for

    warnings = [
        "Черновик не виден селектору и не может запускаться до утверждения.",
        "Схема parameters пуста: до утверждения пайплайн запускается с дефолтами, "
        "а произвольные scalar-параметры передаются как есть (passthrough).",
        "Образы контейнеров объявлены в запиненном nf-core пайплайне; проверьте их "
        "при утверждении доменным экспертом.",
        "Проверьте resources и замените placeholder expected_outputs до утверждения.",
    ]
    if metrics_for(resolved_type):
        warnings.append(
            "thresholds пусты: verdict не будет рассчитан, пока эксперт не добавит "
            "пороги и expected_outputs."
        )
    else:
        warnings.append(
            "Для этого типа анализа метрики вердикта не предусмотрены: прогон даёт "
            "execution-провенанс без verdict."
        )
    if entry is None:
        warnings.append(
            f"nf-core/{slug} отсутствует в локальном каталоге; проверьте имя "
            "upstream-пайплайна и релиз до утверждения."
        )
    checks = {
        "catalog": "found" if entry is not None else "not_found",
        "revision": "pinned",
        "containers": "nf-core-managed",
    }
    _write_spec(
        path,
        spec,
        [
            f"pipelines/{slug}/pipeline.yaml - on-demand draft.",
            f"Requested by {requested_by}; upstream nf-core/{slug}@{pinned_revision}.",
            "status: draft - not visible to the agent, not runnable.",
            f"Approve after review: POST /pipelines/{slug}/approve",
            f"Promote to core only after approval: POST /pipelines/{slug}/promote",
        ],
    )
    return DraftResult(path=path, spec=spec, checks=checks, warnings=warnings)


def approve_pipeline(registry_path: str | Path, name: str, *, actor: str = "pilot") -> PipelineSpec:
    """Approve a reviewed draft; it stays optional until explicitly promoted."""
    path, slug = _manifest_path(registry_path, name)
    if not path.is_file():
        raise FileNotFoundError(f"pipeline '{slug}' was not found in {Path(registry_path)}")

    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: expected a YAML mapping")
    if payload.get("name") != slug:
        raise ValueError(f"{path}: name must stay '{slug}'; rename by creating a new pipeline")
    if payload.get("status") != "draft":
        raise PipelineStateError(f"pipeline '{slug}' is not a draft; nothing to approve")

    payload["status"] = "approved"
    payload["tier"] = "optional"
    spec = PipelineSpec.model_validate(payload)
    _write_spec(
        path,
        spec,
        [
            f"pipelines/{slug}/pipeline.yaml - approved on-demand pipeline.",
            f"Approved by {actor}; still optional, not visible to the agent.",
            f"Promote to core: POST /pipelines/{slug}/promote",
        ],
    )
    return spec


def promotion_readiness(spec: PipelineSpec) -> list[str]:
    """Unmet conditions behind the "core is production-ready" promise (§7).

    ``tier=core`` is what the selector uses to put a pipeline in front of the
    agent, so promoting is the moment the platform claims the pipeline is
    calibrated. Before the 2026-11-12 audit the route checked only
    ``status == approved``: an empty draft (no thresholds, a glob placeholder
    for its outputs) became selector-visible in two requests. These are the
    conditions the code can actually verify; a known-good run and a pinned
    reference are checked by the run itself and by the reference registry.

    Returns:
        Human-readable problems; empty when the manifest is promotable.

    """
    from loom.provenance.verdict import metrics_for

    problems: list[str] = []
    if not spec.thresholds and metrics_for(spec.analysis_type):
        problems.append("thresholds are empty, so no verdict can be computed")
    placeholders = sorted(
        {entry.path for entry in spec.expected_outputs if "*" in entry.path or "?" in entry.path}
    )
    if placeholders:
        problems.append("expected_outputs are still placeholders: " + ", ".join(placeholders))
    return problems


def promote_pipeline(
    registry_path: str | Path,
    name: str,
    *,
    actor: str = "pilot",
    acknowledge_unverified: bool = False,
) -> PipelineSpec:
    """Add an approved optional pipeline to the curated core.

    Raises:
        PipelineStateError: Not approved, or not production-ready and the
            caller did not explicitly acknowledge it (an operator may promote
            a knowingly unverified pipeline; the acknowledgement is recorded
            by the API in the audit journal).

    """
    path, slug = _manifest_path(registry_path, name)
    if not path.is_file():
        raise FileNotFoundError(f"pipeline '{slug}' was not found in {Path(registry_path)}")

    spec = PipelineSpec.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    if spec.name != slug:
        raise ValueError(f"{path}: name must stay '{slug}'")
    if spec.status != "approved":
        raise PipelineStateError(f"pipeline '{slug}' must be approved before it can be promoted")
    problems = promotion_readiness(spec)
    if problems and not acknowledge_unverified:
        raise PipelineStateError(
            f"pipeline '{slug}' is not production-ready: "
            + "; ".join(problems)
            + "; fix the manifest or acknowledge it explicitly"
        )
    spec = spec.model_copy(update={"tier": "core"})
    notes = [
        f"pipelines/{slug}/pipeline.yaml - curated core pipeline.",
        f"Promoted by {actor}; the agent can now choose it.",
    ]
    if problems:
        notes.append("Promoted unverified (acknowledged): " + "; ".join(problems) + ".")
    _write_spec(path, spec, notes)
    return spec


__all__ = [
    "DraftResult",
    "PipelineStateError",
    "approve_pipeline",
    "promote_pipeline",
    "promotion_readiness",
    "request_pipeline",
    "validate_revision",
]
