"""pin_reference must not guess between two builds of the same reference."""

from __future__ import annotations

from pathlib import Path

from loom.agent.tools.base import ToolDispatcher, ToolRegistry
from loom.agent.tools.references import ReferenceTools

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "references" / "registry.yaml"


def _ambiguous_registry(tmp_path: Path) -> Path:
    text = REGISTRY.read_text(encoding="utf-8")
    duplicate = (
        "- organism: Oryza_sativa\n"
        "  assembly: IRGSP-1.0\n"
        "  source: Ensembl Plants\n"
        '  source_release: "release 60"\n'
        "  sha256: PLACEHOLDER\n"
        "  locator: null\n"
        "  annotation_quality: high\n"
    )
    target = tmp_path / "registry.yaml"
    target.write_text(text + duplicate, encoding="utf-8")
    return target


def _dispatcher(registry_path: Path, tmp_path: Path) -> tuple[ToolDispatcher, ToolRegistry]:
    tools = ReferenceTools(registry_path=registry_path, read_roots=(tmp_path,))
    registry = ToolRegistry()
    tools.register(registry)
    return ToolDispatcher(), registry


def test_two_releases_of_one_assembly_are_refused_without_a_release(tmp_path: Path) -> None:
    registry_path = _ambiguous_registry(tmp_path)
    dispatcher, registry = _dispatcher(registry_path, tmp_path)

    result = dispatcher.run(
        registry.get("pin_reference"),
        {"organism": "Oryza_sativa", "assembly": "IRGSP-1.0"},
    )

    assert not result.ok
    assert "ambiguous reference" in (result.error or "")
    assert "release 59" in (result.error or "")
    assert "release 60" in (result.error or "")


def test_the_release_disambiguates_the_pin(tmp_path: Path) -> None:
    registry_path = _ambiguous_registry(tmp_path)
    reference = tmp_path / "irgsp.fa"
    reference.write_text(">chr1\nACGT\n", encoding="utf-8")
    dispatcher, registry = _dispatcher(registry_path, tmp_path)

    result = dispatcher.run(
        registry.get("pin_reference"),
        {
            "organism": "Oryza_sativa",
            "assembly": "IRGSP-1.0",
            "source_release": "release 59",
            "file": str(reference),
        },
    )

    assert result.ok
    assert result.data["sha256"]
