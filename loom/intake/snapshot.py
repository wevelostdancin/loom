"""Immutable DatasetSnapshot: what exactly was analysed (docs/pilot.md D1, §6.2).

The snapshot is built once, before any decision, and never mutated. Every file
is recorded by its relative path, size, sha256 and role; sample ids and pairing
come from the samplesheet when there is one. check_snapshot() re-hashes the
folder later, so a changed input invalidates the decision instead of silently
analysing different bytes.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from loom.intake.discover import discover_dataset, mate_number, sample_stem
from loom.intake.probe import probe_fastq
from loom.intake.profile import find_samplesheet

__all__ = [
    "DatasetSnapshot",
    "FileRole",
    "SnapshotFile",
    "SnapshotRecheck",
    "build_snapshot",
    "check_snapshot",
]

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_CHUNK = 1024 * 1024

#: Assay declarations recognised in the user's phrase, most specific first.
_ASSAY_HINTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("rnaseq", re.compile(r"\b(?:rna|transcript\w*|differential)\b", re.I)),
    ("16s", re.compile(r"\b(?:16s|its|amplicon\w*)\b", re.I)),
    ("wgs", re.compile(r"\b(?:wgs|whole[\s_-]*genome|assembl\w*|annotat\w*)\b", re.I)),
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FileRole(StrEnum):
    """What one file of the dataset is, so the manifest names every input.

    A dataset is not only reads: a genome, an alignment, a variant table, an
    annotation or a matrix is an input the run consumed and the audit trail
    must name. The roles are recorded, never inferred later from a path.
    """

    FASTQ = "fastq"
    SAMPLESHEET = "samplesheet"
    GENOME = "genome"
    ALIGNMENT = "alignment"
    VARIANT = "variant"
    ANNOTATION = "annotation"
    TABLE = "table"
    OTHER = "other"


class SnapshotFile(_Strict):
    """One file of the dataset, identified by content rather than by name."""

    path: str
    size: int = Field(ge=0)
    sha256: str
    role: FileRole
    sample: str | None = None
    mate: int | None = None
    readable: bool = True

    @field_validator("path")
    @classmethod
    def _relative_path(cls, value: str) -> str:
        if value.startswith("/") or ".." in value.split("/"):
            raise ValueError(f"snapshot paths must stay inside the dataset, got {value!r}")
        return value

    @field_validator("sha256")
    @classmethod
    def _sha256_shape(cls, value: str) -> str:
        if not _SHA256.match(value):
            raise ValueError("sha256 must be 64 lowercase hex characters")
        return value


class DatasetSnapshot(_Strict):
    """An immutable, hashed list of the input files of one run."""

    schema_version: Literal[1] = 1
    snapshot_id: str
    created_at: str
    data_dir_name: str
    files: tuple[SnapshotFile, ...]
    sample_ids: tuple[str, ...]
    pairing: tuple[tuple[str, str], ...]
    declared_assay: str | None = None
    assay_source: Literal["task_text", "none"] = "none"
    blockers: tuple[str, ...] = ()
    manifest_sha256: str

    @field_validator("manifest_sha256")
    @classmethod
    def _manifest_shape(cls, value: str) -> str:
        if not _SHA256.match(value):
            raise ValueError("sha256 must be 64 lowercase hex characters")
        return value


@dataclass(frozen=True)
class SnapshotRecheck:
    """Result of re-hashing the input against a snapshot (invariant 7)."""

    unchanged: bool
    manifest_sha256: str
    changed_paths: list[str]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _manifest_payload(files: Sequence[SnapshotFile]) -> list[dict[str, object]]:
    return [
        {
            "path": file.path,
            "size": file.size,
            "sha256": file.sha256,
            "role": file.role.value,
            "sample": file.sample,
            "mate": file.mate,
            "readable": file.readable,
        }
        for file in sorted(files, key=lambda item: item.path)
    ]


def _manifest_sha256(files: Sequence[SnapshotFile]) -> str:
    text = json.dumps(
        _manifest_payload(files), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _assay(task_text: str | None) -> tuple[str | None, Literal["task_text", "none"]]:
    if not task_text:
        return None, "none"
    for assay, pattern in _ASSAY_HINTS:
        if pattern.search(task_text):
            return assay, "task_text"
    return None, "none"


def build_snapshot(data_dir: str | Path, *, task_text: str | None = None) -> DatasetSnapshot:
    """Hash the dataset folder: files, roles, samples and pairing."""
    root = Path(data_dir)
    discovered = discover_dataset(root)
    sheet = find_samplesheet(discovered.samplesheets)

    fastq_names = {path.name for path in discovered.fastqs}
    paired_names = {path.name for pair in discovered.pairs for path in pair}
    # Every group is hashed, not only the reads: the manifest is the list of
    # inputs the run consumed, and a genome or a matrix is an input too.
    roles: dict[Path, FileRole] = {
        **{path: FileRole.GENOME for path in discovered.genomes},
        **{path: FileRole.ALIGNMENT for path in discovered.alignments},
        **{path: FileRole.VARIANT for path in discovered.variants},
        **{path: FileRole.ANNOTATION for path in discovered.annotations},
        **{path: FileRole.TABLE for path in discovered.tables},
    }
    files: list[SnapshotFile] = []
    unreadable: list[str] = []
    empty: list[str] = []
    ordered = [
        *discovered.fastqs,
        *discovered.samplesheets,
        *discovered.genomes,
        *discovered.alignments,
        *discovered.variants,
        *discovered.annotations,
        *discovered.tables,
        *discovered.others,
    ]
    seen: set[Path] = set()
    for path in ordered:
        if path in seen:
            continue
        seen.add(path)
        role = (
            FileRole.FASTQ
            if path.name in fastq_names
            else FileRole.SAMPLESHEET
            if path in discovered.samplesheets
            else roles.get(path, FileRole.OTHER)
        )
        if role is FileRole.FASTQ:
            probe = probe_fastq(path)
            readable = probe.valid
            if not readable:
                unreadable.append(path.name)
            if path.stat().st_size == 0:
                empty.append(path.name)
        else:
            readable = True
        files.append(
            SnapshotFile(
                path=path.relative_to(root).as_posix(),
                size=path.stat().st_size,
                sha256=_sha256_file(path),
                role=role,
                sample=sample_stem(path) if role is FileRole.FASTQ else None,
                mate=mate_number(path) if role is FileRole.FASTQ else None,
                readable=readable,
            )
        )

    if sheet is not None:
        samples = list(sheet.samples)
    else:
        samples = list(
            dict.fromkeys(sample_stem(path) for path in discovered.fastqs if sample_stem(path))
        )

    pairing = [
        (first.relative_to(root).as_posix(), second.relative_to(root).as_posix())
        for first, second in discovered.pairs
    ]

    blockers: list[str] = []
    if not discovered.fastqs:
        blockers.append("no_fastq")
    if empty:
        blockers.append("empty_fastq")
    if unreadable:
        blockers.append("unreadable_fastq")
    if any(
        mate_number(path) is not None and path.name not in paired_names
        for path in discovered.fastqs
    ):
        blockers.append("orphan_mates")

    manifest = _manifest_sha256(files)
    assay, assay_source = _assay(task_text)
    return DatasetSnapshot(
        snapshot_id=f"snap-{manifest[:16]}",
        created_at=datetime.now(UTC).isoformat(),
        data_dir_name=root.resolve().name,
        files=tuple(files),
        sample_ids=tuple(samples),
        pairing=tuple(pairing),
        declared_assay=assay,
        assay_source=assay_source,
        blockers=tuple(blockers),
        manifest_sha256=manifest,
    )


def check_snapshot(snapshot: DatasetSnapshot, data_dir: str | Path) -> SnapshotRecheck:
    """Re-hash the folder and report whether it still matches the snapshot."""
    fresh = build_snapshot(data_dir)
    current = {file.path: file for file in fresh.files}
    previous = {file.path: file for file in snapshot.files}
    changed = [
        path
        for path in sorted(set(current) | set(previous))
        if path not in current
        or path not in previous
        or current[path].sha256 != previous[path].sha256
    ]
    return SnapshotRecheck(
        unchanged=not changed,
        manifest_sha256=fresh.manifest_sha256,
        changed_paths=changed,
    )
