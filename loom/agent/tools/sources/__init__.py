"""Bio sources: the BioSource protocol, the registry and the papers tool (§3.1).

A new source is one module with a name plus search/fetch, registered on the
session's SourceRegistry; the papers tool dispatches to it without changes to
the network layer.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.agent.tools.sources.base import BioSource, MethodSource
from loom.agent.tools.sources.biorxiv import BioRxivSource
from loom.agent.tools.sources.registry import SourceRegistry

if TYPE_CHECKING:
    from loom.agent.tools.network import NetworkTools

__all__ = [
    "BioRxivSource",
    "BioSource",
    "MethodSource",
    "PapersArgs",
    "PapersTool",
    "SourceRegistry",
    "register_source_tools",
]


class PapersArgs(ToolArgs):
    source: str
    query: str | None = None
    identifier: str | None = None
    limit: int = 10


class PapersTool:
    """papers(source, query|identifier): search or fetch through the registry."""

    def __init__(self, sources: SourceRegistry) -> None:
        self._sources = sources

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="papers",
                description=(
                    "Scientific records from a registered bio source (biorxiv, literature, "
                    "ncbi, uniprot, pdb, kegg...): pass query to search the source or "
                    "identifier (DOI, accession) to fetch one record."
                ),
                effect=ToolEffect.READ,
                args_model=PapersArgs,
                run=self.run,
                parallel_safe=True,
            )
        )

    def run(self, args: Mapping[str, Any]) -> ToolResult:
        name = str(args.get("source") or "").strip()
        try:
            source = self._sources.get(name)
        except KeyError as exc:
            return ToolResult(ok=False, error=f"papers: {exc.args[0]}")
        query = args.get("query")
        identifier = args.get("identifier")
        if (query is None) == (identifier is None):
            return ToolResult(
                ok=False,
                error="papers: provide exactly one of query (search) or identifier (fetch)",
            )
        limit = max(1, min(int(args.get("limit") or 10), 50))
        try:
            if identifier is not None:
                result = source.fetch(str(identifier))
            else:
                result = source.search(str(query), limit)
        except Exception as exc:  # a source bug is a result, never a crash
            return ToolResult(ok=False, error=f"papers {name}: {exc}")
        return result


def register_source_tools(registry: ToolRegistry, network: NetworkTools) -> SourceRegistry:
    """Register the papers tool over network's sources (new sources ride along)."""
    sources = network.sources
    PapersTool(sources).register(registry)
    return sources
