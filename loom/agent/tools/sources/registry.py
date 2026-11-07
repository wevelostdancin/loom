"""The source registry: the bio sources one agent run may query, keyed by name."""

from __future__ import annotations

from loom.agent.tools.sources.base import BioSource

__all__ = ["SourceRegistry"]


class SourceRegistry:
    """Dict-backed registry; a new source is one register() call (§3.1)."""

    def __init__(self) -> None:
        self._sources: dict[str, BioSource] = {}

    def register(self, source: BioSource) -> None:
        if not source.name:
            raise ValueError("a bio source needs a name")
        if source.name in self._sources:
            raise ValueError(f"source {source.name!r} is already registered")
        self._sources[source.name] = source

    def get(self, name: str) -> BioSource:
        try:
            return self._sources[name]
        except KeyError:
            known = ", ".join(self.names()) or "none"
            raise KeyError(f"unknown source {name!r}: known sources: {known}") from None

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._sources))
