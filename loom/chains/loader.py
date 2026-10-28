"""Load a chain definition from YAML (docs/pilot.md, section 5)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import yaml

from loom.explore.models import ChainSpec

__all__ = ["load_chain"]


def load_chain(source: str | Path | Mapping[str, object]) -> ChainSpec:
    """Parse and validate a chain from YAML text/path or an already-loaded mapping."""
    if isinstance(source, Mapping):
        payload = dict(source)
    else:
        path = Path(source)
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("chain definition must be a mapping")
    return ChainSpec.model_validate(payload)
