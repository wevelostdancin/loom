"""Gene identity: agreement, conflict, NEWENTRY, timeouts, no real network.

Every upstream response is a canned payload behind FakeFetch, and an autouse
fixture makes any attempt to open a real socket fail the test. That way a
regression which silently bypasses the injected fetch shows up as a failure
instead of a slow, flaky lookup.
"""

from __future__ import annotations

import json
import socket
import time
import urllib.request
from collections.abc import Callable

import pytest

from loom.agent.tools.base import ToolEffect, ToolRegistry
from loom.agent.tools.identity import GeneIdentityTools
from loom.agent.tools.research import CRITIC_ALLOWED, research_registry

RAPDB_LOCUS = "Os03g0815100"
OTHER_LOCUS = "Os03g1234567"

ENSEMBL_LOOKUP = json.dumps(
    {
        "id": RAPDB_LOCUS,
        "display_name": "SNAC1",
        "species": "oryza_sativa",
        "seq_region_name": "3",
        "object_type": "Gene",
        "biotype": "protein_coding",
    }
)
ENSEMBL_XREFS = json.dumps(
    [
        {"primary_id": "Q75HE5", "dbname": "Uniprot_gn", "display_id": "NAC002"},
        {"primary_id": "4334553", "dbname": "EntrezGene", "display_id": "LOC4334553"},
    ]
)


class FakeFetch:
    """Map a URL fragment to a canned payload; an unmatched URL fails the test."""

    def __init__(self, routes: dict[str, str | Exception | Callable[[str], str]]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    def __call__(self, url: str) -> str:
        self.calls.append(url)
        for fragment, payload in self.routes.items():
            if fragment not in url:
                continue
            if isinstance(payload, Exception):
                raise payload
            if callable(payload):
                return payload(url)
            return payload
        raise AssertionError(f"unexpected network request: {url}")


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail loudly if any code path reaches the network instead of FakeFetch."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("real network is forbidden in this test")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def make_tools(
    routes: dict[str, str | Exception | Callable[[str], str]],
    *,
    timeout_s: float = 1.0,
) -> tuple[GeneIdentityTools, FakeFetch]:
    fetch = FakeFetch(routes)
    return GeneIdentityTools(fetch=fetch, timeout_s=timeout_s), fetch


def rapdb_locus_page(
    symbols: str,
    *,
    locus: str = RAPDB_LOCUS,
    msu: str = "LOC_Os03g60080",
) -> str:
    return (
        "<html><body>"
        f"<h1>{locus}</h1>"
        "<table>"
        f"<tr><th>Gene Symbol(s):</th><td>{symbols}</td></tr>"
        "<tr><th>Gene Name(s):</th><td>NAC domain-containing protein 2</td></tr>"
        f"<tr><th>MSU ID:</th><td>{msu}</td></tr>"
        "</table></body></html>"
    )


def rapdb_search_page(locus: str) -> str:
    return (
        "<table><tr><td>"
        f'<a href="https://rapdb.dna.naro.go.jp/locus/?name={locus}">{locus}</a>'
        "</td></tr></table>"
    )


def uniprot_payload(
    *,
    accession: str = "Q75HE5",
    gene: str = "NAC002",
    loci: tuple[str, ...] = (RAPDB_LOCUS, "LOC_Os03g60080"),
    synonyms: tuple[str, ...] = ("NAC19", "SNAC1"),
    short: str = "ONAC002",
) -> str:
    return json.dumps(
        {
            "results": [
                {
                    "primaryAccession": accession,
                    "genes": [
                        {
                            "geneName": {"value": gene},
                            "synonyms": [{"value": item} for item in synonyms],
                            "orderedLocusNames": [{"value": item} for item in loci],
                        }
                    ],
                    "proteinDescription": {"recommendedName": {"shortNames": [{"value": short}]}},
                    "uniProtKBCrossReferences": [
                        {
                            "database": "EnsemblPlants",
                            "properties": [{"key": "GeneId", "value": loci[0]}],
                        }
                    ],
                }
            ]
        }
    )


def ncbi_search(ids: list[str]) -> str:
    return json.dumps({"esearchresult": {"idlist": ids}})


def ncbi_summary(
    *,
    uid: str = "4334553",
    name: str = "LOC4334553",
    description: str = "NAC domain-containing protein 2-like",
    aliases: str = "NAC19, snac1",
    designations: str = "NAC domain-containing protein 2-like|Os03g0815100",
) -> str:
    return json.dumps(
        {
            "result": {
                "uids": [uid],
                uid: {
                    "uid": uid,
                    "name": name,
                    "description": description,
                    "otheraliases": aliases,
                    "otherdesignations": designations,
                    "chromosome": "3",
                    "genomicinfo": [{"chrloc": "3"}],
                },
            }
        }
    )


def newentry_summary(uid: str = "3974662") -> str:
    return json.dumps(
        {
            "result": {
                "uids": [uid],
                uid: {
                    "uid": uid,
                    "name": "NEWENTRY",
                    "description": (
                        "Record to support submission of GeneRIFs for a gene not in Gene "
                        "(Asian cultivated rice; red rice; rice)."
                    ),
                },
            }
        }
    )


def agreement_routes() -> dict[str, str]:
    return {
        "rapdb.dna.naro.go.jp/locus/?name=Os03g0815100": rapdb_locus_page(
            "ONAC2, OsNAC19, SNAC1, OsNAC9, ONAC002"
        ),
        "rest.uniprot.org/uniprotkb/search": uniprot_payload(),
        "esearch.fcgi": ncbi_search(["4334553"]),
        "esummary.fcgi": ncbi_summary(),
        "rest.ensembl.org/lookup/id/Os03g0815100": ENSEMBL_LOOKUP,
        "rest.ensembl.org/xrefs/id/Os03g0815100": ENSEMBL_XREFS,
    }


# -- agreement ----------------------------------------------------------------


def test_sources_agreeing_on_one_locus_are_resolved_with_provenance() -> None:
    tools, fetch = make_tools(agreement_routes())

    result = tools.run({"symbol": "OsNAC9", "locus": RAPDB_LOCUS})

    assert result.ok is True
    assert result.data["status"] == "resolved"
    assert result.data["locus"] == RAPDB_LOCUS
    assert "OsNAC9" in result.data["symbols"]
    assert "ONAC002" in result.data["symbols"]
    assert {item["source"] for item in result.data["provenance"]} == {
        "rapdb",
        "uniprot",
        "ncbi",
        "ensembl",
    }
    assert "source | symbol(s) | locus | uniprot | url" in result.output
    assert "Q75HE5" in result.output
    assert "вердикт: локус Os03g0815100 подтверждён" in result.output
    # One line per answering source, plus header and verdict.
    assert result.output.count("\n") >= 5
    assert fetch.calls, "the tool must actually ask its sources"


# -- conflict -----------------------------------------------------------------


def test_two_sources_on_different_loci_are_an_explicit_conflict() -> None:
    routes = {
        "rapdb.dna.naro.go.jp/search/?q=OsNAC9": rapdb_search_page(RAPDB_LOCUS),
        "rapdb.dna.naro.go.jp/locus/?name=Os03g0815100": rapdb_locus_page("OsNAC9, SNAC1"),
        "rest.uniprot.org/uniprotkb/search": uniprot_payload(
            accession="Q000000",
            gene="OsNAC9",
            loci=(OTHER_LOCUS,),
            synonyms=(),
            short="OsNAC9",
        ),
        "esearch.fcgi": ncbi_search([]),
        "rest.ensembl.org/xrefs/symbol/oryza_sativa/OsNAC9": "[]",
    }
    tools, _ = make_tools(routes)

    result = tools.run({"symbol": "OsNAC9"})

    assert result.ok is True
    assert result.data["status"] == "conflict"
    assert result.observation.startswith("⚠ КОНФЛИКТ ИДЕНТИЧНОСТИ")
    assert RAPDB_LOCUS in result.output
    assert OTHER_LOCUS in result.output
    assert "вердикт: ни один локус не выбран" in result.output
    assert "locus" not in result.data
    assert {claim["source"] for claim in result.data["claims"]} == {"rapdb", "uniprot"}


# -- NEWENTRY -----------------------------------------------------------------


def test_newentry_placeholder_is_dropped_and_named() -> None:
    routes = {
        "rapdb.dna.naro.go.jp/search/?q=OsNAC9": rapdb_search_page(RAPDB_LOCUS),
        "rapdb.dna.naro.go.jp/locus/?name=Os03g0815100": rapdb_locus_page("OsNAC9, SNAC1"),
        "rest.uniprot.org/uniprotkb/search": json.dumps({"results": []}),
        "esearch.fcgi": ncbi_search(["3974662"]),
        "esummary.fcgi": newentry_summary(),
        "rest.ensembl.org/xrefs/symbol/oryza_sativa/OsNAC9": "[]",
    }
    tools, _ = make_tools(routes)

    result = tools.run({"symbol": "OsNAC9"})

    assert result.ok is True
    assert result.data["status"] == "resolved"
    assert "NEWENTRY" in result.output
    assert "это не запись гена" in result.output
    # The placeholder is not a claim: only RAP-DB backs the resolved locus.
    assert {item["source"] for item in result.data["provenance"]} == {"rapdb"}
    ncbi = next(item for item in result.data["sources"] if item["source"] == "ncbi")
    assert "NEWENTRY" in ncbi["note"]
    assert ncbi["claims"] == 0


# -- partial failure ----------------------------------------------------------


def test_a_timing_out_or_raising_source_does_not_sink_the_others() -> None:
    def slow(url: str) -> str:
        time.sleep(0.5)
        return rapdb_locus_page("OsNAC9")

    routes: dict[str, str | Exception | Callable[[str], str]] = {
        "rapdb.dna.naro.go.jp/locus": slow,
        "rest.uniprot.org": RuntimeError("DNS lookup failed"),
        "esearch.fcgi": ncbi_search([]),
        "rest.ensembl.org/lookup/id/Os03g0815100": ENSEMBL_LOOKUP,
        "rest.ensembl.org/xrefs/id/Os03g0815100": ENSEMBL_XREFS,
    }
    tools, _ = make_tools(routes, timeout_s=0.05)

    result = tools.run({"locus": RAPDB_LOCUS})

    assert result.ok is True
    assert result.data["status"] == "resolved"
    assert result.data["locus"] == RAPDB_LOCUS
    assert {item["source"] for item in result.data["provenance"]} == {"ensembl"}
    assert "rapdb: ошибка" in result.output
    assert "не ответил" in result.output
    assert "uniprot: ошибка" in result.output
    assert "DNS lookup failed" in result.output


# -- validation and nothing-found ---------------------------------------------


def test_neither_symbol_nor_locus_is_a_validation_error() -> None:
    tools, fetch = make_tools({})

    result = tools.run({})

    assert result.ok is False
    assert result.error_code == "invalid_arguments"
    assert fetch.calls == []


def test_nothing_resolved_reports_every_source_tried() -> None:
    routes = {
        "rapdb.dna.naro.go.jp/search/?q=NOPE": "<html><body>0 hits</body></html>",
        "rest.uniprot.org/uniprotkb/search": json.dumps({"results": []}),
        "esearch.fcgi": ncbi_search([]),
        "rest.ensembl.org/xrefs/symbol/oryza_sativa/NOPE": "[]",
    }
    tools, _ = make_tools(routes)

    result = tools.run({"symbol": "NOPE"})

    assert result.ok is False
    assert result.error_code == "not_found"
    assert result.data["status"] == "not_found"
    for source in ("rapdb", "uniprot", "ncbi", "ensembl"):
        assert source in (result.error or "")
    assert "локус не установлен" in (result.error or "")


# -- registration -------------------------------------------------------------


def test_registered_as_a_read_only_network_tool_delegated_to_research() -> None:
    tools, _ = make_tools({})
    registry = ToolRegistry()
    tools.register(registry)

    spec = registry.get("gene_identity")
    assert spec.effect is ToolEffect.NETWORK
    assert spec.parallel_safe is True
    assert "gene_identity" in CRITIC_ALLOWED
    child = research_registry(registry)
    assert "gene_identity" in child.all()
