"""SSRF floor for agent-supplied reference locators (#plan-32).

The agent's ``pin_reference`` accepts a URL locator that is downloaded by
``loom.registry.fetch``. A private literal, a cloud-metadata name, or a public
name answering with a private IP must be refused before a fetcher is called
and before the registry is appended. Local files (and ``file://`` downloads)
keep working for the admin/local scenarios.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

from loom.agent.tools.base import ToolDispatcher, ToolRegistry
from loom.agent.tools.references import ReferenceTools
from loom.registry.references import load_references

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "references" / "registry.yaml"
CURATED = len(load_references(REGISTRY))

_PRIVATE_LOCATORS = (
    "http://2130706433/reference.fa",
    "http://169.254.169.254/latest/meta-data/iam/security-credentials/",
    "http://metadata.google.internal/computeMetadata/v1/",
    "http://127.0.0.1/reference.fa",
)


def _registry_copy(tmp_path: Path) -> Path:
    target = tmp_path / "registry.yaml"
    target.write_text(REGISTRY.read_text(encoding="utf-8"), encoding="utf-8")
    return target


def _resolver(*addresses: str):
    """A getaddrinfo stand-in answering every name with the given public IPs."""
    answers: Sequence[tuple[Any, ...]] = tuple(
        (2, 1, 6, "", (address, 443)) for address in addresses
    )

    def resolve(host: str, port: int, **kwargs: Any) -> Sequence[tuple[Any, ...]]:
        return answers

    return resolve


def _tools(
    registry_path: Path,
    *,
    fetcher: object = None,
    resolver: object = None,
    workspace: Path | None = None,
) -> tuple[ToolDispatcher, ToolRegistry]:
    extra: dict[str, Any] = {}
    if resolver is not None:
        extra["resolver"] = resolver
    tools = ReferenceTools(
        registry_path=registry_path,
        workspace=workspace,
        fetcher=fetcher,  # type: ignore[arg-type]
        **extra,
    )
    registry = ToolRegistry()
    tools.register(registry)
    return ToolDispatcher(), registry


@pytest.mark.parametrize("locator", _PRIVATE_LOCATORS)
def test_private_locator_is_refused_without_a_download(tmp_path: Path, locator: str) -> None:
    """Every private/internal spelling is refused before the fetcher runs."""
    calls: list[str] = []

    def fetcher(url: str, dest: str | Path) -> None:
        calls.append(url)
        Path(dest).write_bytes(b"secret bytes")

    registry_path = _registry_copy(tmp_path)
    dispatcher, registry = _tools(registry_path, fetcher=fetcher)

    result = dispatcher.run(
        registry.get("pin_reference"),
        {"organism": "Unknown", "assembly": "X", "locator": locator},
    )

    assert result.ok is False
    assert "locator" in (result.error or "")
    assert calls == []  # not one byte fetched
    assert len(load_references(registry_path)) == CURATED  # no half-registered entry


def test_a_public_name_answering_with_a_private_ip_is_refused(tmp_path: Path) -> None:
    """DNS answers are checked too: a public name must not hide a private host."""
    calls: list[str] = []

    def fetcher(url: str, dest: str | Path) -> None:
        calls.append(url)
        Path(dest).write_bytes(b"secret bytes")

    registry_path = _registry_copy(tmp_path)
    dispatcher, registry = _tools(registry_path, fetcher=fetcher, resolver=_resolver("10.0.0.5"))

    result = dispatcher.run(
        registry.get("pin_reference"),
        {
            "organism": "Unknown",
            "assembly": "X",
            "locator": "https://public.example.org/ref.fa",
        },
    )

    assert result.ok is False
    assert calls == []
    assert len(load_references(registry_path)) == CURATED


def test_a_public_locator_with_fake_dns_and_fetcher_is_pinned(tmp_path: Path) -> None:
    """A genuinely public locator still passes with injected DNS and transport."""
    payload = b">chr1\nACGT\n"
    calls: list[str] = []

    def fetcher(url: str, dest: str | Path) -> None:
        calls.append(url)
        Path(dest).write_bytes(payload)

    registry_path = _registry_copy(tmp_path)
    dispatcher, registry = _tools(
        registry_path, fetcher=fetcher, resolver=_resolver("93.184.216.34")
    )
    url = "https://public.example.org/ref.fa"

    result = dispatcher.run(
        registry.get("pin_reference"),
        {"organism": "Unknown", "assembly": "X", "locator": url},
    )

    assert result.ok is True, result.error
    assert calls == [url]
    assert result.data["sha256"] == hashlib.sha256(payload).hexdigest()


def test_a_local_file_still_pins_without_any_download(tmp_path: Path) -> None:
    """The in-workspace file scenario is untouched by the SSRF gate."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reference = workspace / "local.fa"
    reference.write_bytes(b">chr1\nTTTT\n")
    calls: list[str] = []

    def fetcher(url: str, dest: str | Path) -> None:
        calls.append(url)

    registry_path = _registry_copy(tmp_path)
    dispatcher, registry = _tools(registry_path, fetcher=fetcher, workspace=workspace)

    result = dispatcher.run(
        registry.get("pin_reference"),
        {"organism": "Unknown", "assembly": "X", "file": "local.fa"},
    )

    assert result.ok is True, result.error
    assert calls == []
    assert result.data["sha256"] == hashlib.sha256(reference.read_bytes()).hexdigest()


def test_safe_download_refuses_a_private_url_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fetch-level seam refuses a private URL before any socket is opened."""

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a private URL must not touch the network")

    monkeypatch.setattr("loom.agent.tools.network.socket.getaddrinfo", forbidden)
    from loom.registry.fetch import safe_download

    with pytest.raises(ValueError):
        safe_download("http://169.254.169.254/latest/meta-data/", tmp_path / "secret")


def test_safe_download_keeps_file_urls_working(tmp_path: Path) -> None:
    """``file://`` stays a local/admin download, never an SSRF check."""
    source = tmp_path / "local.fa"
    source.write_bytes(b">chr1\nGGGG\n")
    from loom.registry.fetch import safe_download

    target = safe_download(source.as_uri(), tmp_path / "copy.fa")

    assert target.read_bytes() == source.read_bytes()


def test_safe_download_streams_a_public_url_through_the_pinned_opener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default fetcher uses the pinned opener and passes the resolver down."""
    payload = b"x" * 4096
    seen: dict[str, Any] = {}

    def fake_open(url: str, *, resolver: object = None, timeout_s: float = 0) -> BytesIO:
        seen["url"] = url
        seen["resolver"] = resolver
        return BytesIO(payload)

    monkeypatch.setattr("loom.agent.tools.network.open_public_url", fake_open)
    from loom.registry.fetch import safe_download

    resolver = _resolver("93.184.216.34")
    url = "https://public.example.org/ref.fa"
    target = safe_download(url, tmp_path / "streamed.fa", resolver=resolver)

    assert target.read_bytes() == payload
    assert seen == {"url": url, "resolver": resolver}


def test_open_public_url_refuses_a_private_url() -> None:
    """The pinned opener seam itself refuses an internal address."""
    from loom.agent.tools.network import open_public_url

    with pytest.raises(ValueError):
        open_public_url("http://127.0.0.1/secret")
