"""Bio sources: the BioSource registry, bioRxiv fixtures, papers dispatch (§3.1).

The transport is faked exactly like test_agent_network_tools.py: URL fragments
map to fixtures and every request is recorded, so nothing touches the network.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from loom.agent.tools.base import ToolRegistry, ToolResult
from loom.agent.tools.network import NetworkTools
from loom.agent.tools.sources.biorxiv import BioRxivSource
from loom.agent.tools.sources.registry import SourceRegistry


class FakeTransport:
    """Map URL fragments to fixtures; record every request (no network)."""

    def __init__(self, routes: dict[str, bytes]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, str, bytes | None]] = []

    def request(
        self,
        url: str,
        *,
        method: str = "GET",
        body: bytes | None = None,
        content_type: str = "",
    ) -> bytes:
        self.calls.append((method, url, body))
        for fragment, payload in self.routes.items():
            if fragment in url:
                return payload
        raise RuntimeError(f"no fixture for {url}")


def make_tools(tmp_path: Path, routes: dict[str, bytes]) -> tuple[NetworkTools, FakeTransport]:
    transport = FakeTransport(routes)
    tools = NetworkTools(
        transport=transport,
        cache_dir=tmp_path / "cache",
        workspace=tmp_path / "workspace",
        min_interval_s=0,
    )
    return tools, transport


def details(*records: dict[str, Any]) -> bytes:
    """A minimal api.biorxiv.org /details response."""
    return json.dumps({"messages": [{"total": len(records)}], "collection": list(records)}).encode(
        "utf-8"
    )


class DummySource:
    """A source as one module defines it: a name plus search and fetch."""

    name = "dummy"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def search(self, query: str, limit: int) -> ToolResult:
        self.calls.append(("search", query))
        return ToolResult(ok=True, output=f"dummy search {query} limit={limit}")

    def fetch(self, identifier: str) -> ToolResult:
        self.calls.append(("fetch", identifier))
        return ToolResult(ok=True, output=f"dummy fetch {identifier}")


# -- biorxiv on fixtures -----------------------------------------------------


def _fenced_body(output: str) -> str:
    """The text between the source markers of one tool output."""
    return output[output.index("\n") + 1 : output.rindex("[[/source]]")].rstrip("\n")


def test_biorxiv_search_fetches_an_interval_and_trims_to_the_limit(
    tmp_path: Path,
) -> None:
    tools, transport = make_tools(
        tmp_path,
        {
            "api.biorxiv.org": details(
                {"doi": "10.1101/a", "title": "Paper A"},
                {"doi": "10.1101/b", "title": "Paper B"},
            )
        },
    )
    result = BioRxivSource(tools).search("10d", 1)

    assert result.ok
    # Manuscript metadata is external text: it is fenced as source data (§12.1).
    assert result.output.startswith("[[source: biorxiv ")
    records = json.loads(_fenced_body(result.output))
    assert [record["doi"] for record in records] == ["10.1101/a"]
    assert transport.calls[0][1] == "https://api.biorxiv.org/details/biorxiv/10d/0/json"
    assert result.data["source"] == "biorxiv"


def test_biorxiv_fetch_by_doi_uses_the_single_manuscript_endpoint(
    tmp_path: Path,
) -> None:
    tools, transport = make_tools(
        tmp_path, {"api.biorxiv.org": details({"doi": "10.1101/2020.01.01.12345"})}
    )
    result = BioRxivSource(tools).fetch("10.1101/2020.01.01.12345")

    assert result.ok
    assert result.output.startswith("[[source: biorxiv fetch 10.1101/2020.01.01.12345]]")
    assert json.loads(_fenced_body(result.output))[0]["doi"] == "10.1101/2020.01.01.12345"
    assert (
        transport.calls[0][1]
        == "https://api.biorxiv.org/details/biorxiv/10.1101/2020.01.01.12345/na/json"
    )


def test_biorxiv_search_explains_the_query_forms_it_accepts(tmp_path: Path) -> None:
    tools, _ = make_tools(tmp_path, {})
    source = BioRxivSource(tools)

    keyword = source.search("CRISPR rice", 5)
    bad_doi = source.fetch("not-a-doi")

    assert not keyword.ok
    assert "keyword" in (keyword.error or "")
    assert "10.1101" in (keyword.error or "")
    assert not bad_doi.ok
    assert "DOI" in (bad_doi.error or "")


# -- the registry ------------------------------------------------------------


def test_registry_registers_gets_and_lists_sources() -> None:
    registry = SourceRegistry()
    dummy = DummySource()

    registry.register(dummy)

    assert registry.get("dummy") is dummy
    assert registry.names() == ("dummy",)
    with pytest.raises(KeyError) as raised:
        registry.get("nope")
    assert "dummy" in str(raised.value)


def test_the_default_sources_include_biorxiv_and_the_network_adapters(
    tmp_path: Path,
) -> None:
    tools, _ = make_tools(tmp_path, {})

    assert set(tools.sources.names()) >= {
        "biorxiv",
        "ncbi",
        "uniprot",
        "ensembl",
        "pdb",
        "kegg",
        "literature",
    }


# -- the papers tool ---------------------------------------------------------


def _papers(tmp_path: Path, routes: dict[str, bytes] | None = None) -> Any:
    tools, transport = make_tools(tmp_path, routes or {})
    registry = ToolRegistry()
    tools.register(registry)
    return registry.get("papers"), tools, transport


def test_papers_searches_and_fetches_through_the_registry(tmp_path: Path) -> None:
    papers, tools, _ = _papers(tmp_path)
    dummy = DummySource()
    tools.sources.register(dummy)

    search = papers.run({"source": "dummy", "query": "hello", "identifier": None, "limit": 3})
    fetch = papers.run({"source": "dummy", "query": None, "identifier": "x1", "limit": 3})

    assert search.ok and search.output == "dummy search hello limit=3"
    assert fetch.ok and fetch.output == "dummy fetch x1"
    assert dummy.calls == [("search", "hello"), ("fetch", "x1")]


def test_papers_with_an_unknown_source_lists_the_known_names(tmp_path: Path) -> None:
    papers, _, _ = _papers(tmp_path)

    result = papers.run({"source": "genome", "query": "x", "identifier": None, "limit": 5})

    assert not result.ok
    error = result.error or ""
    assert "genome" in error
    assert "biorxiv" in error and "uniprot" in error


def test_papers_needs_exactly_one_of_query_and_identifier(tmp_path: Path) -> None:
    papers, _, _ = _papers(tmp_path)

    both = papers.run({"source": "biorxiv", "query": "q", "identifier": "i", "limit": 5})
    neither = papers.run({"source": "biorxiv", "query": None, "identifier": None, "limit": 5})

    assert not both.ok and "exactly one" in (both.error or "")
    assert not neither.ok and "exactly one" in (neither.error or "")


def test_database_sources_are_thin_adapters_over_network_tools(tmp_path: Path) -> None:
    papers, _, transport = _papers(tmp_path, {"rest.uniprot.org": b"{}"})

    result = papers.run({"source": "uniprot", "query": "kinase", "identifier": None, "limit": 2})

    assert result.ok
    method, url, _ = transport.calls[0]
    assert method == "GET" and "rest.uniprot.org/uniprotkb/search" in url
    assert "query=kinase" in url


def test_papers_is_a_read_only_parallel_safe_tool(tmp_path: Path) -> None:
    papers, _, _ = _papers(tmp_path)

    assert papers.effect.value == "read"
    assert papers.parallel_safe is True
