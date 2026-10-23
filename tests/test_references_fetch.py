"""Tests for the reference data plane (§6.5): hash_tree, fetch, resolve, verify."""

from __future__ import annotations

import io
import os
import shutil
import tarfile
import zipfile
from pathlib import Path

import pytest

from loom.registry import fetch
from loom.registry.references import (
    PLACEHOLDER_SHA256,
    ReferenceEntry,
    ResolvedReference,
    hash_tree,
    resolve_reference,
    verify_registry,
)


def _entry(
    *,
    locator: str | None,
    sha256: str,
    params: dict[str, str] | None = None,
    organism: str = "Oryza_sativa",
) -> ReferenceEntry:
    return ReferenceEntry(
        organism=organism,
        assembly="IRGSP-1.0",
        source="Ensembl Plants",
        source_release="release 59",
        sha256=sha256,
        annotation_quality="high",
        locator=locator,
        params={} if params is None else params,
    )


def _write_tree(root: Path) -> None:
    (root / "sub").mkdir(parents=True)
    (root / "genome.fa").write_bytes(b">chr1\nACGT\n")
    (root / "sub" / "annotation.gtf").write_bytes(b"chr1\tsrc\tgene\t1\t10\n")


def _make_tar_gz(path: Path, files: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return path


def _make_zip(path: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as zipped:
        for name, content in files.items():
            zipped.writestr(name, content)
    return path


class TestHashTree:
    def test_deterministic_regardless_of_mtimes(self, tmp_path: Path) -> None:
        tree = tmp_path / "tree"
        _write_tree(tree)
        first = hash_tree(tree)
        os.utime(tree / "genome.fa", (1_000_000, 1_000_000))
        os.utime(tree / "sub" / "annotation.gtf", (2_000_000, 2_000_000))
        assert hash_tree(tree) == first

    def test_changed_byte_changes_hash(self, tmp_path: Path) -> None:
        tree = tmp_path / "tree"
        _write_tree(tree)
        first = hash_tree(tree)
        (tree / "genome.fa").write_bytes(b">chr1\nACGA\n")
        assert hash_tree(tree) != first

    def test_renamed_file_changes_hash(self, tmp_path: Path) -> None:
        tree = tmp_path / "tree"
        _write_tree(tree)
        first = hash_tree(tree)
        (tree / "genome.fa").rename(tree / "genome_v2.fa")
        assert hash_tree(tree) != first

    def test_symlinked_file_followed_once(self, tmp_path: Path) -> None:
        tree = tmp_path / "tree"
        _write_tree(tree)
        (tree / "alias.fa").symlink_to(tree / "genome.fa")
        linked = hash_tree(tree)
        (tree / "alias.fa").unlink()
        (tree / "alias.fa").write_bytes((tree / "genome.fa").read_bytes())
        assert hash_tree(tree) == linked

    def test_non_directory_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="expects a directory"):
            hash_tree(tmp_path / "missing")


class TestDirectoryReference:
    def test_matching_hash_resolves_and_maps_params(self, tmp_path: Path) -> None:
        tree = tmp_path / "rice"
        _write_tree(tree)
        entry = _entry(
            locator=str(tree),
            sha256=hash_tree(tree),
            params={"fasta": "genome.fa", "gtf": "sub/annotation.gtf"},
        )
        resolved = resolve_reference(entry, tmp_path / "cache")

        assert isinstance(resolved, ResolvedReference)
        assert resolved.root == tree
        assert resolved.cached is False
        assert resolved.source == str(tree)
        assert resolved.sha256 == entry.sha256
        assert resolved.params == {
            "fasta": str(tree / "genome.fa"),
            "gtf": str(tree / "sub" / "annotation.gtf"),
        }
        assert all(Path(path).is_file() for path in resolved.params.values())

    def test_mismatching_hash_reports_expected_and_actual(self, tmp_path: Path) -> None:
        tree = tmp_path / "rice"
        _write_tree(tree)
        actual = hash_tree(tree)
        expected = "0" * 64
        with pytest.raises(ValueError) as excinfo:
            resolve_reference(_entry(locator=str(tree), sha256=expected), tmp_path / "cache")
        message = str(excinfo.value)
        assert expected in message
        assert actual in message

    def test_missing_param_is_listed(self, tmp_path: Path) -> None:
        tree = tmp_path / "rice"
        _write_tree(tree)
        entry = _entry(
            locator=str(tree),
            sha256=hash_tree(tree),
            params={"fasta": "genome.fa", "gtf": "missing.gtf"},
        )
        with pytest.raises(ValueError, match=r"missing\.gtf"):
            resolve_reference(entry, tmp_path / "cache")

    def test_param_escaping_root_is_rejected(self, tmp_path: Path) -> None:
        tree = tmp_path / "rice"
        _write_tree(tree)
        outside = tmp_path / "secret.fa"
        outside.write_bytes(b"nope")
        entry = _entry(
            locator=str(tree),
            sha256=hash_tree(tree),
            params={"fasta": "../secret.fa"},
        )
        with pytest.raises(ValueError, match="outside the reference root"):
            resolve_reference(entry, tmp_path / "cache")


class TestArchiveReference:
    def test_archive_verifies_extracts_and_maps_params(self, tmp_path: Path) -> None:
        archive = _make_tar_gz(
            tmp_path / "rice.tar.gz",
            {
                "genome.fa": b">chr1\nACGT\n",
                "annotation.gtf": b"chr1\tsrc\tgene\t1\t10\n",
            },
        )
        sha256 = fetch.sha256_file(archive)
        entry = _entry(
            locator=str(archive),
            sha256=sha256,
            params={"fasta": "genome.fa", "gtf": "annotation.gtf"},
        )
        cache = tmp_path / "cache"
        resolved = resolve_reference(entry, cache)

        assert resolved.root == cache / sha256
        assert resolved.cached is False
        assert (resolved.root / "genome.fa").is_file()
        assert resolved.params["fasta"] == str(resolved.root / "genome.fa")
        assert Path(resolved.params["fasta"]).read_bytes() == b">chr1\nACGT\n"

    def test_extracted_cache_is_reused(self, tmp_path: Path) -> None:
        archive = _make_tar_gz(tmp_path / "rice.tar.gz", {"genome.fa": b"ACGT\n"})
        sha256 = fetch.sha256_file(archive)
        entry = _entry(locator=str(archive), sha256=sha256, params={"fasta": "genome.fa"})
        cache = tmp_path / "cache"

        first = resolve_reference(entry, cache)
        archive.rename(tmp_path / "rice-moved.tar.gz")
        second = resolve_reference(entry, cache)

        assert first.cached is False
        assert second.cached is True
        assert second.params == first.params

    def test_corrupt_archive_reports_expected_and_actual(self, tmp_path: Path) -> None:
        archive = _make_tar_gz(tmp_path / "rice.tar.gz", {"genome.fa": b"ACGT\n"})
        expected = fetch.sha256_file(archive)
        payload = bytearray(archive.read_bytes())
        payload[-5] ^= 0xFF
        archive.write_bytes(bytes(payload))
        actual = fetch.sha256_file(archive)

        with pytest.raises(ValueError) as excinfo:
            resolve_reference(_entry(locator=str(archive), sha256=expected), tmp_path / "cache")
        message = str(excinfo.value)
        assert expected in message
        assert actual in message

    def test_zip_archive_is_extracted(self, tmp_path: Path) -> None:
        archive = _make_zip(tmp_path / "silva.zip", {"taxonomy.tsv": b"d__Bacteria\n"})
        sha256 = fetch.sha256_file(archive)
        entry = _entry(locator=str(archive), sha256=sha256, params={"taxonomy": "taxonomy.tsv"})
        resolved = resolve_reference(entry, tmp_path / "cache")
        assert Path(resolved.params["taxonomy"]).read_bytes() == b"d__Bacteria\n"

    def test_tar_member_path_traversal_is_rejected(self, tmp_path: Path) -> None:
        archive = _make_tar_gz(tmp_path / "evil.tar.gz", {"../evil": b"owned\n"})
        sha256 = fetch.sha256_file(archive)
        entry = _entry(locator=str(archive), sha256=sha256)

        with pytest.raises(ValueError, match="escapes destination"):
            resolve_reference(entry, tmp_path / "cache")
        assert not (tmp_path / "evil").exists()

    def test_zip_member_path_traversal_is_rejected(self, tmp_path: Path) -> None:
        archive = _make_zip(tmp_path / "evil.zip", {"../evil": b"owned\n"})
        with pytest.raises(ValueError, match="escapes destination"):
            fetch.extract_archive(archive, tmp_path / "out")


class TestGuards:
    def test_placeholder_sha256_is_refused(self, tmp_path: Path) -> None:
        tree = tmp_path / "rice"
        _write_tree(tree)
        entry = _entry(locator=str(tree), sha256=PLACEHOLDER_SHA256)
        with pytest.raises(ValueError, match="refusing to use an unpinned reference"):
            resolve_reference(entry, tmp_path / "cache")

    def test_missing_locator_is_actionable(self, tmp_path: Path) -> None:
        entry = _entry(locator=None, sha256="a" * 64)
        with pytest.raises(
            ValueError,
            match=r"reference has no locator: set locator in references/registry\.yaml",
        ):
            resolve_reference(entry, tmp_path / "cache")


class TestHttpReference:
    def test_cache_reuse_does_not_redownload(self, tmp_path: Path) -> None:
        source_archive = _make_tar_gz(tmp_path / "rice.tar.gz", {"genome.fa": b"ACGT\n"})
        sha256 = fetch.sha256_file(source_archive)
        calls: list[str] = []

        def fetcher(url: str, dest: str | Path) -> None:
            calls.append(url)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source_archive, dest)

        entry = _entry(
            locator="https://example.invalid/rice.tar.gz",
            sha256=sha256,
            params={"fasta": "genome.fa"},
        )
        cache = tmp_path / "cache"

        first = resolve_reference(entry, cache, fetcher=fetcher)
        second = resolve_reference(entry, cache, fetcher=fetcher)

        assert len(calls) == 1
        assert first.cached is False
        assert second.cached is True
        assert second.params == first.params
        assert (cache / "downloads" / f"{sha256}.tar.gz").is_file()

    def test_download_is_atomic_and_keeps_bytes(self, tmp_path: Path) -> None:
        source = tmp_path / "payload.bin"
        source.write_bytes(b"reference-bytes")
        dest = tmp_path / "downloads" / "payload.bin"

        returned = fetch.download(source.as_uri(), dest)

        assert returned == dest
        assert dest.read_bytes() == b"reference-bytes"
        assert fetch.sha256_file(dest) == fetch.sha256_file(source)
        assert list(dest.parent.glob("*.part")) == []


class TestVerifyRegistry:
    def test_flags_unpinned_and_missing_locator(self, tmp_path: Path) -> None:
        entry = _entry(locator=None, sha256=PLACEHOLDER_SHA256)
        problems = verify_registry([entry])
        assert any("PLACEHOLDER" in problem for problem in problems)
        assert any("no locator" in problem for problem in problems)

    def test_pinned_entry_with_params_has_no_problems(self, tmp_path: Path) -> None:
        tree = tmp_path / "rice"
        _write_tree(tree)
        entry = _entry(
            locator=str(tree),
            sha256=hash_tree(tree),
            params={"fasta": "genome.fa"},
        )
        assert verify_registry([entry]) == []

    def test_flags_params_outside_root_and_duplicates(self, tmp_path: Path) -> None:
        first = _entry(
            locator="/data/rice",
            sha256="a" * 64,
            params={"fasta": "../escape.fa", "gtf": "annotation.gtf"},
        )
        second = _entry(locator="/data/rice2", sha256="b" * 64)
        problems = verify_registry([first, second])

        assert any("outside the reference root" in problem for problem in problems)
        assert any("duplicate reference 4-key" in problem for problem in problems)

    def test_absolute_param_is_outside_root(self) -> None:
        entry = _entry(
            locator="/data/rice",
            sha256="a" * 64,
            params={"fasta": "/etc/passwd"},
        )
        assert any("outside the reference root" in p for p in verify_registry([entry]))


def test_cache_without_verification_record_is_re_extracted(tmp_path):
    archive = _make_tar_gz(tmp_path / "rice.tar.gz", {"genome.fa": b"ACGT\n"})
    sha256 = fetch.sha256_file(archive)
    entry = _entry(locator=str(archive), sha256=sha256, params={"fasta": "genome.fa"})
    cache = tmp_path / "cache"
    resolve_reference(entry, cache)
    # Simulate an interrupted extraction: tree present, record missing.
    (cache / f"{sha256}.json").unlink()
    resolved = resolve_reference(entry, cache)
    assert resolved.cached is False
    assert (cache / f"{sha256}.json").is_file()
    assert (resolved.root / "genome.fa").read_bytes() == b"ACGT\n"


def test_verify_registry_flags_a_non_archive_file_locator(tmp_path):
    plain = tmp_path / "genome.fa"
    plain.write_text("ACGT\n", encoding="utf-8")
    entry = _entry(locator=str(plain), sha256="a" * 64, params={})
    problems = verify_registry([entry])
    assert any("not a supported archive" in problem for problem in problems)


def test_verify_registry_flags_a_missing_local_locator(tmp_path):
    entry = _entry(locator=str(tmp_path / "gone.tar.gz"), sha256="a" * 64, params={})
    problems = verify_registry([entry])
    assert any("locator does not exist" in problem for problem in problems)
