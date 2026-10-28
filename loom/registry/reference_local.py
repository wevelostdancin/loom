"""Local registry of user-provided references (docs/pilot.md, D3 path A).

Layout::

    <root>/<digest>/genome.fa
    <root>/<digest>/annotation.<ext>
    <root>/<digest>/manifest.json

``digest`` is the first 16 hex characters of
``sha256(fasta_sha256 + annotation_sha256)``; the full per-file hashes live in
the manifest. Registration validates both files, refuses a contig-name
mismatch before copying anything (invariant 8), and is idempotent: the same
inputs land in the same directory and return the same ``ReferenceChoice``.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loom.explore.models import ReferenceChoice, ReferenceTier
from loom.registry.fetch import sha256_file
from loom.registry.reference_check import (
    check_annotation,
    check_fasta,
    detect_annotation_format,
    require_contig_overlap,
)

#: Manifest version written by this module.
SCHEMA_VERSION = 1

MANIFEST_NAME = "manifest.json"

_DIGEST_NAME = re.compile(r"[0-9a-f]{16}")


def _digest(fasta_hash: str, annotation_hash: str) -> str:
    return hashlib.sha256((fasta_hash + annotation_hash).encode()).hexdigest()[:16]


def _same_content(manifest: dict[str, Any], fasta_hash: str, annotation_hash: str) -> bool:
    try:
        return (
            manifest["fasta"]["sha256"] == fasta_hash
            and manifest["annotation"]["sha256"] == annotation_hash
        )
    except (KeyError, TypeError):
        return False


class LocalReferenceStore:
    """Local registry of user-provided references (docs/pilot.md, D3 path A).

    Args:
        root: Directory holding one subdirectory per registered reference.

    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def register(
        self,
        organism: str,
        assembly: str,
        source: str,
        source_release: str,
        fasta: str | Path,
        annotation: str | Path,
    ) -> ReferenceChoice:
        """Validate, copy and record a user-provided reference.

        Args:
            organism: Organism name as the user gives it.
            assembly: Assembly name as the user gives it.
            source: Where the files came from (person, lab, database).
            source_release: Release/version of that source.
            fasta: Genome FASTA (gzip allowed).
            annotation: GTF/GFF3 annotation (gzip allowed).

        Returns:
            The stored ``user_provided`` choice; identical inputs return the
            already stored choice without touching the files.

        Raises:
            ValueError: The files are unusable, their contig names do not
                overlap enough, or the store already holds a different
                reference under the same digest.

        """
        fasta_path = Path(fasta)
        annotation_path = Path(annotation)
        problems = check_fasta(fasta_path) + check_annotation(annotation_path)
        if problems:
            raise ValueError("user-provided reference is not usable: " + "; ".join(problems))
        overlap = require_contig_overlap(fasta_path, annotation_path)
        annotation_format = detect_annotation_format(annotation_path)
        if annotation_format not in {"gtf", "gff3"}:
            raise ValueError(f"annotation format is not supported: {annotation_format}")

        fasta_hash = sha256_file(fasta_path)
        annotation_hash = sha256_file(annotation_path)
        digest = _digest(fasta_hash, annotation_hash)
        entry_dir = self.root / digest
        manifest_path = entry_dir / MANIFEST_NAME
        if manifest_path.is_file():
            stored = self._read_manifest(manifest_path)
            if not _same_content(stored, fasta_hash, annotation_hash):
                raise ValueError(
                    f"conflicting digest {digest}: {entry_dir} already holds a "
                    "reference with different hashes"
                )
            return ReferenceChoice.model_validate(stored["choice"])
        if entry_dir.exists():
            raise ValueError(f"conflicting digest {digest}: {entry_dir} exists without a manifest")

        genome_name = "genome.fa"
        compressed = ".gz" if annotation_path.name.lower().endswith(".gz") else ""
        annotation_name = f"annotation.{annotation_format}{compressed}"
        annotation_key = "gtf" if annotation_format == "gtf" else "gff"
        choice = ReferenceChoice(
            tier=ReferenceTier.USER_PROVIDED,
            organism=organism,
            assembly=assembly,
            source=source,
            source_release=source_release,
            sha256=fasta_hash,
            locator=f"local:{digest}",
            params={
                "fasta": str(entry_dir / genome_name),
                annotation_key: str(entry_dir / annotation_name),
            },
            local_path=str(entry_dir),
            verified=True,
            notes=[f"contig overlap {overlap.ratio:.0%}"],
        )
        manifest: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "digest": digest,
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "fasta": {
                "sha256": fasta_hash,
                "original_path": str(fasta_path.resolve()),
                "stored_as": genome_name,
            },
            "annotation": {
                "sha256": annotation_hash,
                "original_path": str(annotation_path.resolve()),
                "stored_as": annotation_name,
            },
            "choice": choice.model_dump(mode="json"),
        }

        self.root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{digest}-", dir=self.root))
        try:
            shutil.copyfile(fasta_path, staging / genome_name)
            shutil.copyfile(annotation_path, staging / annotation_name)
            (staging / MANIFEST_NAME).write_text(
                json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
            )
            staging.replace(entry_dir)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return choice

    def get(self, digest: str) -> ReferenceChoice | None:
        """Return the stored choice for ``digest``, or ``None`` when absent."""
        if not _DIGEST_NAME.fullmatch(digest):
            return None
        manifest_path = self.root / digest / MANIFEST_NAME
        if not manifest_path.is_file():
            return None
        return ReferenceChoice.model_validate(self._read_manifest(manifest_path)["choice"])

    def list(self) -> list[ReferenceChoice]:
        """Return every readable registered reference, sorted by digest.

        A directory without a readable manifest is skipped: one broken entry
        must not hide the healthy ones.
        """
        if not self.root.is_dir():
            return []
        choices: list[ReferenceChoice] = []
        for entry_dir in sorted(self.root.iterdir()):
            if not entry_dir.is_dir() or not _DIGEST_NAME.fullmatch(entry_dir.name):
                continue
            manifest_path = entry_dir / MANIFEST_NAME
            if not manifest_path.is_file():
                continue
            try:
                choices.append(
                    ReferenceChoice.model_validate(self._read_manifest(manifest_path)["choice"])
                )
            except (ValueError, KeyError, TypeError):
                continue
        return choices

    @staticmethod
    def _read_manifest(path: Path) -> dict[str, Any]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"local reference manifest is unreadable: {path}") from exc
        if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
            raise ValueError(f"unsupported local reference manifest: {path}")
        return data


__all__ = ["MANIFEST_NAME", "SCHEMA_VERSION", "LocalReferenceStore"]
