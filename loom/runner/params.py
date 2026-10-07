"""Parameter validation and params-file assembly for the Nextflow runner (§5).

The LLM never writes bash to launch pipelines: parameter values are validated
against the declarative schema in ``pipeline.yaml`` (pydantic models, not
regex over a command line) and passed to Nextflow exclusively through a
YAML params-file assembled with ``yaml.safe_dump`` — no string interpolation
into a shell command, hence no shell injections.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import yaml

from loom.registry.loader import ParamSpec, PipelineSpec
from loom.registry.references import PLACEHOLDER_SHA256, ReferenceEntry

logger = logging.getLogger(__name__)

#: Key suffixes that mark an input as a reference-genome file. Used by
#: :func:`check_no_reference_mixing` as a simplified heuristic (see its
#: docstring for the documented limitation).
REF_LIKE_SUFFIXES: tuple[str, ...] = (
    "_fasta",
    "_fa",
    "_fna",
    "_gtf",
    "_gff",
    "_index",
    "_annotation",
)


def _check_value(name: str, spec: ParamSpec, value: Any) -> str | None:
    """Return an error message for a single value, or ``None`` if valid."""
    if spec.type == "bool":
        if not isinstance(value, bool):
            return f"parameter '{name}': expected bool, got {type(value).__name__}"
    elif spec.type == "int":
        # bool is a subclass of int in Python — reject it explicitly.
        if isinstance(value, bool) or not isinstance(value, int):
            return f"parameter '{name}': expected int, got {type(value).__name__}"
    elif spec.type == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return f"parameter '{name}': expected float, got {type(value).__name__}"
    elif spec.type == "str" and not isinstance(value, str):
        return f"parameter '{name}': expected str, got {type(value).__name__}"

    if spec.range is not None and isinstance(value, (int, float)) and not isinstance(value, bool):
        low, high = spec.range
        if not (low <= value <= high):
            return f"parameter '{name}': value {value} is outside range [{low}, {high}]"
    return None


def validate_params(pipeline: PipelineSpec, params: dict[str, Any]) -> dict[str, Any]:
    """Validate ``params`` against the schema in ``pipeline.yaml.parameters``.

    Checks declared names only (unknown names are errors), value types
    (``bool`` never passes as ``int``/``float``), numeric ``range``, and
    ``required`` presence. Defaults are substituted for omitted optional
    parameters.

    Args:
        pipeline: Validated pipeline spec (source of the parameter schema).
        params: Raw parameter values for this run.

    Returns:
        Normalized parameter dict with defaults filled in.

    Raises:
        ValueError: One or more problems found; the message lists all of them.

    """
    problems: list[str] = []
    declared = {p.name: p for p in pipeline.parameters}
    normalized: dict[str, Any] = {}

    for name in params:
        if name not in declared:
            problems.append(f"unknown parameter '{name}'")

    for name, spec in declared.items():
        if name in params:
            error = _check_value(name, spec, params[name])
            if error is not None:
                problems.append(error)
                continue
            normalized[name] = params[name]
        elif spec.required:
            problems.append(f"missing required parameter '{name}'")
        elif spec.default is not None:
            normalized[name] = spec.default

    if problems:
        raise ValueError("parameter validation failed: " + "; ".join(problems))
    return normalized


def build_params_file(
    pipeline: PipelineSpec,
    params: dict[str, Any],
    inputs: dict[str, str],
    reference: ReferenceEntry | None,
    out_dir: Path,
) -> Path:
    """Assemble the temporary YAML params-file handed to ``nextflow -params-file``.

    Content: validated parameters (defaults substituted) + raw ``inputs``
    paths + a ``reference`` block with the registry metadata when a reference
    is provided. Everything is serialized with ``yaml.safe_dump`` — values
    such as ``"; rm -rf /"`` remain plain YAML strings and can never reach a
    shell command line.

    Args:
        pipeline: Pipeline spec whose parameter schema validates ``params``.
        params: Raw parameter values (validated here; idempotent for
            already-normalized dicts).
        inputs: Input file paths, keyed by pipeline input name.
        reference: Reference entry, or ``None``.
        out_dir: Directory for the params-file (usually the run work dir);
            created if missing.

    Returns:
        Path to the written ``params.yaml``.

    Raises:
        ValueError: Parameter validation failed (see :func:`validate_params`).

    """
    normalized = validate_params(pipeline, params)
    content: dict[str, Any] = dict(normalized)
    content.update(inputs)
    if reference is not None:
        content["reference"] = {
            "organism": reference.organism,
            "assembly": reference.assembly,
            "source": reference.source,
            "source_release": reference.source_release,
            "sha256": reference.sha256,
        }

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "params.yaml"
    path.write_text(
        yaml.safe_dump(content, default_flow_style=False, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    logger.debug("params-file written: %s", path)
    return path


def check_reference(pipeline: PipelineSpec, reference: ReferenceEntry | None) -> None:
    """Enforce reference policy for a run (§5 step 2).

    Args:
        pipeline: Pipeline spec (``reference_required`` flag).
        reference: Reference entry chosen for the run, or ``None``.

    Raises:
        ValueError: Pipeline requires a reference but none was provided, or
            the provided reference hash is not pinned (``sha256`` is the
            literal ``"PLACEHOLDER"``).

    Warns:
        logging warning when a reference is passed to a pipeline that does
        not require one (not an error — the extra block is harmless).

    """
    if pipeline.reference_required:
        if reference is None:
            raise ValueError(
                f"pipeline '{pipeline.name}' requires a reference, but none was provided"
            )
        if reference.sha256 == PLACEHOLDER_SHA256:
            raise ValueError(
                "reference hash not pinned: sha256 is PLACEHOLDER — "
                "refusing to run against an unverified reference"
            )
    elif reference is not None:
        logger.warning(
            "pipeline '%s' does not require a reference, but one was provided "
            "(%s / %s) — it will still be passed to the pipeline",
            pipeline.name,
            reference.organism,
            reference.assembly,
        )


def check_no_reference_mixing(inputs: dict[str, str], reference: ReferenceEntry | None) -> None:
    """Reject inputs that appear to combine references from different sources.

    Simplified heuristic (full cross-check against the path registry comes
    with the real reference store integration): an input key ending with one
    of :data:`REF_LIKE_SUFFIXES` is treated as a reference-genome file. If
    two or more such paths are present, they must all live in the same
    parent directory — a proxy for "one organism/assembly". Explicit marking
    (e.g. a ``reference_group`` key) is not yet supported; when the registry
    gains real file paths, this check will compare paths against a single
    ``ReferenceEntry`` by organism/assembly metadata instead.

    Args:
        inputs: Input paths for the run.
        reference: Reference entry for the run (currently unused by the
            heuristic; kept in the signature for the future full check).

    Raises:
        ValueError: Ref-like paths from more than one directory detected.

    """
    ref_values = [
        value
        for key, value in inputs.items()
        if isinstance(value, str) and key.endswith(REF_LIKE_SUFFIXES)
    ]
    if len(ref_values) < 2:
        return
    parents = {str(Path(value).parent) for value in ref_values}
    if len(parents) > 1:
        raise ValueError(
            "reference mixing detected: ref-like inputs come from different "
            f"directories {sorted(parents)} — all reference files must belong "
            "to a single organism/assembly"
        )


__all__ = [
    "REF_LIKE_SUFFIXES",
    "build_params_file",
    "check_no_reference_mixing",
    "check_reference",
    "validate_params",
]
