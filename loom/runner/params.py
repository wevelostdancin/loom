"""Parameter validation and params-file assembly for the Nextflow runner (§5).

The LLM never writes bash to launch pipelines: parameter values are validated
against the declarative schema in ``pipeline.yaml`` (pydantic models, not
regex over a command line) and passed to Nextflow exclusively through a
YAML params-file assembled with ``yaml.safe_dump`` — no string interpolation
into a shell command, hence no shell injections.
"""

from __future__ import annotations

import csv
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

    Checks declared names (value types — ``bool`` never passes as
    ``int``/``float`` — numeric ``range``, and ``required`` presence;
    defaults are substituted for omitted optional parameters).

    Unknown names are errors for a normal pipeline. With
    ``pipeline.passthrough_params`` enabled they are forwarded as-is, but
    only scalar values (``bool``/``int``/``float``/``str``) are accepted:
    a nested dict/list is a schema mistake and is reported instead of being
    silently serialized into the params-file.

    Args:
        pipeline: Validated pipeline spec (source of the parameter schema).
        params: Raw parameter values for this run.

    Returns:
        Normalized parameter dict with defaults filled in (declared names
        plus accepted passthrough names).

    Raises:
        ValueError: One or more problems found; the message lists all of them.

    """
    problems: list[str] = []
    declared = {p.name: p for p in pipeline.parameters}
    normalized: dict[str, Any] = {}

    for name, value in params.items():
        if name in declared:
            continue
        if not pipeline.passthrough_params:
            problems.append(f"unknown parameter '{name}'")
        elif not isinstance(value, (bool, int, float, str)):
            problems.append(
                f"parameter '{name}': passthrough values must be scalars "
                f"(bool/int/float/str), got {type(value).__name__}"
            )
        else:
            normalized[name] = value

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
    *,
    outdir: str | Path | None = None,
) -> Path:
    """Assemble the temporary YAML params-file handed to ``nextflow -params-file``.

    Content:

    * ``outdir`` — always present because nf-core pipelines require it. It
      defaults to the relative ``"results"`` (resolved by Nextflow against
      the run work dir, matching ``expected_outputs`` globs) and can be
      overridden with :paramref:`outdir` (or an ``outdir`` entry in
      ``params``/``inputs``);
    * validated parameters (defaults substituted) under ``maps_to or name``
      — the nf-core key when it differs from the loom-side name;
    * raw ``inputs`` paths, forwarded verbatim (the caller validates them
      with :func:`validate_inputs` before launching);
    * a ``reference`` block with the registry metadata when a reference is
      provided.

    Everything is serialized with ``yaml.safe_dump`` — values such as
    ``"; rm -rf /"`` remain plain YAML strings and can never reach a shell
    command line.

    Args:
        pipeline: Pipeline spec whose parameter schema validates ``params``.
        params: Raw parameter values (validated here; idempotent for
            already-normalized dicts).
        inputs: Input file paths, keyed by pipeline input name.
        reference: Reference entry, or ``None``.
        out_dir: Directory for the params-file (usually the run work dir);
            created if missing.
        outdir: Explicit Nextflow ``--outdir``; defaults to ``"results"``
            relative to the run work dir.

    Returns:
        Path to the written ``params.yaml``.

    Raises:
        ValueError: Parameter validation failed (see :func:`validate_params`).

    """
    normalized = validate_params(pipeline, params)
    declared = {p.name: p for p in pipeline.parameters}
    content: dict[str, Any] = {}
    for name, value in normalized.items():
        spec = declared.get(name)
        key = spec.maps_to if spec is not None and spec.maps_to else name
        content[key] = value
    # Inputs are paths supplied by the caller; a key that collides with a
    # validated parameter or with `outdir` would silently override it (and
    # defeat validation), so parameters win and the collision is logged.
    for key, value in inputs.items():
        if key in content:
            logger.warning(
                "input %r is ignored: a parameter with that name was already "
                "validated for this pipeline",
                key,
            )
            continue
        content[key] = value
    content["outdir"] = str(outdir) if outdir is not None else content.get("outdir", "results")
    if reference is not None and reference.params:
        # The registry entry declares data-plane files: launching without their
        # resolved paths would let the pipeline silently use its own reference.
        unresolved = sorted(set(reference.params) - set(inputs))
        if unresolved:
            raise ValueError(
                "reference data plane not resolved for this launch: nextflow "
                f"parameter(s) {', '.join(unresolved)} are declared by the registry "
                "entry but no path was supplied"
            )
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


#: Samplesheet columns that may hold paths (relative to the sheet).
_SAMPLESHEET_PATH_COLUMNS: tuple[str, ...] = ("fastq_1", "fastq_2", "bam", "fasta", "counts")


def _samplesheet_problems(key: str, path: Path) -> list[str]:
    """Validate one CSV/TSV samplesheet; content problems never raise."""
    delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle, delimiter=delimiter)
            fieldnames = list(reader.fieldnames or [])
            rows = list(reader)
    except (OSError, UnicodeError, csv.Error) as exc:
        return [f"samplesheet '{key}': cannot read {path}: {exc}"]

    problems: list[str] = []
    if "sample" not in fieldnames:
        problems.append(f"samplesheet '{key}': missing required 'sample' column")
    if not any(column in fieldnames for column in _SAMPLESHEET_PATH_COLUMNS):
        problems.append(
            f"samplesheet '{key}': missing a data column: at least one of "
            f"{', '.join(_SAMPLESHEET_PATH_COLUMNS)} must be present"
        )
    if problems:
        return problems

    seen: set[str] = set()
    paired: list[bool] = []
    for row_number, row in enumerate(rows, start=2):  # header is line 1
        sample = (row.get("sample") or "").strip()
        if not sample:
            problems.append(f"samplesheet '{key}': row {row_number}: empty sample id")
        elif sample in seen:
            problems.append(
                f"samplesheet '{key}': duplicate sample id '{sample}' at row {row_number}"
            )
        else:
            seen.add(sample)

        has_fastq_2 = bool((row.get("fastq_2") or "").strip()) if "fastq_2" in fieldnames else False
        paired.append(has_fastq_2)

        for column in _SAMPLESHEET_PATH_COLUMNS:
            raw = row.get(column)
            if raw is None:
                continue
            value = raw.strip()
            if not value:
                continue
            referenced = Path(value)
            if not referenced.is_absolute():
                referenced = path.parent / referenced
            if not referenced.exists():
                problems.append(
                    f"samplesheet '{key}': sample '{sample or '?'}': "
                    f"referenced path does not exist: {value}"
                )

    if any(paired) and not all(paired):
        problems.append(
            f"samplesheet '{key}': 'fastq_2' must be present for every row "
            "or for none (paired-end consistency)"
        )
    return problems


def validate_inputs(inputs: dict[str, str], *, base_dir: Path | None = None) -> list[str]:
    """Validate input paths and samplesheets before Nextflow is launched.

    Rules:

    * every value must be an existing file or directory (absolute, or
      relative to ``base_dir``);
    * a value ending in ``.csv``/``.tsv`` is parsed as a samplesheet:
      it needs a ``sample`` column and at least one of ``fastq_1``,
      ``fastq_2``, ``bam``, ``fasta``, ``counts``; sample ids must be unique;
      every referenced path must exist relative to the sheet's directory;
      and ``fastq_2`` must be filled on either all rows or none
      (paired-end consistency).

    Content problems are returned, never raised — the caller decides whether
    to fail the run.

    Args:
        inputs: Input values keyed by pipeline input name.
        base_dir: Directory to resolve relative paths against; ``None``
            resolves them against the process working directory.

    Returns:
        Human-readable problems; an empty list means valid.

    """
    problems: list[str] = []
    for key, value in inputs.items():
        if not isinstance(value, str) or not value:
            problems.append(f"input '{key}': path does not exist: {value}")
            continue
        path = Path(value)
        if not path.is_absolute() and base_dir is not None:
            path = Path(base_dir) / path
        if not (path.is_file() or path.is_dir()):
            problems.append(f"input '{key}': path does not exist: {value}")
            continue
        if path.suffix.lower() in (".csv", ".tsv") and path.is_file():
            problems.extend(_samplesheet_problems(key, path))
    return problems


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
    "validate_inputs",
    "validate_params",
]
