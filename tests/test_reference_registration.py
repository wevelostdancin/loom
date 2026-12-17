"""pin_reference registers a reference the registry does not hold yet (audit A8).

A session that brings its own genome assembly had no way to pin it: the tool
could only hash one of the curated registry entries, and a file in the session
workspace was outside the declared read roots. These tests pin the new
contract: a workspace-relative file registers a new entry (with its params) and
pins it in one call, the registry's comments and curated entries survive, and
the ambiguity and read-root refusals are unchanged.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.agent.tools.base import ToolDispatcher, ToolRegistry
from loom.agent.tools.references import ReferenceTools
from loom.registry.fetch import sha256_file
from loom.registry.references import PLACEHOLDER_SHA256, load_references

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "references" / "registry.yaml"
#: The curated entries the stub registry ships (the three hardcoded references).
CURATED = 3


def _registry_copy(tmp_path: Path) -> Path:
    target = tmp_path / "registry.yaml"
    target.write_text(REGISTRY.read_text(encoding="utf-8"), encoding="utf-8")
    return target


def _tools(
    registry_path: Path,
    *,
    read_roots: tuple[Path, ...] = (),
    workspace: Path | None = None,
    fetcher: object = None,
    resolver: object = None,
) -> tuple[ToolDispatcher, ToolRegistry]:
    extra: dict[str, object] = {}
    if resolver is not None:
        extra["resolver"] = resolver
    tools = ReferenceTools(
        registry_path=registry_path,
        read_roots=read_roots,
        workspace=workspace,
        fetcher=fetcher,  # type: ignore[arg-type]
        **extra,
    )
    registry = ToolRegistry()
    tools.register(registry)
    return ToolDispatcher(), registry


def _entry(registry_path: Path, organism: str) -> object:
    return next(entry for entry in load_references(registry_path) if entry.organism == organism)


def test_a_workspace_file_registers_and_pins_a_new_reference(tmp_path: Path) -> None:
    registry_path = _registry_copy(tmp_path)
    workspace = tmp_path / "workspace"
    (workspace / "genomes").mkdir(parents=True)
    reference = workspace / "genomes" / "maize.fa"
    reference.write_text(">chr1\nACGT\n", encoding="utf-8")
    # No read root at all: only the workspace is readable, which is exactly the
    # session file the tool could not reach before.
    dispatcher, registry = _tools(registry_path, workspace=workspace)

    result = dispatcher.run(
        registry.get("pin_reference"),
        {
            "organism": "Zea_mays",
            "assembly": "B73-REFERENCE-NAM-5.0",
            "source_release": "v5",
            "source": "local",
            "file": "genomes/maize.fa",
            "params": {"fasta": "genomes/maize.fa"},
        },
    )

    assert result.ok is True, result.error
    assert result.data["registered"] is True
    assert result.data["sha256"] == sha256_file(reference)
    entries = load_references(registry_path)
    assert len(entries) == CURATED + 1
    maize = _entry(registry_path, "Zea_mays")
    assert maize.assembly == "B73-REFERENCE-NAM-5.0"
    assert maize.source == "local"
    assert maize.source_release == "v5"
    assert maize.params == {"fasta": "genomes/maize.fa"}
    assert maize.locator == str(reference.resolve())
    assert maize.sha256 == sha256_file(reference)
    assert maize.sha256 != PLACEHOLDER_SHA256
    assert maize.pinned_from == str(reference.resolve())
    # Registration appends: the file's documentation and the curated entries
    # are still there, so the registry stays a curated document.
    text = registry_path.read_text(encoding="utf-8")
    assert text.startswith("# references/registry.yaml")
    assert text.index("- organism: Oryza_sativa") < text.index("- organism: Zea_mays")


def test_a_locator_registers_a_reference_and_is_downloaded_once(tmp_path: Path) -> None:
    registry_path = _registry_copy(tmp_path)
    payload = b">chr1\nACGT\n"
    downloads: list[str] = []

    def fetcher(url: str, destination: str | Path) -> None:
        downloads.append(url)
        Path(destination).write_bytes(payload)

    def resolver(host: str, port: int, **kwargs: object) -> list[tuple[object, ...]]:
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    dispatcher, registry = _tools(registry_path, fetcher=fetcher, resolver=resolver)
    url = "https://example.org/references/b73.tar.gz"

    result = dispatcher.run(
        registry.get("pin_reference"),
        {"organism": "Zea_mays", "assembly": "B73", "locator": url},
    )

    assert result.ok is True, result.error
    assert downloads == [url]
    maize = _entry(registry_path, "Zea_mays")
    assert maize.locator == url
    assert maize.source == "custom"
    assert maize.source_release == "v1"
    assert maize.pinned_from == url
    assert maize.sha256 == result.data["sha256"]


def test_params_are_persisted_with_the_new_digest(tmp_path: Path) -> None:
    registry_path = _registry_copy(tmp_path)
    reference = tmp_path / "irgsp.fa"
    reference.write_text(">chr1\nACGT\n", encoding="utf-8")
    dispatcher, registry = _tools(registry_path, read_roots=(tmp_path,))

    result = dispatcher.run(
        registry.get("pin_reference"),
        {
            "organism": "Oryza_sativa",
            "assembly": "IRGSP-1.0",
            "file": str(reference),
            "params": {"fasta": "genome.fa", "gtf": "annotation.gtf"},
        },
    )

    assert result.ok is True, result.error
    assert result.data["params"] == {"fasta": "genome.fa", "gtf": "annotation.gtf"}
    rice = _entry(registry_path, "Oryza_sativa")
    assert rice.params == {"fasta": "genome.fa", "gtf": "annotation.gtf"}
    assert rice.sha256 == sha256_file(reference)
    assert rice.locator == str(reference)
    # The curated identity is untouched: the pin edits the entry, not its name.
    assert rice.source == "Ensembl Plants"
    assert rice.source_release == "release 59"
    assert len(load_references(registry_path)) == CURATED


@pytest.mark.parametrize(
    "args",
    [
        {"organism": "Unknown", "assembly": "X"},
        {"organism": "Unknown", "assembly": "X", "file": "missing.fa"},
    ],
)
def test_an_identity_without_readable_bytes_is_still_refused(
    tmp_path: Path, args: dict[str, str]
) -> None:
    registry_path = _registry_copy(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    dispatcher, registry = _tools(registry_path, workspace=workspace)

    result = dispatcher.run(registry.get("pin_reference"), args)

    assert result.ok is False
    assert "unknown reference" in (result.error or "")
    # A refusal never registers a half-known entry.
    assert len(load_references(registry_path)) == CURATED


def test_a_file_outside_the_workspace_is_refused(tmp_path: Path) -> None:
    registry_path = _registry_copy(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    reference = elsewhere / "x.fa"
    reference.write_text(">chr1\nACGT\n", encoding="utf-8")
    dispatcher, registry = _tools(registry_path, workspace=workspace)

    result = dispatcher.run(
        registry.get("pin_reference"),
        {"organism": "Unknown", "assembly": "X", "file": str(reference)},
    )

    assert result.ok is False
    assert "outside the declared read roots" in (result.error or "")
    assert len(load_references(registry_path)) == CURATED
