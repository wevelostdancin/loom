"""Public-database tools: URL building, caching, workspace writes, SSRF floor."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from loom.agent.tools.base import ToolRegistry
from loom.agent.tools.network import NetworkTools, UrllibTransport, _Cache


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


def test_registry_exposes_the_database_surface(tmp_path: Path) -> None:
    tools, _ = make_tools(tmp_path, {})
    registry = ToolRegistry()
    tools.register(registry)
    names = {spec["name"] for spec in registry.specs()}
    assert {
        "ncbi",
        "uniprot",
        "ensembl",
        "pdb",
        "literature",
        "kegg",
        "web_fetch",
        "download",
    } <= names
    assert registry.get("download").effect.value == "network"
    assert registry.get("ncbi").effect.value == "read"


def test_ncbi_search_builds_eutilities_url_and_returns_the_payload(tmp_path: Path) -> None:
    tools, transport = make_tools(tmp_path, {"esearch.fcgi": b'{"idlist":["1"]}'})
    result = tools.ncbi({"action": "search", "db": "pubmed", "term": "CRISPR", "retmax": 3})
    assert result.ok and result.output == '{"idlist":["1"]}'
    method, url, _ = transport.calls[0]
    assert method == "GET"
    assert "db=pubmed" in url and "term=CRISPR" in url and "retmax=3" in url
    assert "tool=loom" in url


def test_ncbi_fetch_requires_ids(tmp_path: Path) -> None:
    tools, _ = make_tools(tmp_path, {})
    result = tools.ncbi({"action": "fetch", "db": "nuccore"})
    assert not result.ok
    assert "ids" in (result.error or "")


def test_uniprot_and_pdb_urls(tmp_path: Path) -> None:
    tools, transport = make_tools(
        tmp_path,
        {"rest.uniprot.org": b"{}", "search.rcsb.org": b'{"result_set":[]}'},
    )
    assert tools.uniprot({"action": "search", "query": "kinase", "size": 2}).ok
    assert "query=kinase" in transport.calls[0][1]
    assert tools.pdb({"action": "search", "query": "hemoglobin", "rows": 4}).ok
    method, url, body = transport.calls[1]
    assert method == "POST" and url.endswith("/rcsbsearch/v2/query")
    assert body is not None and b"hemoglobin" in body


def test_pubmed_search_combines_esearch_and_esummary(tmp_path: Path) -> None:
    tools, transport = make_tools(
        tmp_path,
        {
            "esearch.fcgi": b'{"esearchresult":{"idlist":["10","11"]}}',
            "esummary.fcgi": b'{"result":{"10":{"title":"A"}}}',
        },
    )
    result = tools.literature({"action": "pubmed", "query": "assembly", "limit": 2})
    assert result.ok and "esummary" in transport.calls[1][1]
    assert "id=10%2C11" in transport.calls[1][1] or "id=10,11" in transport.calls[1][1]


def test_web_fetch_refuses_local_and_non_http_targets(tmp_path: Path) -> None:
    tools, _ = make_tools(tmp_path, {"example.org": b"ok"})
    assert not tools.web_fetch({"url": "file:///etc/passwd"}).ok
    assert not tools.web_fetch({"url": "http://127.0.0.1/secret"}).ok
    assert not tools.web_fetch({"url": "http://localhost:8000"}).ok
    assert tools.web_fetch({"url": "https://example.org/page"}).ok


def test_download_writes_inside_the_workspace_only(tmp_path: Path) -> None:
    tools, _ = make_tools(tmp_path, {"example.org/data": b"ACGT"})
    escaped = tools.download({"url": "https://example.org/data", "path": "../escape.txt"})
    assert not escaped.ok
    result = tools.download({"url": "https://example.org/data", "path": "in/data.fa"})
    assert result.ok and result.artifacts == ("in/data.fa",)
    written = tmp_path / "workspace" / "in" / "data.fa"
    assert written.read_bytes() == b"ACGT"
    assert "sha256" in result.output


def test_download_builds_a_database_record_url(tmp_path: Path) -> None:
    tools, transport = make_tools(tmp_path, {"rest.uniprot.org": b">sp|P12345"})
    result = tools.download(
        {"source": "uniprot", "identifier": "P12345", "fmt": "fasta", "path": "p.fa"}
    )
    assert result.ok
    assert "uniprotkb/P12345.fasta" in transport.calls[0][1]
    assert (tmp_path / "workspace" / "p.fa").read_bytes() == b">sp|P12345"


def test_download_builds_an_ncbi_efetch_url(tmp_path: Path) -> None:
    tools, transport = make_tools(tmp_path, {"efetch.fcgi": b">seq"})
    result = tools.download(
        {
            "source": "ncbi",
            "db": "nuccore",
            "identifier": "NC_000913.3",
            "rettype": "fasta",
            "path": "ecoli.fa",
        }
    )
    assert result.ok
    url = transport.calls[0][1]
    assert "db=nuccore" in url and "id=NC_000913.3" in url and "rettype=fasta" in url


def test_cache_avoids_a_second_request(tmp_path: Path) -> None:
    tools, transport = make_tools(tmp_path, {"example.org": b"cached"})
    assert tools.web_fetch({"url": "https://example.org/a"}).ok
    assert tools.web_fetch({"url": "https://example.org/a"}).ok
    assert len(transport.calls) == 1


def test_papers_is_registered_as_a_read_only_parallel_safe_tool(tmp_path: Path) -> None:
    tools, _ = make_tools(tmp_path, {})
    registry = ToolRegistry()
    tools.register(registry)

    spec = registry.get("papers")

    assert spec.effect.value == "read"
    assert spec.parallel_safe is True
    assert registry.get("ncbi").parallel_safe is True
    assert registry.get("download").parallel_safe is False


# -- SSRF floor and cache races (M1/M5) ----------------------------------------


def test_urllib_transport_refuses_a_redirect_to_an_unvalidated_target() -> None:
    """M1: urlopen must not follow redirects — the target was never validated."""
    hit_secret = False

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            nonlocal hit_secret
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/secret")
                self.end_headers()
                return
            hit_secret = True
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"internal secret")

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert UrllibTransport().request(f"{base}/ok") == b"internal secret"
        with pytest.raises(RuntimeError, match="redirect"):
            UrllibTransport().request(f"{base}/redirect")
    finally:
        server.shutdown()
        thread.join(timeout=5)

    assert hit_secret is True  # only the direct /ok request, never the redirect


def test_cache_puts_on_one_key_never_share_a_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M5: parallel puts on one key must not collide on <key>.tmp."""
    cache = _Cache(tmp_path / "cache")
    key = _Cache.key("https://example.org/a", "GET", None)
    temporary_names: list[str] = []
    real_replace = Path.replace

    def spy(self: Path, target: str) -> Path:
        temporary_names.append(self.name)
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", spy)
    cache.put(key, b"one")
    cache.put(key, b"two")

    assert len(temporary_names) == 2
    assert len(set(temporary_names)) == 2, temporary_names
    assert cache.get(key) == b"two"
