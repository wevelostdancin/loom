"""Tests for the local user-provided reference store (docs/pilot.md, path A)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom.explore.models import ReferenceTier
from loom.registry.fetch import sha256_file
from loom.registry.reference_local import LocalReferenceStore

GTF_LINE = 'chr1\tensembl\tgene\t1\t100\t.\t+\t.\tgene_id "g1"; gene_name "dnaA";\n'


def _reference_files(tmp_path: Path, seqid: str = "chr1") -> tuple[Path, Path]:
    fasta = tmp_path / "ecoli.fa"
    fasta.write_text(">chr1\nACGTACGTACGT\n", encoding="utf-8")
    annotation = tmp_path / "ecoli.gtf"
    annotation.write_text(GTF_LINE.replace("chr1", seqid), encoding="utf-8")
    return fasta, annotation


def _register(store: LocalReferenceStore, fasta: Path, annotation: Path):
    return store.register(
        organism="Escherichia coli",
        assembly="user-assembly",
        source="colleague",
        source_release="2026-10",
        fasta=fasta,
        annotation=annotation,
    )


def test_register_copies_files_and_writes_a_manifest(tmp_path: Path) -> None:
    store = LocalReferenceStore(tmp_path / "local")
    fasta, annotation = _reference_files(tmp_path)

    choice = _register(store, fasta, annotation)

    assert choice.tier is ReferenceTier.USER_PROVIDED
    assert choice.verified is True
    assert choice.sha256 == sha256_file(fasta)
    assert set(choice.params) == {"fasta", "gtf"}
    assert choice.params["fasta"].endswith("genome.fa")
    assert choice.params["gtf"].endswith("annotation.gtf")
    entry = Path(choice.local_path or "")
    assert entry.is_dir() and entry.parent == store.root
    assert len(entry.name) == 16 and int(entry.name, 16) >= 0

    manifest = json.loads((entry / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    assert manifest["fasta"]["sha256"] == sha256_file(fasta)
    assert manifest["annotation"]["sha256"] == sha256_file(annotation)
    assert Path(manifest["fasta"]["original_path"]).resolve() == fasta.resolve()
    assert Path(manifest["annotation"]["original_path"]).resolve() == annotation.resolve()
    assert manifest["created_at"]
    assert manifest["choice"]["organism"] == "Escherichia coli"
    assert (entry / "genome.fa").read_bytes() == fasta.read_bytes()
    assert (entry / "annotation.gtf").read_bytes() == annotation.read_bytes()


def test_register_is_idempotent_and_listed(tmp_path: Path) -> None:
    store = LocalReferenceStore(tmp_path / "local")
    fasta, annotation = _reference_files(tmp_path)

    first = _register(store, fasta, annotation)
    manifest_path = Path(first.local_path or "") / "manifest.json"
    before = manifest_path.read_text(encoding="utf-8")

    second = _register(store, fasta, annotation)

    assert second == first
    assert manifest_path.read_text(encoding="utf-8") == before
    assert store.list() == [first]
    assert store.get(Path(first.local_path or "").name) == first
    assert store.get("0" * 16) is None
    assert len(list(store.root.iterdir())) == 1


def test_register_refuses_a_contig_mismatch(tmp_path: Path) -> None:
    store = LocalReferenceStore(tmp_path / "local")
    fasta, annotation = _reference_files(tmp_path, seqid="scaffold_9")

    with pytest.raises(ValueError) as excinfo:
        _register(store, fasta, annotation)

    assert "scaffold_9" in str(excinfo.value)
    assert store.list() == []


def test_register_refuses_a_conflicting_digest(tmp_path: Path) -> None:
    store = LocalReferenceStore(tmp_path / "local")
    fasta, annotation = _reference_files(tmp_path)
    choice = _register(store, fasta, annotation)

    manifest_path = Path(choice.local_path or "") / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["fasta"]["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="conflicting digest"):
        _register(store, fasta, annotation)
