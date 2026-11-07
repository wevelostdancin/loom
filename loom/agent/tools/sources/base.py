"""The BioSource protocol: what every database or article source provides (§3.1).

One source is one module: a name and two read-only calls. search answers a
question, fetch returns one record by its identifier. The registry and the
papers tool know nothing about specific databases.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from loom.agent.tools.base import ToolResult

__all__ = ["BioSource", "MethodSource"]


class BioSource(Protocol):
    """One public bio database or article source."""

    name: str

    def search(self, query: str, limit: int) -> ToolResult:
        """Look records up by the source's query form."""
        ...

    def fetch(self, identifier: str) -> ToolResult:
        """Return one record by its identifier (DOI, accession, PDB id...)."""
        ...


@dataclass
class MethodSource:
    """Thin BioSource adapter over a pair of existing tool methods."""

    name: str
    on_search: Callable[[str, int], ToolResult]
    on_fetch: Callable[[str], ToolResult]

    def search(self, query: str, limit: int) -> ToolResult:
        return self.on_search(query, limit)

    def fetch(self, identifier: str) -> ToolResult:
        return self.on_fetch(identifier)
