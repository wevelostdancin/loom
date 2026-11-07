"""Tests for reference pinning: `loom references pin` / `loom references verify` (Task 9).

All fixtures are local files or a mock download transport — no network I/O.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from loom.cli.main import app
from loom.registry.fetch import sha256_file
from loom.registry.references import hash_tree, load_references

runner = CliRunner()

NAME = "Oryza_sativa/IRGSP-1.0"


def _entry(**overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "organism": "Oryza_sativa",
        "assembly": "IRGSP-1.0",
        "source": "Ensembl Plants",
        "source_release": "release 59",
        "sha256": "PLACEHOLDER",
        "annotation_quality": "high",
    }
    entry.update(overrides)
    return entry


def _write_registry(tmp_path: Path, entries: list[dict[str, object]]) -> Path:
    registry = tmp_path / "registry.yaml"
    registry.write_text(yaml.safe_dump(entries), encoding="utf-8")
    return registry


def _load_entry(registry: Path) -> dict[str, object]:
    data = yaml.safe_load(registry.read_text(encoding="utf-8"))
    assert isinstance(data, list)
    return data[0]


class TestPinFile:
    def test_pin_file_computes_sha256_and_updates_registry(self, tmp_path: Path) -> None:
        """`pin NAME --file P` hashes P and writes sha256 + pin metadata, comments intact."""
        registry = tmp_path / "registry.yaml"
        registry.write_text(
            "# keep this comment\n"
            "- organism: Oryza_sativa\n"
            "  assembly: IRGSP-1.0\n"
            "  source: Ensembl Plants\n"
            '  source_release: "release 59"\n'
            "  sha256: PLACEHOLDER\n"
            "  annotation_quality: high\n"
            "  locator: null\n"
            "  params: {}\n",
            encoding="utf-8",
        )
        archive = tmp_path / "irgsp-1.0.tar.gz"
        archive.write_bytes(b"reference archive bytes")

        result = runner.invoke(
            app,
            ["references", "pin", NAME, "--registry", str(registry), "--file", str(archive)],
        )
        assert result.exit_code == 0, result.output

        entry = _load_entry(registry)
        assert entry["sha256"] == sha256_file(archive)
        assert entry["locator"] == str(archive)
        assert entry["pinned_from"] == str(archive)
        assert entry["pinned_at"]  # ISO date recorded
        assert "# keep this comment" in registry.read_text(encoding="utf-8")
        # the updated registry still loads through the real schema
        loaded = load_references(registry)
        assert loaded[0].sha256 == sha256_file(archive)

    def test_pin_all_hashes_local_file_and_directory_locators(self, tmp_path: Path) -> None:
        """`pin --all` computes checksums for local locators without downloading."""
        archive = tmp_path / "ref.tar.gz"
        archive.write_bytes(b"archive bytes")
        tree = tmp_path / "refdir"
        tree.mkdir()
        (tree / "genome.fa").write_text(">chr1\nACGT\n", encoding="utf-8")
        registry = _write_registry(
            tmp_path,
            [
                _entry(locator=str(archive)),
                _entry(
                    organism="Solanum_lycopersicum",
                    assembly="SL4.0",
                    locator=str(tree),
                ),
            ],
        )

        result = runner.invoke(app, ["references", "pin", "--all", "--registry", str(registry)])
        assert result.exit_code == 0, result.output

        entries = yaml.safe_load(registry.read_text(encoding="utf-8"))
        assert entries[0]["sha256"] == sha256_file(archive)
        assert entries[1]["sha256"] == hash_tree(tree)

    def test_pin_requires_name_or_all(self, tmp_path: Path) -> None:
        registry = _write_registry(tmp_path, [_entry()])
        result = runner.invoke(app, ["references", "pin", "--registry", str(registry)])
        assert result.exit_code == 1
        assert "--all" in result.output

    def test_pin_unknown_name_reports_known_references(self, tmp_path: Path) -> None:
        registry = _write_registry(tmp_path, [_entry()])
        result = runner.invoke(app, ["references", "pin", "Nope/Nope", "--registry", str(registry)])
        assert result.exit_code == 1
        assert "unknown reference" in result.output
        assert NAME in result.output


class TestPinUrl:
    def test_pin_url_downloads_via_transport_and_pins(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A URL locator is pinned through the injected fetcher (mock transport)."""
        url = "https://example.org/ref.tar.gz"
        payload = b"downloaded reference bytes"
        seen: list[str] = []

        def fake_download(source: str, dest: str | Path) -> None:
            seen.append(source)
            Path(dest).write_bytes(payload)

        monkeypatch.setattr("loom.references.pin.download", fake_download)
        registry = _write_registry(tmp_path, [_entry(locator=url)])

        result = runner.invoke(app, ["references", "pin", NAME, "--registry", str(registry)])
        assert result.exit_code == 0, result.output

        entry = _load_entry(registry)
        assert seen == [url]
        assert entry["sha256"] == sha256_file_hash(payload)
        assert entry["pinned_from"] == url
        assert entry["locator"] == url


def sha256_file_hash(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


class TestVerify:
    def _pin(self, tmp_path: Path) -> tuple[Path, Path]:
        registry = _write_registry(tmp_path, [_entry()])
        archive = tmp_path / "ref.tar.gz"
        archive.write_bytes(b"reference bytes")
        result = runner.invoke(
            app,
            ["references", "pin", NAME, "--registry", str(registry), "--file", str(archive)],
        )
        assert result.exit_code == 0, result.output
        return registry, archive

    def test_verify_matching_checksum_exits_zero(self, tmp_path: Path) -> None:
        registry, _ = self._pin(tmp_path)
        result = runner.invoke(app, ["references", "verify", "--registry", str(registry)])
        assert result.exit_code == 0, result.output
        assert NAME in result.output

    def test_verify_mismatch_exits_one(self, tmp_path: Path) -> None:
        registry, archive = self._pin(tmp_path)
        archive.write_bytes(b"tampered bytes")
        result = runner.invoke(app, ["references", "verify", "--registry", str(registry)])
        assert result.exit_code == 1
        assert "MISMATCH" in result.output

    def test_verify_unpinned_entry_exits_one(self, tmp_path: Path) -> None:
        registry = _write_registry(tmp_path, [_entry()])
        result = runner.invoke(app, ["references", "verify", "--registry", str(registry)])
        assert result.exit_code == 1
        assert "UNPINNED" in result.output
