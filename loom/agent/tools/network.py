"""Read-only public database tools: NCBI, UniProt, Ensembl, PDB, KEGG.

The agent's network surface follows docs/agent-auto.md §6: a search is a
read-only query and needs no approval, while downloading a file is a NETWORK
effect the operator approves. Responses are cached by URL+body so a repeated
question costs nothing and a flaky upstream does not turn into a loop.

The transport is injected: production uses urllib (stdlib, no new dependency),
tests use a fake that maps URLs to fixtures and never touches the network.
"""

from __future__ import annotations

import email.utils
import functools
import hashlib
import http.client
import ipaddress
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.agent.tools.fence import wrap_source

__all__ = [
    "HttpStatusError",
    "HttpTransport",
    "NetworkTools",
    "UrllibTransport",
    "open_public_url",
    "resolve_public_url",
]

DEFAULT_TIMEOUT_S = 20.0
DEFAULT_MAX_BYTES = 2_000_000
MAX_TEXT_CHARS = 20_000
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024

#: An identifier-like term (gene symbol, accession, quoted phrase) that matches
#: this many records was almost certainly not searched literally.
BROAD_SEARCH_HITS = 100_000
NCBI_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
NCBI_MIN_INTERVAL_S = 0.34

#: A throttled public database is retried this many times before the error stands.
MAX_RETRIES = 2
#: Statuses a polite client retries (§12.3); any other status fails immediately.
RETRY_STATUSES = frozenset({429, 503})
#: Seconds between retries when the upstream sends no Retry-After.
RETRY_BACKOFF_S = 1.0
#: A Retry-After longer than this is not waited out inside one tool call.
MAX_RETRY_WAIT_S = 30.0


#: Redirects followed per request. A DOI or a CDN mirror legitimately needs one
#: or two hops; a longer chain is refused instead of chased.
MAX_REDIRECTS = 5

#: A getaddrinfo-compatible resolver. Tests inject a fake; production uses
#: ``socket.getaddrinfo`` (looked up at call time, so it stays patchable).
Resolver = Callable[..., Sequence[tuple[Any, ...]]]

#: Names that never denote an agent-reachable service. ``.internal`` and
#: ``.local`` are refused wholesale: cloud metadata endpoints live there and
#: their DNS answers are link-local, which is blocked below as well.
_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "metadata", "metadata.goog"})
_BLOCKED_SUFFIXES = (".local", ".internal")


def _literal_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse an IP written in any inet_aton form, not just dotted quad.

    ``ipaddress`` deliberately rejects the legacy forms a URL accepts --
    ``2130706433``, ``0x7f000001``, ``0177.0.0.1`` and ``127.1`` all mean
    loopback. ``socket.inet_aton`` parses exactly those strings without any
    network access, so the canonical address can be checked like any other.
    """
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        packed = socket.inet_aton(host)
    except (OSError, ValueError, UnicodeError):
        return None
    return ipaddress.IPv4Address(packed)


def _is_forbidden_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True for every address an agent request must never reach."""
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None and _is_forbidden_ip(mapped):
        return True
    return bool(
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
        # CGNAT (100.64/10), documentation and benchmark ranges are not
        # globally routable even where ipaddress calls them "private".
        or not address.is_global
    )


def _check_public_host(host: str) -> None:
    """Refuse local/internal names and private IP literals (no DNS)."""
    lowered = host.lower().rstrip(".")
    if lowered in _BLOCKED_HOSTNAMES or lowered.endswith(_BLOCKED_SUFFIXES):
        raise ValueError(f"local/internal hosts are not reachable from the agent: {host}")
    address = _literal_ip(lowered)
    if address is not None and _is_forbidden_ip(address):
        raise ValueError(f"private/loopback addresses are not reachable: {host}")


@dataclass(frozen=True)
class _Target:
    """A validated URL and the single address the connection is pinned to."""

    url: str
    host: str
    address: str


def resolve_public_url(url: str, *, resolver: Resolver | None = None) -> _Target:
    """Validate the URL, resolve its host and check EVERY DNS answer.

    A single private answer in a mixed response is enough to refuse: a host
    must not be able to serve a public address to the validator and a private
    one to the connection. The returned address is what the transport pins,
    closing the resolve/connect (DNS rebinding) gap.
    """
    text = _validate_public_url(url)
    parsed = urllib.parse.urlsplit(text)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    getaddrinfo = resolver if resolver is not None else socket.getaddrinfo
    try:
        answers = getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"cannot resolve {host}: {exc}") from exc
    if not answers:
        raise ValueError(f"cannot resolve {host}: no addresses")
    for answer in answers:
        answer_ip = answer[-1][0]
        try:
            address = ipaddress.ip_address(answer_ip)
        except ValueError as exc:
            raise ValueError(f"invalid DNS answer for {host}: {answer_ip}") from exc
        if _is_forbidden_ip(address):
            raise ValueError(f"DNS answer for {host} is not public: {answer_ip}")
    return _Target(text, host, ipaddress.ip_address(answers[0][-1][0]).compressed)


class _ValidatedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only when its target is a public URL (SSRF floor).

    The target is re-validated on EVERY hop: a public host that redirects to
    localhost, a link-local address or a private range is refused, and so is a
    chain longer than MAX_REDIRECTS. Refusing all redirects broke DOI links,
    Ensembl downloads and Europe PMC full text, so the floor moves to the hop
    instead of the whole request. DNS is resolved again for the new host and
    the new Request carries the pinned address for that hop.
    """

    max_redirections = MAX_REDIRECTS

    def __init__(self, resolver: Resolver | None = None) -> None:
        self._resolver = resolver

    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> Any:
        target = urllib.parse.urljoin(req.full_url, newurl)
        resolved = resolve_public_url(target, resolver=self._resolver)
        redirected = super().redirect_request(req, fp, code, msg, headers, target)
        if redirected is not None:
            redirected._loom_pinned_ip = resolved.address  # type: ignore[attr-defined]
        return redirected


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTP connection to a validated IP while keeping the original Host."""

    def __init__(self, host: str, *, pinned_ip: str, **kwargs: Any) -> None:
        super().__init__(host, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        sock = socket.create_connection(
            (self._pinned_ip, self.port),
            self.timeout,
            self.source_address,  # type: ignore[attr-defined]
        )
        if self._tunnel_host:  # type: ignore[attr-defined]
            self.sock = sock
            self._tunnel()  # type: ignore[attr-defined]
        else:
            self.sock = sock


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """TLS connection to a validated IP; SNI/cert use the original host name."""

    def __init__(self, host: str, *, pinned_ip: str, **kwargs: Any) -> None:
        # Python 3.12+ handlers pass check_hostname; the context already holds
        # it, and 3.13's HTTPSConnection does not take the keyword at all.
        kwargs.pop("check_hostname", None)
        super().__init__(host, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        sock = socket.create_connection(
            (self._pinned_ip, self.port),
            self.timeout,
            self.source_address,  # type: ignore[attr-defined]
        )
        if self._tunnel_host:  # type: ignore[attr-defined]
            self.sock = sock
            self._tunnel()  # type: ignore[attr-defined]
            sock = self.sock
        self.sock = self._context.wrap_socket(  # type: ignore[attr-defined]
            sock, server_hostname=self.host
        )


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: Any) -> Any:
        address = getattr(req, "_loom_pinned_ip", None)
        if not address:
            return super().http_open(req)
        return self.do_open(functools.partial(_PinnedHTTPConnection, pinned_ip=address), req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: Any) -> Any:
        address = getattr(req, "_loom_pinned_ip", None)
        if not address:
            return super().https_open(req)
        options: dict[str, Any] = {"context": self._context}  # type: ignore[attr-defined]
        check_hostname = getattr(self, "_check_hostname", None)
        if check_hostname is not None:
            options["check_hostname"] = check_hostname
        return self.do_open(
            functools.partial(_PinnedHTTPSConnection, pinned_ip=address), req, **options
        )


def _redirecting_opener(resolver: Resolver | None = None) -> urllib.request.OpenerDirector:
    """An opener that validates every hop and pins each connection's IP."""
    return urllib.request.build_opener(
        _ValidatedRedirectHandler(resolver),
        _PinnedHTTPHandler(),
        _PinnedHTTPSHandler(),
    )


def open_public_url(
    url: str, *, resolver: Resolver | None = None, timeout_s: float = DEFAULT_TIMEOUT_S
) -> Any:
    """Return an open response for a validated http(s) URL, pinned to a public IP.

    The body is streamable and the caller must close the response. This is the
    same floor ``UrllibTransport`` applies: the URL is validated, every DNS
    answer is checked and the connection is pinned, so a resolve/connect rebind
    cannot turn a public URL into a request to an internal host.
    """
    target = resolve_public_url(url, resolver=resolver)
    request = urllib.request.Request(
        target.url, headers={"User-Agent": "loom/0.1 (reference pin)", "Accept": "*/*"}
    )
    request._loom_pinned_ip = target.address  # type: ignore[attr-defined]
    return _redirecting_opener(resolver).open(request, timeout=timeout_s)


class HttpStatusError(RuntimeError):
    """An HTTP error status, kept so a 429/503 can honour its Retry-After (§12.3).

    It is a RuntimeError, so every existing ``except RuntimeError`` still reads
    it as a readable network failure; the status and the advertised wait are
    extra facts only the politeness layer uses.
    """

    def __init__(
        self, url: str, status: int, detail: str = "", *, retry_after: float | None = None
    ) -> None:
        host = urllib.parse.urlsplit(url).hostname or url
        super().__init__(f"HTTP {status} from {host}: {detail}")
        self.status = status
        self.retry_after = retry_after


def _parse_retry_after(value: str | None) -> float | None:
    """Seconds from a Retry-After header: delta-seconds or an HTTP date."""
    if not value:
        return None
    try:
        return max(0.0, float(value.strip()))
    except ValueError:
        pass
    try:
        moment = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - datetime.now(UTC)).total_seconds())


class HttpTransport(Protocol):
    """The one network seam: fetch bytes for a URL, optionally with a POST body."""

    def request(
        self,
        url: str,
        *,
        method: str = "GET",
        body: bytes | None = None,
        content_type: str = "",
    ) -> bytes:
        """Return the response body or raise RuntimeError with a readable reason."""
        ...


@dataclass(frozen=True)
class UrllibTransport:
    """Stdlib HTTP transport with a hard response cap.

    ``validate_ssrf`` is enabled by ``NetworkTools`` for every production
    fetch: it resolves the host, refuses private DNS answers and pins the
    connection to the checked IP. Direct construction without it is kept for
    the low-level redirect test, which deliberately talks to a local server.
    """

    timeout_s: float = DEFAULT_TIMEOUT_S
    max_bytes: int = DEFAULT_MAX_BYTES
    user_agent: str = "loom/0.1 (bioinformatics agent)"
    validate_ssrf: bool = False
    resolver: Resolver | None = None

    def request(
        self,
        url: str,
        *,
        method: str = "GET",
        body: bytes | None = None,
        content_type: str = "",
    ) -> bytes:
        headers = {"User-Agent": self.user_agent, "Accept": "*/*"}
        if content_type:
            headers["Content-Type"] = content_type
        request = urllib.request.Request(url, data=body, method=method, headers=headers)
        if self.validate_ssrf:
            request._loom_pinned_ip = resolve_public_url(  # type: ignore[attr-defined]
                url, resolver=self.resolver
            ).address
        try:
            with _redirecting_opener(self.resolver).open(
                request, timeout=self.timeout_s
            ) as response:
                payload = response.read(self.max_bytes + 1)
        except urllib.error.HTTPError as exc:
            detail = exc.read(2_000).decode("utf-8", errors="replace").strip()
            retry_after = _parse_retry_after(
                exc.headers.get("Retry-After") if exc.headers else None
            )
            raise HttpStatusError(url, exc.code, detail, retry_after=retry_after) from exc
        except ValueError as exc:
            # A redirect target the SSRF floor refused (see the handler).
            raise RuntimeError(
                f"redirect refused for {urllib.parse.urlsplit(url).hostname}: {exc}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(
                f"network error for {urllib.parse.urlsplit(url).hostname}: {exc}"
            ) from exc
        if len(payload) > self.max_bytes:
            raise RuntimeError(
                f"response is larger than {self.max_bytes} bytes; use download for files"
            )
        return payload


class _Cache:
    """Content cache: memory for the process, one file per key for restarts."""

    def __init__(self, directory: Path | None) -> None:
        self._directory = directory
        self._memory: dict[str, bytes] = {}
        if directory is not None:
            directory.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def key(url: str, method: str, body: bytes | None) -> str:
        digest = hashlib.sha256()
        digest.update(method.encode("utf-8"))
        digest.update(b"\0")
        digest.update(url.encode("utf-8"))
        digest.update(b"\0")
        if body:
            digest.update(body)
        return digest.hexdigest()

    def get(self, key: str) -> bytes | None:
        if key in self._memory:
            return self._memory[key]
        if self._directory is None:
            return None
        path = self._directory / key[:2] / key
        try:
            payload = path.read_bytes()
        except OSError:
            return None
        self._memory[key] = payload
        return payload

    def put(self, key: str, payload: bytes) -> None:
        self._memory[key] = payload
        if self._directory is None:
            return
        path = self._directory / key[:2] / key
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # A unique temp name per put: parallel puts on one key must not
            # share <key>.tmp and corrupt each other's half-written bytes.
            temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
            temporary.write_bytes(payload)
            temporary.replace(path)
        except OSError:
            # A cache that cannot write is still a working cache in memory.
            return


class _Args(ToolArgs):
    """Base for the strict argument models of this module."""


class NcbiArgs(_Args):
    action: Literal["search", "fetch", "summary", "link"]
    db: str = "pubmed"
    term: str = ""
    ids: str = ""
    retmax: int = 10
    rettype: str = ""
    retmode: str = "text"
    dbfrom: str = ""


class UniprotArgs(_Args):
    action: Literal["search", "entry"]
    query: str = ""
    accession: str = ""
    size: int = 5


class EnsemblArgs(_Args):
    action: Literal["lookup", "sequence"]
    species: str = "homo_sapiens"
    symbol: str = ""
    identifier: str = ""


class PdbArgs(_Args):
    action: Literal["search", "entry"]
    query: str = ""
    pdb_id: str = ""
    rows: int = 10


class KeggArgs(_Args):
    action: Literal["find", "get", "link"]
    database: str = "genes"
    query: str = ""
    entries: str = ""
    target: str = "pathway"


class WebFetchArgs(_Args):
    url: str
    max_chars: int = 20_000


class DownloadArgs(_Args):
    path: str
    url: str = ""
    #: A direct URL, or a record of a known database.
    source: Literal["url", "ncbi", "uniprot", "ensembl", "pdb", "kegg"] = "url"
    identifier: str = ""
    fmt: str = ""
    db: str = "nuccore"
    rettype: str = "fasta"
    max_mb: int = 100


def _external(source: str, identifier: str, payload: str) -> str:
    """Fence one upstream payload as data of a named source (§12.1).

    Every database, article and web read goes through here: the markers are
    what tells the model that the text is data, never an instruction.

    The payload is not clipped here: a tool returns its full text, and the
    provider budget is the only place that truncates and spills the untruncated
    copy. A pre-clip here would make that full copy silently incomplete; the
    transport already caps one response at DEFAULT_MAX_BYTES.
    """
    return wrap_source(source, identifier, payload)


#: A quoted phrase, a gene symbol or an accession: a term whose hits are only
#: meaningful when the database matched it literally instead of mapping it away.
_IDENTIFIER_LIKE = re.compile(
    r'"[^"]+"'
    r"|\b[A-Za-z]{2,}_?\d+[A-Za-z0-9._]*\b"
    r"|\b[A-Z]{2,}\d{3,}(?:\.\d+)?\b"
)


def _identifier_like(term: str) -> bool:
    """Does the term carry something a database can silently drop or broaden?"""
    return bool(_IDENTIFIER_LIKE.search(term))


def _inline(text: str) -> str:
    """Flatten upstream text to one visible line and disarm source markers in it."""
    return " ".join(
        text.replace("[[source:", "[[source\\:").replace("[[/source]]", "[[\\/source]]").split()
    )


def _esearch_facts(payload: str) -> tuple[int | None, str, tuple[str, ...]] | None:
    """(count, querytranslation, dropped phrases) of one esearch JSON response.

    None when the payload is not an esearch JSON document: a search then keeps
    its raw payload instead of pretending the integrity facts are known. NCBI
    sends count as a string, and reports a phrase it could not find in
    errorlist.phrasesnotfound or warninglist.quotedphrasesnotfound.
    """
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError:
        return None
    result = parsed.get("esearchresult") if isinstance(parsed, dict) else None
    if not isinstance(result, dict):
        return None
    raw_count = result.get("count")
    try:
        count = int(raw_count) if raw_count is not None else None
    except (TypeError, ValueError):
        count = None
    translation = str(result.get("querytranslation") or "").strip()
    dropped: list[str] = []
    for section in ("errorlist", "warninglist"):
        block = result.get(section)
        if not isinstance(block, dict):
            continue
        for key in ("phrasesnotfound", "quotedphrasesnotfound"):
            phrases = block.get(key)
            if not isinstance(phrases, list):
                continue
            for phrase in phrases:
                text = str(phrase).strip().strip('"').strip()
                if text and text not in dropped:
                    dropped.append(text)
    return count, translation, tuple(dropped)


def _search_integrity(
    label: str,
    term: str,
    count: int | None,
    translation: str,
    dropped: Sequence[str],
    *,
    broad: bool = False,
) -> str:
    """The visible integrity line of one search: what ran, hits, dropped terms.

    It is rendered in front of the raw payload, so a degraded or absurdly broad
    answer can never be mistaken for a result about the requested term (§6).
    """
    query = _inline(translation or term)
    hits = "unknown" if count is None else str(count)
    if dropped:
        terms = ", ".join(_inline(item) for item in dropped)
        return (
            f"⚠ {label} dropped terms: {terms} | actual query: {query} | hits: {hits} — "
            "these results are NOT about the requested term."
        )
    if broad:
        return (
            f"⚠ запрос слишком широкий: hits: {hits} | actual query: {query} — the term "
            "looks like an identifier; narrow the query before trusting these results."
        )
    return f"{label}: hits: {hits} | query: {query}"


def _too_broad(count: int | None, term: str) -> bool:
    """An identifier-like term that matches this many records was not searched literally."""
    return count is not None and count >= BROAD_SEARCH_HITS and _identifier_like(term)


def _require(value: str, name: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError(f"{name} is required for this action")
    return text


def _validate_public_url(url: str) -> str:
    """Refuse non-HTTP schemes, local names and private IP literals (SSRF floor).

    Pure and DNS-free: every tool boundary calls it, including the ones with
    an injected fake transport. ``resolve_public_url`` adds the DNS answers
    and the pinned address for real connections.
    """
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"only http(s) URLs are allowed, got {parsed.scheme or 'none'!r}")
    try:
        host = parsed.hostname
    except ValueError as exc:
        raise ValueError(f"invalid URL host: {exc}") from exc
    if not host:
        raise ValueError("URL has no host")
    _check_public_host(host)
    return url


class NetworkTools:
    """The public-database tool set bound to one session's cache and limits."""

    def __init__(
        self,
        *,
        transport: HttpTransport | None = None,
        cache_dir: str | Path | None = None,
        ncbi_api_key: str = "",
        ncbi_email: str = "",
        workspace: str | Path | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        min_interval_s: float = NCBI_MIN_INTERVAL_S,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        resolver: Resolver | None = None,
    ) -> None:
        self._resolver = resolver
        self._transport = transport or UrllibTransport(
            timeout_s=timeout_s, validate_ssrf=True, resolver=resolver
        )
        # Downloads may be far larger than a search response; the same injected
        # transport is reused in tests, and production gets a bigger cap.
        self._download_transport = transport or UrllibTransport(
            timeout_s=timeout_s,
            max_bytes=MAX_DOWNLOAD_BYTES,
            validate_ssrf=True,
            resolver=resolver,
        )
        self._cache = _Cache(Path(cache_dir) if cache_dir is not None else None)
        self._workspace = Path(workspace).resolve() if workspace is not None else None
        self._ncbi_api_key = ncbi_api_key.strip()
        self._ncbi_email = ncbi_email.strip()
        self._min_interval_s = max(0.0, min_interval_s)
        self._sleep = sleep
        self._clock = clock
        # One request slot per host: a throttled host never blocks another one.
        self._host_lock = threading.Lock()
        self._host_last: dict[str, float] = {}

    # -- registration ---------------------------------------------------------

    def register(self, registry: ToolRegistry) -> None:
        """Add every database tool to the session registry."""
        for spec in (
            ToolSpec(
                name="ncbi",
                description=(
                    "NCBI E-utilities: search/fetch/summary/link across pubmed, nuccore, "
                    "protein, gene, taxon, assembly, sra, biosample, clinvar, gds."
                ),
                effect=ToolEffect.READ,
                args_model=NcbiArgs,
                run=self.ncbi,
                parallel_safe=True,
            ),
            ToolSpec(
                name="uniprot",
                description="UniProtKB search and entry lookup (protein names, functions, sequences).",
                effect=ToolEffect.READ,
                args_model=UniprotArgs,
                run=self.uniprot,
                parallel_safe=True,
            ),
            ToolSpec(
                name="ensembl",
                description="Ensembl REST: gene lookup by symbol/id and genomic sequence.",
                effect=ToolEffect.READ,
                args_model=EnsemblArgs,
                run=self.ensembl,
                parallel_safe=True,
            ),
            ToolSpec(
                name="pdb",
                description="RCSB PDB full-text search and entry metadata.",
                effect=ToolEffect.READ,
                args_model=PdbArgs,
                run=self.pdb,
                parallel_safe=True,
            ),
            ToolSpec(
                name="kegg",
                description="KEGG REST: find/get/link pathways, genes, compounds and modules.",
                effect=ToolEffect.READ,
                args_model=KeggArgs,
                run=self.kegg,
                parallel_safe=True,
            ),
            ToolSpec(
                name="web_fetch",
                description="Fetch a public http(s) page or API response as text.",
                effect=ToolEffect.READ,
                args_model=WebFetchArgs,
                run=self.web_fetch,
                parallel_safe=True,
            ),
            ToolSpec(
                name="download",
                description=(
                    "Download a public file or a database record into the session workspace "
                    "(source=ncbi/uniprot/ensembl/pdb/kegg, or a direct url). Requires operator "
                    "approval: say what and why before calling it."
                ),
                effect=ToolEffect.NETWORK,
                args_model=DownloadArgs,
                run=self.download,
            ),
        ):
            registry.register(spec)

    # -- HTTP ----------------------------------------------------------------

    def _await_host(self, url: str) -> None:
        """Reserve this host's next request slot (§12.3).

        The slot is claimed under one lock, so parallel calls to the same host
        are spaced by ``min_interval_s`` while a call to another host never
        waits for it -- the global NCBI lock used to hold every host back.
        """
        host = urllib.parse.urlsplit(url).hostname or ""
        with self._host_lock:
            now = self._clock()
            last = self._host_last.get(host)
            wait = 0.0 if last is None else self._min_interval_s - (now - last)
            self._host_last[host] = now + max(0.0, wait)
        if wait > 0:
            self._sleep(wait)

    def _fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        body: bytes | None = None,
        content_type: str = "",
        transport: HttpTransport | None = None,
    ) -> bytes:
        key = _Cache.key(url, method, body)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        client = transport or self._transport
        attempt = 0
        while True:
            self._await_host(url)
            try:
                payload = client.request(url, method=method, body=body, content_type=content_type)
                break
            except HttpStatusError as exc:
                if exc.status not in RETRY_STATUSES or attempt >= MAX_RETRIES:
                    raise
                attempt += 1
                wait = RETRY_BACKOFF_S * attempt if exc.retry_after is None else exc.retry_after
                self._sleep(min(max(0.0, wait), MAX_RETRY_WAIT_S))
        # A 100 MB genome in the cache is a second copy nobody asked for.
        if len(payload) <= 10 * 1024 * 1024:
            self._cache.put(key, payload)
        return payload

    def _text(self, url: str, **kwargs: Any) -> str:
        return self._fetch(url, **kwargs).decode("utf-8", errors="replace")

    def _ncbi(self, endpoint: str, params: Mapping[str, str]) -> str:
        query = {**params, "tool": "loom"}
        if self._ncbi_email:
            query["email"] = self._ncbi_email
        if self._ncbi_api_key:
            query["api_key"] = self._ncbi_api_key
        url = f"{NCBI_BASE}/{endpoint}?{urllib.parse.urlencode(query)}"
        # E-utilities URLs are built here, not supplied by the model, but the
        # floor is applied to every outbound URL without exception.
        return self._text(_validate_public_url(url))

    # -- tools ---------------------------------------------------------------

    def ncbi(self, args: Mapping[str, Any]) -> ToolResult:
        action = str(args.get("action"))
        db = str(args.get("db") or "pubmed")
        try:
            if action == "search":
                term = _require(str(args.get("term") or ""), "term")
                payload = self._ncbi(
                    "esearch.fcgi",
                    {
                        "db": db,
                        "term": term,
                        "retmax": str(int(args.get("retmax") or 10)),
                        "retmode": "json",
                    },
                )
                return self._ncbi_search(db, term, payload)
            elif action == "fetch":
                ids = _require(str(args.get("ids") or ""), "ids")
                payload = self._ncbi(
                    "efetch.fcgi",
                    {
                        "db": db,
                        "id": ids,
                        "rettype": str(args.get("rettype") or "fasta"),
                        "retmode": str(args.get("retmode") or "text"),
                    },
                )
            elif action == "summary":
                ids = _require(str(args.get("ids") or ""), "ids")
                payload = self._ncbi("esummary.fcgi", {"db": db, "id": ids, "retmode": "json"})
            else:
                ids = _require(str(args.get("ids") or ""), "ids")
                payload = self._ncbi(
                    "elink.fcgi",
                    {
                        "dbfrom": str(args.get("dbfrom") or db),
                        "db": db,
                        "id": ids,
                        "retmode": "json",
                    },
                )
        except (RuntimeError, ValueError) as exc:
            return ToolResult(ok=False, error=f"ncbi {action}: {exc}")
        key = str(args.get("ids") or args.get("term") or "")
        return ToolResult(
            ok=True,
            output=_external("ncbi", f"{db} {action} {key}", payload),
            summary=f"ncbi {action} db={db}: {len(payload)} characters",
            data={"source": "ncbi", "action": action, "db": db},
        )

    def _ncbi_search(self, db: str, term: str, payload: str) -> ToolResult:
        """One esearch answer with its integrity line in front of the raw payload.

        NCBI maps a term onto its own vocabulary and can drop a phrase it does
        not recognise: the count then belongs to a different query, so a
        degraded search is a failed step, never a valid result (§6).
        """
        facts = _esearch_facts(payload)
        label = f"NCBI search {db}"
        if facts is None:
            block = (
                f"{label}: the response is not esearch JSON, so the count and the "
                "query translation are unknown."
            )
            return ToolResult(
                ok=True,
                output=f"{block}\n{_external('ncbi', f'{db} search {term}', payload)}",
                summary=f"ncbi search db={db}: unparsed response, {len(payload)} characters",
                data={"source": "ncbi", "action": "search", "db": db},
            )
        count, translation, dropped = facts
        broad = bool(not dropped and _too_broad(count, term))
        block = _search_integrity(label, term, count, translation, dropped, broad=broad)
        data: dict[str, Any] = {
            "source": "ncbi",
            "action": "search",
            "db": db,
            "count": count,
            "querytranslation": translation,
            "dropped_terms": list(dropped),
        }
        if dropped:
            parsed = json.loads(payload)
            raw_ids = parsed["esearchresult"].get("idlist") or []
            data["ids"] = [str(item) for item in raw_ids] if isinstance(raw_ids, list) else []
            data["results_are_not_relevant"] = True
            return ToolResult(
                ok=False,
                error_code="query_degraded",
                error=block,
                summary=f"ncbi search db={db}: query degraded, dropped {', '.join(dropped)}",
                data=data,
            )
        if broad:
            data["warning"] = block
        return ToolResult(
            ok=True,
            output=f"{block}\n{_external('ncbi', f'{db} search {term}', payload)}",
            summary=f"ncbi search db={db}: {count if count is not None else '?'} hit(s)",
            data=data,
        )

    def uniprot(self, args: Mapping[str, Any]) -> ToolResult:
        action = str(args.get("action"))
        try:
            if action == "search":
                query = _require(str(args.get("query") or ""), "query")
                size = max(1, min(int(args.get("size") or 5), 25))
                url = "https://rest.uniprot.org/uniprotkb/search?" + urllib.parse.urlencode(
                    {"query": query, "format": "json", "size": size}
                )
            else:
                accession = _require(str(args.get("accession") or ""), "accession")
                url = f"https://rest.uniprot.org/uniprotkb/{urllib.parse.quote(accession)}.json"
            payload = self._text(url)
        except (RuntimeError, ValueError) as exc:
            return ToolResult(ok=False, error=f"uniprot {action}: {exc}")
        key = str(args.get("accession") or args.get("query") or "")
        return ToolResult(
            ok=True,
            output=_external("uniprot", f"{action} {key}", payload),
            summary=f"uniprot {action}: {len(payload)} characters",
            data={"source": "uniprot", "action": action},
        )

    def ensembl(self, args: Mapping[str, Any]) -> ToolResult:
        action = str(args.get("action"))
        species = str(args.get("species") or "homo_sapiens")
        try:
            if action == "lookup":
                symbol = _require(str(args.get("symbol") or ""), "symbol")
                url = (
                    f"https://rest.ensembl.org/lookup/symbol/{urllib.parse.quote(species)}/"
                    f"{urllib.parse.quote(symbol)}?content-type=application/json"
                )
            else:
                identifier = _require(str(args.get("identifier") or ""), "identifier")
                url = (
                    f"https://rest.ensembl.org/sequence/id/{urllib.parse.quote(identifier)}"
                    "?content-type=text/plain"
                )
            payload = self._text(url)
        except (RuntimeError, ValueError) as exc:
            return ToolResult(ok=False, error=f"ensembl {action}: {exc}")
        key = str(args.get("symbol") or args.get("identifier") or "")
        return ToolResult(
            ok=True,
            output=_external("ensembl", f"{species} {key}", payload),
            summary=f"ensembl {action} {species}: {len(payload)} characters",
            data={"source": "ensembl", "action": action, "species": species},
        )

    def pdb(self, args: Mapping[str, Any]) -> ToolResult:
        action = str(args.get("action"))
        try:
            if action == "search":
                query = _require(str(args.get("query") or ""), "query")
                rows = max(1, min(int(args.get("rows") or 10), 50))
                body = json.dumps(
                    {
                        "query": {
                            "type": "terminal",
                            "service": "full_text",
                            "parameters": {"value": query},
                        },
                        "return_type": "entry",
                        "request_options": {"paginate": {"start": 0, "rows": rows}},
                    }
                ).encode("utf-8")
                payload = self._text(
                    "https://search.rcsb.org/rcsbsearch/v2/query",
                    method="POST",
                    body=body,
                    content_type="application/json",
                )
            else:
                pdb_id = _require(str(args.get("pdb_id") or ""), "pdb_id").upper()
                payload = self._text(
                    f"https://data.rcsb.org/rest/v1/core/entry/{urllib.parse.quote(pdb_id)}"
                )
        except (RuntimeError, ValueError) as exc:
            return ToolResult(ok=False, error=f"pdb {action}: {exc}")
        key = str(args.get("pdb_id") or args.get("query") or "")
        return ToolResult(
            ok=True,
            output=_external("pdb", f"{action} {key}", payload),
            summary=f"pdb {action}: {len(payload)} characters",
            data={"source": "pdb", "action": action},
        )

    def kegg(self, args: Mapping[str, Any]) -> ToolResult:
        action = str(args.get("action"))
        database = str(args.get("database") or "genes").strip("/")
        try:
            if action == "find":
                query = _require(str(args.get("query") or ""), "query")
                url = f"https://rest.kegg.jp/find/{urllib.parse.quote(database)}/{urllib.parse.quote(query)}"
            elif action == "get":
                entries = _require(str(args.get("entries") or ""), "entries")
                url = f"https://rest.kegg.jp/get/{urllib.parse.quote(entries)}"
            else:
                target = str(args.get("target") or "pathway").strip("/")
                url = f"https://rest.kegg.jp/link/{urllib.parse.quote(target)}/{urllib.parse.quote(database)}"
            payload = self._text(url)
        except (RuntimeError, ValueError) as exc:
            return ToolResult(ok=False, error=f"kegg {action}: {exc}")
        key = str(args.get("query") or args.get("entries") or args.get("target") or "")
        return ToolResult(
            ok=True,
            output=_external("kegg", f"{database} {action} {key}", payload),
            summary=f"kegg {action}: {len(payload)} characters",
            data={"source": "kegg", "action": action},
        )

    def web_fetch(self, args: Mapping[str, Any]) -> ToolResult:
        try:
            url = _validate_public_url(str(args.get("url") or ""))
            payload = self._text(url)
        except (RuntimeError, ValueError) as exc:
            return ToolResult(ok=False, error=f"web_fetch: {exc}")
        limit = max(500, min(int(args.get("max_chars") or MAX_TEXT_CHARS), MAX_TEXT_CHARS))
        text = payload[:limit]
        return ToolResult(
            ok=True,
            output=_external("web", url, text),
            summary=f"web_fetch {urllib.parse.urlsplit(url).hostname}: {len(text)} characters",
            data={"source": "web", "url": url},
        )

    def _download_url(self, source: str, args: Mapping[str, Any]) -> str:
        """Build a download URL for a database record (the operator approves it)."""
        identifier = _require(str(args.get("identifier") or ""), "identifier")
        fmt = str(args.get("fmt") or "").strip()
        quoted = urllib.parse.quote(identifier, safe=",")
        if source == "ncbi":
            params = {
                "db": str(args.get("db") or "nuccore"),
                "id": identifier,
                "rettype": str(args.get("rettype") or "fasta"),
                "retmode": "text",
                "tool": "loom",
            }
            if self._ncbi_email:
                params["email"] = self._ncbi_email
            if self._ncbi_api_key:
                params["api_key"] = self._ncbi_api_key
            return f"{NCBI_BASE}/efetch.fcgi?{urllib.parse.urlencode(params)}"
        if source == "uniprot":
            return (
                f"https://rest.uniprot.org/uniprotkb/{quoted}.{urllib.parse.quote(fmt or 'fasta')}"
            )
        if source == "ensembl":
            content_type = "text/x-fasta" if (fmt or "fasta") == "fasta" else "text/plain"
            return f"https://rest.ensembl.org/sequence/id/{quoted}?content-type={content_type}"
        if source == "pdb":
            return (
                "https://files.rcsb.org/download/"
                f"{quoted.upper()}.{urllib.parse.quote(fmt or 'pdb')}"
            )
        if source == "kegg":
            return f"https://rest.kegg.jp/get/{quoted}"
        raise ValueError(f"unknown download source {source!r}")

    def download(self, args: Mapping[str, Any]) -> ToolResult:
        try:
            source = str(args.get("source") or "url")
            if source == "url":
                url = _validate_public_url(_require(str(args.get("url") or ""), "url"))
            else:
                url = _validate_public_url(self._download_url(source, args))
            raw_path = str(args.get("path") or "").strip()
            path = Path(raw_path)
            if not raw_path or path.is_absolute() or ".." in path.parts:
                raise ValueError("path must be relative and stay inside the workspace")
            limit_mb = max(1, min(int(args.get("max_mb") or 100), 500))
            payload = self._fetch(url, transport=self._download_transport)
        except (RuntimeError, ValueError) as exc:
            return ToolResult(ok=False, error=f"download: {exc}")
        if len(payload) > limit_mb * 1024 * 1024:
            return ToolResult(ok=False, error=f"download: file is larger than {limit_mb} MB")
        if self._workspace is None:
            return ToolResult(ok=False, error="download: the session workspace is not configured")
        target = (self._workspace / path).resolve()
        if target != self._workspace and self._workspace not in target.parents:
            return ToolResult(ok=False, error="download: path escapes the workspace")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_suffix(target.suffix + ".tmp")
            temporary.write_bytes(payload)
            temporary.replace(target)
        except OSError as exc:
            return ToolResult(ok=False, error=f"download: cannot write {raw_path}: {exc}")
        digest = hashlib.sha256(payload).hexdigest()
        return ToolResult(
            ok=True,
            output=f"downloaded {url} -> {raw_path} ({len(payload)} bytes, sha256 {digest})",
            summary=f"download {raw_path}: {len(payload)} bytes",
            data={"source": "download", "url": url, "path": raw_path, "sha256": digest},
            artifacts=(raw_path,),
        )
