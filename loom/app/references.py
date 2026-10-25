"""Reference resolution against references/registry.yaml (§6.5, T14).

Extracted from [loom/server/runner_service.py](loom/server/runner_service.py):
resolution depends only on [loom/registry/references.py](loom/registry/references.py)
and the config, so it belongs to the application layer (the CLI uses it too).
"""

from __future__ import annotations

from pathlib import Path

from loom.core.config import LoomConfig
from loom.registry.loader import AnalysisSpec
from loom.registry.references import ReferenceEntry, find_reference, load_references
from loom.registry.references import resolve_reference as resolve_reference_data

__all__ = ["resolve_reference", "resolve_reference_inputs"]


def resolve_reference(config: LoomConfig, analysis: AnalysisSpec) -> ReferenceEntry | None:
    """Resolve the analysis reference against references/registry.yaml (§6.5).

    Args:
        config: Loom configuration (references path).
        analysis: Validated analysis.yaml.

    Returns:
        The matching reference entry, or ``None`` when the analysis has none.

    Raises:
        ValueError: The 4-key reference is not in the registry.

    """
    if analysis.reference is None:
        return None
    # references_path may point at the registry file or its directory.
    path = Path(config.references_path)
    if path.is_dir():
        path = path / "registry.yaml"
    references = load_references(path)
    entry = find_reference(references, analysis.reference)
    if entry is None:
        raise ValueError(
            f"reference {analysis.reference.organism}/{analysis.reference.assembly} "
            f"not found in {config.references_path}"
        )
    return entry


def resolve_reference_inputs(config: LoomConfig, entry: ReferenceEntry | None) -> dict[str, str]:
    """Verified on-disk paths for the entry's declared Nextflow params (6.5).

    The registry carries two layers per entry: the metadata block (organism,
    assembly, source, source_release, sha256) and an optional data plane
    (params: {fasta: genome.fa}). :func:`resolve_reference` only resolves the
    metadata; this function locates the actual data, verifies it against the
    pinned sha256 and maps every declared Nextflow parameter to an absolute path.

    Args:
        config: Loom configuration (reference cache directory).
        entry: Reference registry entry, or None.

    Returns:
        {nextflow_param: absolute_path}; empty when the entry declares no
        params (metadata-only stub entries).

    Raises:
        ValueError: The entry declares params but the data cannot be located
            or its checksum does not match. A run must never claim a reference
            it did not actually use.

    """
    if entry is None or not entry.params:
        return {}
    resolved = resolve_reference_data(entry, config.reference_cache_dir)
    return dict(resolved.params)
