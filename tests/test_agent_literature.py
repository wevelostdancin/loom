"""Redirect validation and Europe PMC full-text reading (agent network surface)."""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path

import pytest

from loom.agent.tools.network import (
    MAX_REDIRECTS,
    HttpStatusError,
    NetworkTools,
    _jats_sections,
    _ValidatedRedirectHandler,
)


class _FakeTransport:
    def __init__(self, routes: dict[str, bytes]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    def request(
        self,
        url: str,
        *,
        method: str = "GET",
        body: bytes | None = None,
        content_type: str = "",
    ) -> bytes:
        self.calls.append(url)
        for fragment, payload in self.routes.items():
            if fragment in url:
                return payload
        raise RuntimeError(f"no fixture for {url}")


def _tools(tmp_path: Path, routes: dict[str, bytes]) -> tuple[NetworkTools, _FakeTransport]:
    transport = _FakeTransport(routes)
    return (
        NetworkTools(
            transport=transport,
            cache_dir=tmp_path / "cache",
            workspace=tmp_path / "workspace",
            min_interval_s=0,
        ),
        transport,
    )


def _request() -> urllib.request.Request:
    return urllib.request.Request("https://example.org/article")


def test_a_redirect_to_a_private_target_is_refused() -> None:
    handler = _ValidatedRedirectHandler()

    with pytest.raises(ValueError, match=r"private|loopback|local"):
        handler.redirect_request(_request(), None, 302, "Found", {}, "http://127.0.0.1/x")


def test_a_redirect_to_a_public_target_is_followed() -> None:
    handler = _ValidatedRedirectHandler()

    follow = handler.redirect_request(
        _request(), None, 302, "Found", {}, "https://cdn.example.org/article.pdf"
    )

    assert follow is not None
    assert follow.full_url == "https://cdn.example.org/article.pdf"


def test_a_redirect_chain_is_bounded() -> None:
    assert MAX_REDIRECTS <= 5
    assert _ValidatedRedirectHandler.max_redirections == MAX_REDIRECTS


JATS = b"""<?xml version="1.0"?>
<article>
  <front><article-meta><title-group>
    <article-title>Rice drought RNA-seq</article-title>
  </title-group></article-meta></front>
  <body>
    <sec><title>Materials and methods</title>
      <p>We sequenced 30 million reads per sample with 3 replicates.</p></sec>
    <sec><title>Results</title><p>412 genes were differentially expressed.</p></sec>
  </body>
</article>"""


def test_fulltext_extracts_the_methods_and_results() -> None:
    text = _jats_sections(JATS)

    assert "Rice drought RNA-seq" in text
    assert "METHODS: We sequenced 30 million reads" in text
    assert "RESULTS: 412 genes" in text


def test_fulltext_refuses_a_doctype() -> None:
    with pytest.raises(ValueError, match=r"DOCTYPE"):
        _jats_sections(b'<!DOCTYPE x [<!ENTITY a "b">]><article/>')


def test_fulltext_without_sections_falls_back_to_paragraphs() -> None:
    text = _jats_sections(b"<article><body><p>Only one paragraph.</p></body></article>")

    assert "Only one paragraph." in text


def test_the_literature_tool_reads_a_pmc_fulltext(tmp_path: Path) -> None:
    tools, transport = _tools(tmp_path, {"fullTextXML": JATS})

    result = tools.literature({"action": "fulltext", "identifier": "pmc10234567"})

    assert result.ok
    assert "METHODS:" in result.output
    assert "PMC10234567" in transport.calls[0]


def test_a_fulltext_without_a_pmc_id_is_refused(tmp_path: Path) -> None:
    tools, _ = _tools(tmp_path, {})

    result = tools.literature({"action": "fulltext", "identifier": "12345"})

    assert not result.ok
    assert "PMC" in (result.error or "")


# -- search integrity: a degraded query is never a result ---------------------


def test_europepmc_search_surfaces_the_hit_count_and_the_query_it_ran(tmp_path: Path) -> None:
    payload = json.dumps(
        {
            "hitCount": 81,
            "request": {"queryString": "OsNAC9 Oryza sativa"},
            "resultList": {"result": []},
        }
    ).encode("utf-8")
    tools, _ = _tools(tmp_path, {"europepmc": payload})

    result = tools.literature({"action": "europepmc", "query": "OsNAC9 Oryza sativa"})

    assert result.ok
    assert "hits: 81" in result.output
    assert "OsNAC9 Oryza sativa" in result.output
    assert "warning" not in result.data
    assert result.output.index("hits: 81") < result.output.index("[[source:")


def test_europepmc_rejects_a_degraded_query_instead_of_listing_papers(
    tmp_path: Path,
) -> None:
    payload = json.dumps(
        {"errCode": 404, "errMsg": "Invalid page size provided. Valid size is between 1 and 1000"}
    ).encode("utf-8")
    tools, _ = _tools(tmp_path, {"europepmc": payload})

    result = tools.literature({"action": "europepmc", "query": "OsNAC9"})

    assert not result.ok
    assert result.error_code == "query_degraded"
    error = result.error or ""
    assert "Invalid page size" in error
    assert "actual query: OsNAC9" in error
    assert "can be trusted" in error
    assert result.data["error"].startswith("Invalid page size")


def test_an_absurdly_broad_europepmc_search_is_flagged_but_kept(tmp_path: Path) -> None:
    payload = json.dumps(
        {
            "hitCount": 250_000,
            "request": {"queryString": "OsNAC9"},
            "resultList": {"result": []},
        }
    ).encode("utf-8")
    tools, _ = _tools(tmp_path, {"europepmc": payload})

    result = tools.literature({"action": "europepmc", "query": "OsNAC9"})

    assert result.ok
    assert "запрос слишком широкий" in result.output
    assert "250000" in result.output
    assert "warning" in result.data


# -- supplementary: a broken archive endpoint still names the files -----------

FULLTEXT_WITH_SUPPL = b"""<?xml version="1.0"?>
<article><body><sec><title>Methods</title><p>text</p></sec>
<supplementary-material id="s1"><caption><p>Supporting File</p></caption>
<media xmlns:xlink="http://www.w3.org/1999/xlink" xlink:href="table-s1.xlsx"><?size 12915?></media>
</supplementary-material></article>"""


class _MissingSupplementary(_FakeTransport):
    """Europe PMC's supplementaryFiles endpoint is down; everything else answers."""

    def request(
        self,
        url: str,
        *,
        method: str = "GET",
        body: bytes | None = None,
        content_type: str = "",
    ) -> bytes:
        if "supplementaryFiles" in url:
            raise HttpStatusError(url, 404, "not found")
        return super().request(url, method=method, body=body, content_type=content_type)


def test_supplementary_falls_back_to_the_full_text_listing(tmp_path: Path) -> None:
    routes = {
        "europepmc/webservices/rest/search": json.dumps(
            {"resultList": {"result": [{"pmcid": "PMC13736818", "hasSuppl": "Y"}]}}
        ).encode("utf-8"),
        "fullTextXML": FULLTEXT_WITH_SUPPL,
    }
    tools = NetworkTools(
        transport=_MissingSupplementary(routes),
        cache_dir=tmp_path / "cache",
        workspace=tmp_path / "workspace",
        min_interval_s=0,
    )

    result = tools.literature({"action": "supplementary", "identifier": "PMC13736818"})

    assert result.ok, result.error
    assert "table-s1.xlsx" in result.output
    assert "12915 bytes" in result.output
    assert result.data["unpacked"] is False
    assert result.data["pmcid"] == "PMC13736818"
    assert result.data["files"] == [{"name": "table-s1.xlsx", "size": 12915}]
    assert "supplementaryFiles" in result.data["tried"][0]


def test_supplementary_says_what_it_tried_when_nothing_is_reachable(tmp_path: Path) -> None:
    class _Offline(_FakeTransport):
        def request(
            self,
            url: str,
            *,
            method: str = "GET",
            body: bytes | None = None,
            content_type: str = "",
        ) -> bytes:
            if "supplementaryFiles" in url:
                raise HttpStatusError(url, 404, "not found")
            raise RuntimeError("offline")

    tools = NetworkTools(
        transport=_Offline({}),
        cache_dir=tmp_path / "cache",
        workspace=tmp_path / "workspace",
        min_interval_s=0,
    )

    result = tools.literature({"action": "supplementary", "identifier": "PMC1"})

    assert not result.ok
    assert result.error_code == "upstream"
    error = result.error or ""
    assert "HTTP 404" in error
    assert "tried:" in error
