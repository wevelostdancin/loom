"""Redirect validation and Europe PMC full-text reading (agent network surface)."""

from __future__ import annotations

import urllib.request
from pathlib import Path

import pytest

from loom.agent.tools.network import (
    MAX_REDIRECTS,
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
