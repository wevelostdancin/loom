"""Tests for the reference registry (tech-spec §6.5, §17)."""

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from loom.registry.loader import ReferenceKey
from loom.registry.references import (
    PLACEHOLDER_SHA256,
    ReferenceEntry,
    find_reference,
    load_references,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTRY_PATH = REPO_ROOT / "references" / "registry.yaml"

RICE_KEY = ReferenceKey(
    organism="Oryza_sativa",
    assembly="IRGSP-1.0",
    source="Ensembl Plants",
    source_release="release 59",
)


def _write_registry(tmp_path: Path, entries: list[dict]) -> Path:
    path = tmp_path / "registry.yaml"
    path.write_text(yaml.safe_dump(entries), encoding="utf-8")
    return path


def _valid_entry(**overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "organism": "Oryza_sativa",
        "assembly": "IRGSP-1.0",
        "source": "Ensembl Plants",
        "source_release": "release 59",
        "sha256": "a" * 64,
        "annotation_quality": "high",
    }
    entry.update(overrides)
    return entry


class TestLoadReferences:
    def test_real_registry_has_stub_entries(self) -> None:
        with pytest.warns(UserWarning, match="PLACEHOLDER"):
            references = load_references(REGISTRY_PATH)
        assert len(references) == 3
        assert {r.organism for r in references} == {
            "Oryza_sativa",
            "Solanum_lycopersicum",
            "SILVA",
        }
        assert all(r.sha256 == PLACEHOLDER_SHA256 for r in references)

    def test_top_level_must_be_list(self, tmp_path: Path) -> None:
        path = tmp_path / "registry.yaml"
        path.write_text("organism: Oryza_sativa\n", encoding="utf-8")
        with pytest.raises(ValueError, match="YAML list"):
            load_references(path)

    def test_malformed_yaml_is_a_value_error(self, tmp_path: Path) -> None:
        """A hand-edited registry is a config problem, not a parser traceback."""
        path = tmp_path / "registry.yaml"
        path.write_text("- organism: [unclosed\n", encoding="utf-8")
        with pytest.raises(ValueError, match="invalid YAML"):
            load_references(path)

    def test_duplicate_4key_raises(self, tmp_path: Path) -> None:
        entry = _valid_entry()
        path = _write_registry(tmp_path, [entry, dict(entry)])
        with pytest.raises(ValueError, match="duplicate reference 4-key"):
            load_references(path)

    def test_invalid_sha256_raises(self, tmp_path: Path) -> None:
        path = _write_registry(tmp_path, [_valid_entry(sha256="not-a-hash")])
        with pytest.raises(ValidationError, match="sha256"):
            load_references(path)

    def test_short_hex_sha256_raises(self, tmp_path: Path) -> None:
        path = _write_registry(tmp_path, [_valid_entry(sha256="ab" * 10)])
        with pytest.raises(ValidationError, match="sha256"):
            load_references(path)

    def test_real_sha256_accepted_without_warning(self, tmp_path: Path) -> None:
        import warnings

        path = _write_registry(tmp_path, [_valid_entry()])
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            references = load_references(path)
        assert references[0].sha256 == "a" * 64

    def test_invalid_annotation_quality_raises(self, tmp_path: Path) -> None:
        path = _write_registry(tmp_path, [_valid_entry(annotation_quality="best")])
        with pytest.raises(ValidationError, match="annotation_quality"):
            load_references(path)

    def test_unknown_field_raises(self, tmp_path: Path) -> None:
        path = _write_registry(tmp_path, [_valid_entry(typo_field=1)])
        with pytest.raises(ValidationError, match="typo_field"):
            load_references(path)


class TestFindReference:
    def test_found_by_4key(self) -> None:
        references = load_references(REGISTRY_PATH)
        found = find_reference(references, RICE_KEY)
        assert found is not None
        assert found.organism == "Oryza_sativa"
        assert found.assembly == "IRGSP-1.0"

    def test_not_found_returns_none(self) -> None:
        references = load_references(REGISTRY_PATH)
        missing = ReferenceKey(
            organism="Homo_sapiens",
            assembly="GRCh38",
            source="Ensembl",
            source_release="release 110",
        )
        assert find_reference(references, missing) is None

    def test_partial_key_mismatch_returns_none(self) -> None:
        references = load_references(REGISTRY_PATH)
        wrong_release = ReferenceKey(
            organism="Oryza_sativa",
            assembly="IRGSP-1.0",
            source="Ensembl Plants",
            source_release="release 58",
        )
        assert find_reference(references, wrong_release) is None


class TestReferenceEntryKey:
    def test_key_reuses_reference_key_model(self) -> None:
        entry = ReferenceEntry.model_validate(_valid_entry())
        assert entry.key == RICE_KEY
