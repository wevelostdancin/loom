"""Bio data sources and enrichment: parsing, SSRF floor, budget, no real network.

Every upstream response is a fixture behind FakeTransport, and an autouse
fixture makes any attempt to open a real socket fail the test. That way a
regression which silently bypasses the injected transport shows up as a
failure instead of a slow, flaky network test.
"""

from __future__ import annotations

import hashlib
import io
import json
import socket
import urllib.request
import zipfile
from pathlib import Path

import pytest

from loom.agent.policy import DiskBudget
from loom.agent.tools.base import ToolRegistry
from loom.agent.tools.biobases import BioBasesTools
from loom.agent.tools.network import NetworkTools


class FakeTransport:
    """Map a URL fragment to fixture bytes; an unmatched URL fails the test."""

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
        raise AssertionError(f"unexpected network request: {method} {url}")


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail loudly if any code path reaches the network instead of FakeTransport."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("real network is forbidden in this test")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def make_network(
    tmp_path: Path,
    routes: dict[str, bytes],
    *,
    disk_budget: DiskBudget | None = None,
) -> tuple[NetworkTools, FakeTransport]:
    transport = FakeTransport(routes)
    network = NetworkTools(
        transport=transport,
        cache_dir=tmp_path / "cache",
        workspace=tmp_path / "workspace",
        min_interval_s=0,
        disk_budget=disk_budget,
    )
    return network, transport


def make_tools(
    tmp_path: Path,
    routes: dict[str, bytes],
    *,
    disk_budget: DiskBudget | None = None,
) -> tuple[BioBasesTools, FakeTransport]:
    network, transport = make_network(tmp_path, routes, disk_budget=disk_budget)
    return BioBasesTools(network=network), transport


def _zip(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


# -- GEO / SRA / ENA parsing --------------------------------------------------

GEO_SEARCH = b'{"esearchresult":{"idlist":["200123456"]}}'
GEO_SUMMARY = json.dumps(
    {
        "result": {
            "uids": ["200123456"],
            "200123456": {
                "title": "Rice drought response",
                "summary": "Transcriptomes of rice leaves under drought.",
                "taxon": "Oryza sativa",
                "n_samples": 12,
                "gpl": "GPL2025",
                "samples": [
                    {"accession": "GSM1", "title": "leaf control", "source_name": "leaf"},
                    {"accession": "GSM2", "title": "leaf drought", "source_name": "leaf"},
                ],
            },
        }
    }
).encode()

SRA_SEARCH = b'{"esearchresult":{"idlist":["12345"]}}'
SRA_RUNINFO = (
    b"Run,ReleaseDate,spots,bases,Experiment,Sample,ScientificName,LibraryStrategy\n"
    b"SRR1,2020-01-01,1000,150000,SRX1,SRS1,Oryza sativa,RNA-Seq\n"
    b"SRR2,2020-01-02,2000,300000,SRX2,SRS2,Oryza sativa,RNA-Seq\n"
)

ENA_TSV = (
    b"run_accession\tfastq_ftp\tfastq_bytes\tread_count\n"
    b"ERR1\tftp.sra.ebi.ac.uk/vol1/a_1.fastq.gz;ftp.sra.ebi.ac.uk/vol1/a_2.fastq.gz"
    b"\t100;120\t50\n"
)


def test_geo_series_parses_the_esummary(tmp_path: Path) -> None:
    tools, transport = make_tools(
        tmp_path, {"esearch.fcgi": GEO_SEARCH, "esummary.fcgi": GEO_SUMMARY}
    )

    result = tools.data_sources({"action": "geo_series", "accession": "gse12345", "limit": 5})

    assert result.ok, result.error
    assert result.data["n_samples"] == 12
    assert result.data["platform"] == "GPL2025"
    assert result.data["organism"] == "Oryza sativa"
    assert [sample["title"] for sample in result.data["samples"]] == [
        "leaf control",
        "leaf drought",
    ]
    assert result.data["series_matrix_url"].endswith("GSE12345_series_matrix.txt.gz")
    assert "GSE12nnn/GSE12345" in result.data["series_matrix_url"]
    assert result.output.startswith("[[source: geo GSE12345]]")
    assert "Rice drought response" in result.output
    assert "db=gds" in transport.calls[0][1]
    assert "GSE12345" in transport.calls[0][1]


def test_geo_series_needs_a_gse_accession(tmp_path: Path) -> None:
    tools, _ = make_tools(tmp_path, {})

    result = tools.data_sources({"action": "geo_series", "accession": "SRP1"})

    assert not result.ok
    assert result.error_code == "invalid_accession"


def test_sra_runs_parses_the_runinfo_csv(tmp_path: Path) -> None:
    tools, transport = make_tools(
        tmp_path, {"esearch.fcgi": SRA_SEARCH, "efetch.fcgi": SRA_RUNINFO}
    )

    result = tools.data_sources({"action": "sra_runs", "accession": "SRP1", "limit": 2})

    assert result.ok, result.error
    assert result.data["count"] == 2
    first = result.data["runs"][0]
    assert first["run"] == "SRR1"
    assert first["experiment"] == "SRX1"
    assert first["sample"] == "SRS1"
    assert first["spots"] == "1000"
    assert first["bases"] == "150000"
    assert "rettype=runinfo" in transport.calls[1][1]
    assert "SRR1 experiment=SRX1" in result.output


def test_ena_fastq_returns_https_and_ftp_links(tmp_path: Path) -> None:
    tools, transport = make_tools(tmp_path, {"ena/portal": ENA_TSV})

    result = tools.data_sources({"action": "ena_fastq", "accession": "PRJNA1", "limit": 10})

    assert result.ok, result.error
    assert result.data["count"] == 2
    first = result.data["files"][0]
    assert first["run"] == "ERR1"
    assert first["https"] == "https://ftp.sra.ebi.ac.uk/vol1/a_1.fastq.gz"
    assert first["ftp"] == "ftp://ftp.sra.ebi.ac.uk/vol1/a_1.fastq.gz"
    assert first["bytes"] == "100"
    assert first["read_count"] == "50"
    assert "result=read_run" in transport.calls[0][1]


# -- bounded downloads --------------------------------------------------------


def test_download_writes_files_with_sha256(tmp_path: Path) -> None:
    tools, _ = make_tools(tmp_path, {"example.org/data": b"ACGT"})

    result = tools.data_sources(
        {
            "action": "download",
            "urls": ["https://example.org/data"],
            "dest": "raw",
            "max_mb": 1,
        }
    )

    assert result.ok, result.error
    target = tmp_path / "workspace" / "raw" / "data"
    assert target.read_bytes() == b"ACGT"
    assert result.data["files"][0]["sha256"] == hashlib.sha256(b"ACGT").hexdigest()
    assert result.artifacts == ("raw/data",)


def test_download_refuses_a_private_target(tmp_path: Path) -> None:
    tools, transport = make_tools(tmp_path, {})

    result = tools.data_sources(
        {"action": "download", "urls": ["http://127.0.0.1/secret"], "dest": "raw"}
    )

    assert not result.ok
    assert result.error_code == "unsafe_url"
    assert "private" in (result.error or "") or "loopback" in (result.error or "")
    assert transport.calls == []
    assert not (tmp_path / "workspace" / "raw").exists()


def test_download_refuses_a_file_over_the_size_cap(tmp_path: Path) -> None:
    tools, _ = make_tools(tmp_path, {"example.org/big": b"x" * (2 * 1024 * 1024)})

    result = tools.data_sources(
        {
            "action": "download",
            "urls": ["https://example.org/big"],
            "dest": "raw",
            "max_mb": 1,
        }
    )

    assert not result.ok
    assert result.error_code == "too_large"
    assert not (tmp_path / "workspace" / "raw" / "big").exists()


def test_download_refuses_a_file_over_the_session_budget(tmp_path: Path) -> None:
    budget = DiskBudget(download_limit_mb=1)
    tools, _ = make_tools(
        tmp_path, {"example.org/big": b"x" * (2 * 1024 * 1024)}, disk_budget=budget
    )

    result = tools.data_sources(
        {"action": "download", "urls": ["https://example.org/big"], "dest": "raw"}
    )

    assert not result.ok
    assert result.error_code == "disk_budget"
    assert budget.download_bytes == 0
    assert not (tmp_path / "workspace" / "raw" / "big").exists()


# -- enrichment ---------------------------------------------------------------

ENRICHR_ADD = b'{"userListId": 42, "summary": {}}'
ENRICHR_TERMS = json.dumps(
    {
        "KEGG_2021_Human": [
            [1, "Drought response", 1e-6, 0.5, 12.0, ["TP53", "DREB1"], 1e-5, 1e-6, 1e-5],
            [2, "Hormone signal transduction", 2e-4, 0.3, 4.0, ["PYL1"], 3e-4, 2e-4, 3e-4],
        ]
    }
).encode()
STRING_JSON = json.dumps(
    [
        {"preferredName_A": "TP53", "preferredName_B": "MDM2", "score": 0.99},
        {"preferredName_A": "TP53", "preferredName_B": "BAX", "score": 0.87},
    ]
).encode()


def test_enrichr_posts_the_list_and_parses_the_terms(tmp_path: Path) -> None:
    tools, transport = make_tools(
        tmp_path, {"addList": ENRICHR_ADD, "Enrichr/enrich": ENRICHR_TERMS}
    )

    result = tools.enrichment(
        {
            "action": "enrichr",
            "genes": ["TP53", "DREB1"],
            "library": "KEGG_2021_Human",
            "background": 0,
            "limit": 5,
        }
    )

    assert result.ok, result.error
    first = result.data["terms"][0]
    assert first["term"] == "Drought response"
    assert first["adjusted_p"] == pytest.approx(1e-5)
    assert first["overlap"] == ["TP53", "DREB1"]
    assert "WARNING" in result.output
    assert "WARNING" in result.data["warning"]
    method, _, body = transport.calls[0]
    assert method == "POST"
    assert b"genes=TP53%0ADREB1" in (body or b"")
    assert "userListId=42" in transport.calls[1][1]
    assert "backgroundType=KEGG_2021_Human" in transport.calls[1][1]


def test_enrichr_passes_a_background_and_drops_the_warning(tmp_path: Path) -> None:
    tools, transport = make_tools(
        tmp_path, {"addList": ENRICHR_ADD, "Enrichr/enrich": ENRICHR_TERMS}
    )

    result = tools.enrichment(
        {
            "action": "enrichr",
            "genes": ["TP53", "DREB1"],
            "library": "KEGG_2021_Human",
            "background": 20000,
        }
    )

    assert result.ok, result.error
    assert "background=20000" in transport.calls[1][1]
    assert "WARNING" not in result.output


def test_enrichr_needs_a_gene_list(tmp_path: Path) -> None:
    tools, _ = make_tools(tmp_path, {})

    result = tools.enrichment({"action": "enrichr", "genes": []})

    assert not result.ok
    assert result.error_code == "invalid_arguments"


def test_string_network_returns_edges_and_degrees(tmp_path: Path) -> None:
    tools, transport = make_tools(tmp_path, {"string-db.org": STRING_JSON})

    result = tools.enrichment(
        {"action": "string_network", "genes": ["TP53", "MDM2", "BAX"], "species": 9606}
    )

    assert result.ok, result.error
    assert result.data["count"] == 2
    assert result.data["degrees"] == {"TP53": 2, "MDM2": 1, "BAX": 1}
    assert "TP53 -- MDM2 (score 0.990)" in result.output
    assert "identifiers=TP53%0DMDM2%0DBAX" in transport.calls[0][1]


# -- literature supplementary and references ----------------------------------

REFERENCES_XML = b"""<?xml version="1.0"?>
<response>
  <referenceList>
    <reference>
      <id>111</id><source>MED</source><pubYear>2019</pubYear>
      <title>Drought response in rice</title>
      <authorString>Doe J, Roe R</authorString>
      <journalAbbreviation>Plant Cell</journalAbbreviation>
      <doi>10.1000/xyz</doi><pubmedId>111</pubmedId>
    </reference>
    <reference>
      <id>222</id><source>MED</source><pubYear>2020</pubYear>
      <title>Second reference</title>
      <authorString>Smith A</authorString>
      <journalTitle>Nature</journalTitle>
    </reference>
  </referenceList>
</response>"""


def test_supplementary_unpacks_a_pmc_archive(tmp_path: Path) -> None:
    files = {"table.csv": b"a,b\n1,2\n", "docs/readme.txt": b"hi"}
    tools, transport = make_network(tmp_path, {"supplementaryFiles": _zip(files)})

    result = tools.literature({"action": "supplementary", "identifier": "pmc10234567"})

    assert result.ok, result.error
    root = tmp_path / "workspace" / "suppl" / "PMC10234567"
    assert (root / "table.csv").read_bytes() == files["table.csv"]
    assert (root / "docs" / "readme.txt").read_bytes() == b"hi"
    assert result.data["total_bytes"] == sum(len(item) for item in files.values())
    assert result.data["directory"] == "suppl/PMC10234567"
    assert result.artifacts == (
        "suppl/PMC10234567/table.csv",
        "suppl/PMC10234567/docs/readme.txt",
    )
    assert "pandas" in result.output and "duckdb" in result.output
    assert "/PMC/PMC10234567/supplementaryFiles" in transport.calls[0][1]


def test_supplementary_refuses_path_traversal(tmp_path: Path) -> None:
    tools, _ = make_network(
        tmp_path, {"supplementaryFiles": _zip({"../evil.txt": b"x", "ok.txt": b"y"})}
    )

    result = tools.literature({"action": "supplementary", "identifier": "PMC1"})

    assert not result.ok
    assert result.error_code == "unsafe_archive"
    assert not (tmp_path / "workspace" / "suppl" / "PMC1").exists()
    assert not (tmp_path / "workspace" / "suppl" / "evil.txt").exists()
    assert not (tmp_path / "workspace" / "evil.txt").exists()


def test_supplementary_reports_a_non_zip_response(tmp_path: Path) -> None:
    tools, _ = make_network(tmp_path, {"supplementaryFiles": b"<html>not a zip</html>"})

    result = tools.literature({"action": "supplementary", "identifier": "PMC1"})

    assert not result.ok
    assert result.error_code == "not_a_zip"


def test_supplementary_reports_an_empty_archive(tmp_path: Path) -> None:
    tools, _ = make_network(tmp_path, {"supplementaryFiles": _zip({})})

    result = tools.literature({"action": "supplementary", "identifier": "PMC1"})

    assert not result.ok
    assert result.error_code == "empty_archive"


def test_supplementary_refuses_a_file_over_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("loom.agent.tools.network.MAX_SUPPL_FILE_BYTES", 4)
    tools, _ = make_network(tmp_path, {"supplementaryFiles": _zip({"big.bin": b"0123456789"})})

    result = tools.literature({"action": "supplementary", "identifier": "PMC1"})

    assert not result.ok
    assert result.error_code == "file_too_large"
    assert not (tmp_path / "workspace" / "suppl" / "PMC1").exists()


def test_supplementary_respects_the_disk_budget(tmp_path: Path) -> None:
    budget = DiskBudget(download_limit_mb=1)
    tools, _ = make_network(
        tmp_path,
        {"supplementaryFiles": _zip({"big.bin": b"x" * (2 * 1024 * 1024)})},
        disk_budget=budget,
    )

    result = tools.literature({"action": "supplementary", "identifier": "PMC1"})

    assert not result.ok
    assert result.error_code == "disk_budget"
    assert budget.download_bytes == 0
    assert not (tmp_path / "workspace" / "suppl" / "PMC1").exists()


def test_references_parse_the_xml_list(tmp_path: Path) -> None:
    tools, transport = make_network(tmp_path, {"references": REFERENCES_XML})

    result = tools.literature({"action": "references", "identifier": "123", "limit": 1})

    assert result.ok, result.error
    assert result.data["count"] == 1
    assert result.data["references"][0] == {
        "title": "Drought response in rice",
        "authors": "Doe J, Roe R",
        "journal": "Plant Cell",
        "year": "2019",
        "doi": "10.1000/xyz",
        "pmid": "111",
    }
    assert "/MED/123/references" in transport.calls[0][1]
    assert "Plant Cell" in result.output


@pytest.mark.parametrize(
    ("identifier", "fragment"),
    [
        ("PMC42", "/PMC/PMC42/references"),
        ("10.1000/xyz", "/DOI/10.1000/xyz/references"),
    ],
)
def test_references_map_every_identifier_form(
    tmp_path: Path, identifier: str, fragment: str
) -> None:
    tools, transport = make_network(tmp_path, {"references": REFERENCES_XML})

    result = tools.literature({"action": "references", "identifier": identifier})

    assert result.ok, result.error
    assert fragment in transport.calls[0][1]


def test_cited_still_reads_the_json_reference_list(tmp_path: Path) -> None:
    payload = json.dumps(
        {
            "referenceList": {
                "reference": [
                    {
                        "authorString": "Doe J",
                        "pubYear": "2019",
                        "title": "A reference",
                        "doi": "10.1/x",
                        "pubmedId": "1",
                    }
                ]
            }
        }
    ).encode()
    tools, transport = make_network(tmp_path, {"references?format=json": payload})

    result = tools.literature({"action": "cited", "identifier": "123"})

    assert result.ok, result.error
    assert result.data["count"] == 1
    assert "references?format=json" in transport.calls[0][1]


# -- registration -------------------------------------------------------------


def test_registry_exposes_the_bio_source_surface(tmp_path: Path) -> None:
    tools, _ = make_tools(tmp_path, {})
    registry = ToolRegistry()
    tools.register(registry)
    names = {spec["name"] for spec in registry.specs()}

    assert {"data_sources", "enrichment"} <= names
    assert registry.get("data_sources").effect.value == "network"
    assert registry.get("enrichment").effect.value == "network"
    assert registry.get("data_sources").parallel_safe is False
    assert registry.get("enrichment").parallel_safe is True
