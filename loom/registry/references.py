"""Reference registry: model and loader for references/registry.yaml (§6.5).

A reference (genome assembly + annotation) is identified by 4 keys:
``(organism, assembly, source, source_release)`` — the same keys an
``analysis.yaml`` uses to point at a reference. The registry itself is a
flat YAML list maintained by the domain expert.

``sha256`` is the checksum of the reference file in MinIO. Until the domain
expert fills it in, the literal string ``"PLACEHOLDER"`` is accepted with an
explicit ``UserWarning`` at load time, so a stub registry is usable but never
silently mistaken for a verified one.
"""

from __future__ import annotations

import re
import warnings
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, field_validator

from loom.registry.loader import ReferenceKey

#: Literal marker accepted instead of a real sha256 (stub entries).
PLACEHOLDER_SHA256 = "PLACEHOLDER"

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class ReferenceEntry(BaseModel):
    """Single entry of references/registry.yaml (§6.5)."""

    model_config = ConfigDict(extra="forbid")

    organism: str
    assembly: str
    source: str
    source_release: str
    source_date: str | None = None
    sha256: str
    annotation_quality: Literal["high", "medium", "low"]

    @field_validator("sha256")
    @classmethod
    def _validate_sha256(cls, value: str) -> str:
        if value == PLACEHOLDER_SHA256:
            warnings.warn(
                "reference sha256 is a PLACEHOLDER — must be filled by domain expert",
                UserWarning,
                stacklevel=2,
            )
            return value
        if not _SHA256_RE.match(value):
            raise ValueError(
                f"sha256 must be 64 hex characters or the literal "
                f"'{PLACEHOLDER_SHA256}', got: {value!r}"
            )
        return value

    @property
    def key(self) -> ReferenceKey:
        """4-key identity reused from loader.py (no duplicate model)."""
        return ReferenceKey(
            organism=self.organism,
            assembly=self.assembly,
            source=self.source,
            source_release=self.source_release,
        )


def load_references(path: str | Path) -> list[ReferenceEntry]:
    """Load and validate references/registry.yaml.

    Args:
        path: Path to the registry YAML file (a top-level list of entries).

    Returns:
        Validated reference entries, in file order.

    Raises:
        ValueError: File is not a YAML list, an entry fails validation,
            or two entries share the same 4-key identity.

    """
    file_path = Path(path)
    data = yaml.safe_load(file_path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"{file_path}: expected a YAML list at the top level")  # noqa: TRY004 - validating external YAML data, not a type error

    entries = [ReferenceEntry.model_validate(item) for item in data]

    seen: set[tuple[str, str, str, str]] = set()
    for entry in entries:
        identity = (
            entry.organism,
            entry.assembly,
            entry.source,
            entry.source_release,
        )
        if identity in seen:
            raise ValueError(f"{file_path}: duplicate reference 4-key {identity}")
        seen.add(identity)

    return entries


def find_reference(
    references: Sequence[ReferenceEntry], key: ReferenceKey
) -> ReferenceEntry | None:
    """Find a reference by its 4-key identity; ``None`` if absent."""
    for entry in references:
        if entry.key == key:
            return entry
    return None


__all__ = [
    "PLACEHOLDER_SHA256",
    "ReferenceEntry",
    "find_reference",
    "load_references",
]
