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

__all__ = ["resolve_reference"]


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
