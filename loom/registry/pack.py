"""Organism pack metadata: reference, ranges and test data (docs/pilot.md D3)."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = ["OrganismPack", "load_pack"]


class OrganismPack(BaseModel):
    """A curated organism: pinned reference hashes, ranges and defaults."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    id: str
    organism: str
    assembly: str
    source: str
    source_release: str
    urls: dict[str, str]
    sha256: dict[str, str] | None = None
    params: dict[str, str] = Field(default_factory=dict)
    ranges: dict[str, tuple[float, float]] = Field(default_factory=dict)
    test_data: dict[str, str] = Field(default_factory=dict)

    @field_validator("sha256")
    @classmethod
    def _hashes_are_sha256(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return value
        for key, digest in value.items():
            lowered = digest.lower()
            if len(lowered) != 64 or any(char not in "0123456789abcdef" for char in lowered):
                raise ValueError(f"{key}: sha256 must be 64 lowercase hex characters")
            value[key] = lowered
        return value

    @property
    def pinned(self) -> bool:
        """A pack is curated only when every declared URL has a hash."""
        return bool(self.sha256) and set(self.urls) <= set(self.sha256 or {})


def load_pack(path: str | Path) -> OrganismPack:
    """Load a pack YAML and validate it."""
    payload = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("organism pack must be a mapping")
    return OrganismPack.model_validate(payload)
