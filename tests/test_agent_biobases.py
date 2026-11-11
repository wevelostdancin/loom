"""Bio data sources and enrichment: parsing, SSRF floor, budget, no real network.

Every upstream response is a fixture behind FakeTransport, and an autouse
fixture makes any attempt to open a real socket fail the test. That way a
regression which silently bypasses the injected transport shows up as a
failure instead of a slow, flaky network test.
"""

from __future__ import annotations

import gzip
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


def _gz(text: str) -> bytes:
    return gzip.compress(text.encode("utf-8"))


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

GEO_MATRIX_INDEX = b"""<html><body><pre>
<a href="/geo/series/GSE12nnn/GSE12345/">Parent Directory</a>   -
<a href="GSE12345_series_matrix.txt.gz">GSE12345_series_matrix.txt.gz</a>   2024-05-01 10:00  4.3K
<hr></pre></body></html>"""

GEO_SUPPL_COUNTS = b"""<html><body><pre>
<a href="GSE12345_gene_counts.tsv.gz">GSE12345_gene_counts.tsv.gz</a>   2024-05-01 10:00  1.0M
<hr></pre></body></html>"""

#: A series matrix with data rows, complete sample metadata and declared counts.
GEO_MATRIX = _gz(
    '!Series_title\t"Rice drought response"\n'
    '!Series_geo_accession\t"GSE12345"\n'
    '!Sample_title\t"leaf control"\t"leaf drought"\n'
    '!Sample_geo_accession\t"GSM1"\t"GSM2"\n'
    '!Sample_source_name_ch1\t"leaf"\t"leaf"\n'
    '!Sample_characteristics_ch1\t"genotype: W39"\t"genotype: W39"\n'
    '!Sample_characteristics_ch1\t"treatment: control"\t"treatment: drought"\n'
    '!Sample_characteristics_ch1\t"replicate: 1"\t"replicate: 2"\n'
    '!Sample_data_processing\t"raw counts (HTSeq)"\n'
    "!series_matrix_table_begin\n"
    '"ID_REF"\t"GSM1"\t"GSM2"\n'
    '"LOC_Os01g01010"\t"120"\t"95"\n'
    "!series_matrix_table_end\n"
)

GEO_ROUTES = {
    "esearch.fcgi": GEO_SEARCH,
    "esummary.fcgi": GEO_SUMMARY,
    # The file route comes before the directory route: FakeTransport returns the
    # first fragment that matches and the matrix URL contains "/matrix/" too.
    "_series_matrix.txt.gz": GEO_MATRIX,
    "GSE12345/matrix/": GEO_MATRIX_INDEX,
    "GSE12345/suppl/": GEO_SUPPL_COUNTS,
}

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
    # The tool also inspects the matrix and the supplementary listing, so the
    # fixture serves them; the assertions below are about the esummary alone.
    tools, transport = make_tools(tmp_path, GEO_ROUTES)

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


# -- dataset contract: matrix vs supplementary, value type, metadata ----------


def _geo_summary(samples: list[dict[str, str]], title: str = "Rice OsNAC9 RNA-seq") -> bytes:
    """An esummary payload with the given sample records and a real ftplink."""
    return json.dumps(
        {
            "result": {
                "uids": ["200346554"],
                "200346554": {
                    "title": title,
                    "taxon": "Oryza sativa",
                    "n_samples": len(samples),
                    "gpl": "GPL37480",
                    "ftplink": "ftp://ftp.ncbi.nlm.nih.gov/geo/series/GSE346nnn/GSE346554/",
                    "samples": samples,
                },
            }
        }
    ).encode()


OSNAC_SAMPLES = [
    {"accession": "GSM1", "title": "W39_1"},
    {"accession": "GSM2", "title": "W40_1"},
]


def _osnac_routes(
    matrix: bytes | None,
    *,
    samples: list[dict[str, str]] | None = None,
    suppl: bytes = GEO_SUPPL_COUNTS,
    matrix_index: bytes = GEO_MATRIX_INDEX,
) -> dict[str, bytes]:
    """Routes of one GSE346554 lookup.

    The matrix file route precedes the directory route: FakeTransport returns
    the first fragment that matches and the file URL contains "/matrix/" too.
    """
    routes = {
        "esearch.fcgi": GEO_SEARCH,
        "esummary.fcgi": _geo_summary(samples or OSNAC_SAMPLES),
    }
    if matrix is not None:
        routes["_series_matrix.txt.gz"] = matrix
    routes["GSE346554/matrix/"] = matrix_index
    routes["GSE346554/suppl/"] = suppl
    return routes


#: The real GSE346554 shape: a sample header, a column header and no data rows.
GEO_EMPTY_MATRIX = _gz(
    '!Series_title\t"Rice OsNAC9 RNA-seq"\n'
    '!Sample_title\t"W39_1"\t"W40_1"\n'
    '!Sample_geo_accession\t"GSM1"\t"GSM2"\n'
    '!Sample_characteristics_ch1\t"genotype: W39"\t"genotype: W40"\n'
    '!Sample_characteristics_ch1\t"treatment: control"\t"treatment: salt"\n'
    '!Sample_characteristics_ch1\t"replicate: 1"\t"replicate: 1"\n'
    '!Sample_data_row_count\t"0"\t"0"\n'
    "!series_matrix_table_begin\n"
    '"ID_REF"\t"GSM1"\t"GSM2"\n'
    "!series_matrix_table_end\n"
)

GEO_OSNAC_SUPPL = b"""<html><body><pre>
<a href="GSE346554_combined_FPKM.tsv.gz">GSE346554_combined_FPKM.tsv.gz</a>   2026-09-08 17:39  1.0M
<a href="GSE346554_gene_count_wl39_wl40.csv.gz">GSE346554_gene_count_wl39_wl40.csv.gz</a>   2026-11-10 10:32  604K
<a href="GSE346554_WL41.9311.filtered_PASS.vcf.gz">GSE346554_WL41.9311.filtered_PASS.vcf.gz</a>   2025-03-26 23:48  62M
<hr></pre></body></html>"""

GEO_FPKM_MATRIX = _gz(
    '!Sample_title\t"W39_1"\t"W40_1"\n'
    '!Sample_geo_accession\t"GSM1"\t"GSM2"\n'
    '!Sample_characteristics_ch1\t"genotype: W39"\t"genotype: W40"\n'
    '!Sample_characteristics_ch1\t"treatment: control"\t"treatment: salt"\n'
    '!Sample_characteristics_ch1\t"replicate: 1"\t"replicate: 1"\n'
    '!Sample_data_processing\t"quantified with StringTie as FPKM"\n'
    "!series_matrix_table_begin\n"
    '"ID_REF"\t"GSM1"\t"GSM2"\n'
    '"LOC_Os01g01010"\t"12.5"\t"9.75"\n'
    "!series_matrix_table_end\n"
)

GEO_COUNTS_MATRIX = _gz(
    '!Sample_title\t"W39_1"\t"W40_1"\n'
    '!Sample_geo_accession\t"GSM1"\t"GSM2"\n'
    '!Sample_characteristics_ch1\t"genotype: W39"\t"genotype: W40"\n'
    '!Sample_characteristics_ch1\t"treatment: control"\t"treatment: salt"\n'
    '!Sample_characteristics_ch1\t"replicate: 1"\t"replicate: 1"\n'
    '!Sample_data_processing\t"raw gene counts from prepDE.py"\n'
    "!series_matrix_table_begin\n"
    '"ID_REF"\t"GSM1"\t"GSM2"\n'
    '"LOC_Os01g01010"\t"120"\t"95"\n'
    "!series_matrix_table_end\n"
)

GEO_CONSISTENT_MATRIX = _gz(
    '!Sample_title\t"W39_1"\t"W39_2"\n'
    '!Sample_geo_accession\t"GSM1"\t"GSM2"\n'
    '!Sample_characteristics_ch1\t"genotype: W39"\t"genotype: W39"\n'
    '!Sample_characteristics_ch1\t"treatment: control"\t"treatment: salt"\n'
    '!Sample_characteristics_ch1\t"replicate: 1"\t"replicate: 2"\n'
    "!series_matrix_table_begin\n"
    '"ID_REF"\t"GSM1"\t"GSM2"\n'
    '"LOC_Os01g01010"\t"120"\t"95"\n'
    '"LOC_Os01g01020"\t"7"\t"12"\n'
    "!series_matrix_table_end\n"
)

GEO_COLUMN_MISMATCH_MATRIX = _gz(
    '!Sample_title\t"W39_1"\t"W39_2"\n'
    '!Sample_geo_accession\t"GSM1"\t"GSM2"\n'
    '!Sample_characteristics_ch1\t"genotype: W39"\t"genotype: W39"\n'
    '!Sample_characteristics_ch1\t"treatment: control"\t"treatment: salt"\n'
    '!Sample_characteristics_ch1\t"replicate: 1"\t"replicate: 2"\n'
    '!Sample_data_processing\t"raw counts"\n'
    "!series_matrix_table_begin\n"
    '"ID_REF"\t"W41_1"\t"W41_2"\n'
    '"LOC_Os01g01010"\t"120"\t"95"\n'
    "!series_matrix_table_end\n"
)

GEO_PARTIAL_MATRIX = _gz(
    '!Sample_title\t"W39_1"\t"93-11_1"\n'
    '!Sample_geo_accession\t"GSM1"\t"GSM2"\n'
    '!Sample_characteristics_ch1\t"genotype: W39"\t""\n'
    '!Sample_characteristics_ch1\t"treatment: control"\t"treatment: salt"\n'
    '!Sample_characteristics_ch1\t"replicate: 1"\t"replicate: 1"\n'
    '!Sample_data_processing\t"raw counts"\n'
    "!series_matrix_table_begin\n"
    '"ID_REF"\t"GSM1"\t"GSM2"\n'
    '"LOC_Os01g01010"\t"120"\t"95"\n'
    "!series_matrix_table_end\n"
)

GEO_BIG_MATRIX_INDEX = b"""<html><body><pre>
<a href="GSE346554_series_matrix.txt.gz">GSE346554_series_matrix.txt.gz</a>   2026-11-11 00:20  62M
<hr></pre></body></html>"""


def test_geo_series_empty_matrix_hands_over_the_supplementary_listing(tmp_path: Path) -> None:
    tools, _ = make_tools(tmp_path, _osnac_routes(GEO_EMPTY_MATRIX, suppl=GEO_OSNAC_SUPPL))

    result = tools.data_sources({"action": "geo_series", "accession": "GSE346554"})

    assert result.ok, result.error
    assert result.data["matrix_has_data"] is False
    assert result.data["matrix_rows"] == 0
    assert result.data["matrix_columns"] == ["GSM1", "GSM2"]
    assert result.data["value_type"] is None
    assert [item["name"] for item in result.data["supplementary_files"]] == [
        "GSE346554_combined_FPKM.tsv.gz",
        "GSE346554_gene_count_wl39_wl40.csv.gz",
        "GSE346554_WL41.9311.filtered_PASS.vcf.gz",
    ]
    fpkm, counts, vcf = result.data["supplementary_files"]
    assert fpkm["size_bytes"] == 1024 * 1024
    assert fpkm["value_type"] == "FPKM"
    assert counts["value_type"] == "counts"
    assert vcf["value_type"] is None
    assert "EMPTY" in result.output
    assert "GSE346554_combined_FPKM.tsv.gz (1.0M, FPKM)" in result.output
    assert "GSE346554_WL41.9311.filtered_PASS.vcf.gz (62.0M, type unknown)" in result.output
    assert "пуста" in result.output
    assert any("нужны counts" in warning for warning in result.data["warnings"])


def test_geo_series_labels_fpkm_and_warns_against_de(tmp_path: Path) -> None:
    tools, _ = make_tools(tmp_path, _osnac_routes(GEO_FPKM_MATRIX))

    result = tools.data_sources({"action": "geo_series", "accession": "GSE346554"})

    assert result.ok, result.error
    assert result.data["matrix_has_data"] is True
    assert result.data["value_type"] == "FPKM"
    assert "values: FPKM (declared in the header)" in result.output
    assert "это FPKM — для дифференциальной экспрессии нужны counts" in result.output
    assert any("нужны counts" in warning for warning in result.data["warnings"])
    assert "FPKM (not counts)" in result.summary


def test_geo_series_counts_table_raises_no_de_warning(tmp_path: Path) -> None:
    tools, _ = make_tools(tmp_path, _osnac_routes(GEO_COUNTS_MATRIX))

    result = tools.data_sources({"action": "geo_series", "accession": "GSE346554"})

    assert result.ok, result.error
    assert result.data["value_type"] == "counts"
    assert "values: counts (declared in the header)" in result.output
    assert "нужны counts" not in result.output


def test_geo_series_consistent_dataset_raises_no_warning(tmp_path: Path) -> None:
    tools, _ = make_tools(
        tmp_path,
        _osnac_routes(
            GEO_CONSISTENT_MATRIX,
            samples=[
                {"accession": "GSM1", "title": "W39_1"},
                {"accession": "GSM2", "title": "W39_2"},
            ],
        ),
    )

    result = tools.data_sources({"action": "geo_series", "accession": "GSE346554"})

    assert result.ok, result.error
    assert result.data["metadata_mismatches"] == []
    assert result.data["metadata_missing_fields"] == []
    assert result.data["warnings"] == []
    assert result.data["value_type"] == "counts"
    assert "⚠" not in result.output


def test_geo_series_reports_a_sample_missing_from_the_matrix(tmp_path: Path) -> None:
    tools, _ = make_tools(
        tmp_path,
        _osnac_routes(
            GEO_CONSISTENT_MATRIX,
            samples=[
                {"accession": "GSM1", "title": "W39_1"},
                {"accession": "GSM2", "title": "W39_2"},
                {"accession": "GSM9", "title": "Pokkali_1"},
            ],
        ),
    )

    result = tools.data_sources({"action": "geo_series", "accession": "GSE346554"})

    assert result.ok, result.error
    entry = next(
        item
        for item in result.data["metadata_mismatches"]
        if item["kind"] == "sample_missing_from_data"
    )
    assert entry["sample"] == "GSM9"
    assert entry["metadata"] == "Pokkali_1"
    assert "GSM9" in result.output and "Pokkali_1" in result.output


def test_geo_series_warns_when_columns_contradict_the_metadata(tmp_path: Path) -> None:
    tools, _ = make_tools(
        tmp_path,
        _osnac_routes(
            GEO_COLUMN_MISMATCH_MATRIX,
            samples=[
                {"accession": "GSM1", "title": "W39_1"},
                {"accession": "GSM2", "title": "W39_2"},
            ],
        ),
    )

    result = tools.data_sources({"action": "geo_series", "accession": "GSE346554"})

    assert result.ok, result.error
    mismatch = next(
        item
        for item in result.data["metadata_mismatches"]
        if item["kind"] == "columns_do_not_match_titles"
    )
    assert "W41_1" in mismatch["data"]
    assert "W39_1" in mismatch["metadata"]
    assert "W41_1" in result.output and "W39_1" in result.output
    assert "⚠ метаданные" in result.output


def test_geo_series_reports_a_characteristic_declared_for_some_samples(
    tmp_path: Path,
) -> None:
    tools, _ = make_tools(
        tmp_path,
        _osnac_routes(
            GEO_PARTIAL_MATRIX,
            samples=[
                {"accession": "GSM1", "title": "W39_1"},
                {"accession": "GSM2", "title": "93-11_1"},
            ],
        ),
    )

    result = tools.data_sources({"action": "geo_series", "accession": "GSE346554"})

    assert result.ok, result.error
    entry = next(
        item
        for item in result.data["metadata_mismatches"]
        if item["kind"] == "characteristic_incomplete"
    )
    assert entry["field"] == "genotype"
    assert entry["metadata"] == "1/2"
    assert "genotype" in result.output and "1/2" in result.output


def test_geo_series_does_not_read_a_huge_matrix(tmp_path: Path) -> None:
    # No matrix route: fetching it would fail the test, which proves the size
    # from the directory index stopped the download.
    tools, _ = make_tools(tmp_path, _osnac_routes(None, matrix_index=GEO_BIG_MATRIX_INDEX))

    result = tools.data_sources({"action": "geo_series", "accession": "GSE346554"})

    assert result.ok, result.error
    assert result.data["matrix_has_data"] is None
    assert "matrix: not read" in result.output
    assert any(
        "62.0M" in warning and "не читалась" in warning for warning in result.data["warnings"]
    )
    assert result.data["supplementary_files"]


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
