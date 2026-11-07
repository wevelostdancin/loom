"""pin_reference: the agent pins a reference before a plan needs it (audit A8)."""

from __future__ import annotations

from pathlib import Path

from loom.agent.tools.base import ToolDispatcher, ToolRegistry
from loom.agent.tools.references import ReferenceTools
from loom.registry.fetch import sha256_file
from loom.registry.references import PLACEHOLDER_SHA256, load_references

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "references" / "registry.yaml"


def _registry_copy(tmp_path: Path) -> Path:
    target = tmp_path / "registry.yaml"
    target.write_text(REGISTRY.read_text(encoding="utf-8"), encoding="utf-8")
    return target


def _tools(
    registry_path: Path, read_roots: tuple[Path, ...]
) -> tuple[ToolDispatcher, ToolRegistry]:
    tools = ReferenceTools(registry_path=registry_path, read_roots=read_roots)
    registry = ToolRegistry()
    tools.register(registry)
    return ToolDispatcher(), registry


def test_pin_reference_hashes_a_local_file_and_updates_the_registry(tmp_path: Path) -> None:
    registry_path = _registry_copy(tmp_path)
    reference = tmp_path / "irgsp.fa"
    reference.write_text(">chr1\nACGT\n", encoding="utf-8")
    dispatcher, registry = _tools(registry_path, (tmp_path,))

    result = dispatcher.run(
        registry.get("pin_reference"),
        {"organism": "Oryza_sativa", "assembly": "IRGSP-1.0", "file": str(reference)},
    )

    assert result.ok
    assert result.data["sha256"] == sha256_file(reference)
    entries = load_references(registry_path)
    rice = next(entry for entry in entries if entry.organism == "Oryza_sativa")
    assert rice.sha256 != PLACEHOLDER_SHA256
    assert rice.sha256 == sha256_file(reference)
    assert rice.locator == str(reference)


def test_pin_reference_refuses_an_unknown_entry(tmp_path: Path) -> None:
    registry_path = _registry_copy(tmp_path)
    dispatcher, registry = _tools(registry_path, (tmp_path,))

    result = dispatcher.run(
        registry.get("pin_reference"),
        {"organism": "Unknown", "assembly": "X", "file": str(tmp_path / "x.fa")},
    )

    assert not result.ok
    assert "unknown reference" in (result.error or "")


def test_pin_reference_refuses_a_file_outside_the_read_roots(tmp_path: Path) -> None:
    registry_path = _registry_copy(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    reference = outside / "irgsp.fa"
    reference.write_text(">chr1\nACGT\n", encoding="utf-8")
    dispatcher, registry = _tools(registry_path, (tmp_path / "allowed",))

    result = dispatcher.run(
        registry.get("pin_reference"),
        {"organism": "Oryza_sativa", "assembly": "IRGSP-1.0", "file": str(reference)},
    )

    assert not result.ok
    assert "outside the declared read roots" in (result.error or "")


def test_an_already_pinned_entry_is_reported_without_a_download(tmp_path: Path) -> None:
    registry_path = _registry_copy(tmp_path)
    reference = tmp_path / "irgsp.fa"
    reference.write_text(">chr1\nACGT\n", encoding="utf-8")
    dispatcher, registry = _tools(registry_path, (tmp_path,))
    first = dispatcher.run(
        registry.get("pin_reference"),
        {"organism": "Oryza_sativa", "assembly": "IRGSP-1.0", "file": str(reference)},
    )
    assert first.ok

    second = dispatcher.run(
        registry.get("pin_reference"),
        {"organism": "Oryza_sativa", "assembly": "IRGSP-1.0"},
    )

    assert second.ok
    assert "already pinned" in second.output
