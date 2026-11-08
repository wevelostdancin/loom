"""Reference registry: model, loader and data plane for references/registry.yaml (§6.5).

A reference (genome assembly + annotation) is identified by 4 keys:
``(organism, assembly, source, source_release)`` — the same keys an
``analysis.yaml`` uses to point at a reference. The registry itself is a
flat YAML list maintained by the domain expert.

Each entry also carries the data-plane fields:

- ``locator`` — a local path (file or directory) or an ``http(s)://`` URL.
  A file locator is a single ``.tar.gz`` / ``.tgz`` / ``.zip`` archive.
- ``params`` — Nextflow parameter name -> path relative to the resolved
  reference root, e.g. ``{"fasta": "genome.fa", "gtf": "annotation.gtf"}``.
- ``sha256`` — for an archive, the checksum of the archive file; for a
  directory, the checksum produced by :func:`hash_tree`.

Until the domain expert fills the checksum in, the literal string
``"PLACEHOLDER"`` is accepted with an explicit ``UserWarning`` at load time,
so a stub registry is usable but never silently mistaken for a verified one.
Resolution refuses such an entry outright.

The optional ``pinned_from`` / ``pinned_at`` fields record where the checksum
came from and when it was written (``loom references pin``, Task 9).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from loom.registry.fetch import (
    ARCHIVE_SUFFIXES,
    Fetcher,
    archive_suffix,
    download,
    extract_archive,
    sha256_file,
)
from loom.registry.loader import ReferenceKey

logger = logging.getLogger(__name__)

#: Literal marker accepted instead of a real sha256 (stub entries).
PLACEHOLDER_SHA256 = "PLACEHOLDER"

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_HTTP_PREFIXES = ("http://", "https://")


class ReferenceEntry(BaseModel):
    """Single entry of references/registry.yaml (§6.5)."""

    model_config = ConfigDict(extra="forbid")

    organism: str
    assembly: str
    source: str
    source_release: str
    source_date: str | None = None
    sha256: str
    annotation_quality: Literal["high", "medium", "low"]
    #: Local path (file or directory) or ``http(s)://`` URL. ``None`` means
    #: the domain expert has not provisioned the reference data yet.
    locator: str | None = None
    #: Nextflow parameter name -> path relative to the resolved root.
    params: dict[str, str] = Field(default_factory=dict)
    #: What was hashed to produce ``sha256`` (a local path or the downloaded
    #: URL) and the ISO date of the pin — both written by ``loom references pin``.
    pinned_from: str | None = None
    pinned_at: str | None = None

    @field_validator("sha256")
    @classmethod
    def _validate_sha256(cls, value: str) -> str:
        if value == PLACEHOLDER_SHA256:
            warnings.warn(
                "reference sha256 is a PLACEHOLDER — must be filled by domain expert",
                UserWarning,
                stacklevel=2,
            )
            return value
        if not _SHA256_RE.match(value):
            raise ValueError(
                f"sha256 must be 64 hex characters or the literal "
                f"'{PLACEHOLDER_SHA256}', got: {value!r}"
            )
        return value

    @property
    def key(self) -> ReferenceKey:
        """4-key identity reused from loader.py (no duplicate model)."""
        return ReferenceKey(
            organism=self.organism,
            assembly=self.assembly,
            source=self.source,
            source_release=self.source_release,
        )


@dataclass(frozen=True)
class ResolvedReference:
    """A verified reference ready to be handed to Nextflow.

    Attributes:
        root: Existing directory containing the reference data.
        params: Nextflow parameter name -> absolute file path under ``root``.
        sha256: The checksum that was verified.
        source: The ``locator`` the data came from.
        cached: ``True`` when ``root`` was reused from the cache.

    """

    root: Path
    params: dict[str, str]
    sha256: str
    source: str
    cached: bool


def hash_tree(path: str | Path) -> str:
    """Deterministic sha256 of a directory tree.

    The digest is sha256 over the sorted lines
    ``"<relative-posix-path>\\0<sha256-of-file>\\n"``. Only regular files
    contribute; symlinked files are hashed through the link exactly once, and
    mtimes/permissions do not affect the result.

    Args:
        path: Directory to hash.

    Returns:
        Lowercase hex sha256.

    Raises:
        ValueError: ``path`` is not a directory.

    """
    root = Path(path)
    if not root.is_dir():
        raise ValueError(f"hash_tree expects a directory, got: {root}")

    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for filename in filenames:
            candidate = Path(dirpath) / filename
            if candidate.is_file():
                files.append(candidate)

    digest = hashlib.sha256()
    for file_path in sorted(files, key=lambda p: p.relative_to(root).as_posix()):
        relative = file_path.relative_to(root).as_posix()
        digest.update(f"{relative}\0{sha256_file(file_path)}\n".encode())
    return digest.hexdigest()


def _is_http_url(locator: str) -> bool:
    return locator.startswith(_HTTP_PREFIXES)


def _duplicate_identities(
    entries: Sequence[ReferenceEntry],
) -> list[tuple[str, str, str, str]]:
    """Return 4-key identities that occur more than once, in first-seen order."""
    seen: set[tuple[str, str, str, str]] = set()
    duplicates: list[tuple[str, str, str, str]] = []
    for entry in entries:
        identity = (
            entry.organism,
            entry.assembly,
            entry.source,
            entry.source_release,
        )
        if identity in seen and identity not in duplicates:
            duplicates.append(identity)
        seen.add(identity)
    return duplicates


def load_references(path: str | Path) -> list[ReferenceEntry]:
    """Load and validate references/registry.yaml.

    Args:
        path: Path to the registry YAML file (a top-level list of entries).

    Returns:
        Validated reference entries, in file order.

    Raises:
        ValueError: File is not a YAML list, an entry fails validation,
            or two entries share the same 4-key identity.

    """
    file_path = Path(path)
    try:
        data = yaml.safe_load(file_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        # One error type for every caller: a hand-edited registry is a
        # configuration problem, not a parser traceback in a tool result.
        raise ValueError(f"{file_path}: invalid YAML: {exc}") from exc
    if not isinstance(data, list):
        raise ValueError(f"{file_path}: expected a YAML list at the top level")

    entries = [ReferenceEntry.model_validate(item) for item in data]

    for identity in _duplicate_identities(entries):
        raise ValueError(f"{file_path}: duplicate reference 4-key {identity}")

    return entries


def _identity_fold(value: str) -> str:
    """A comparison key: case and separators folded (Oryza sativa == Oryza_sativa)."""
    return value.strip().casefold().replace("-", "_").replace(" ", "_")


def reference_identity(entry: ReferenceEntry) -> tuple[str, str, str, str]:
    """The folded 4-key identity of one entry, for matching across re-spellings."""
    return (
        _identity_fold(entry.organism),
        _identity_fold(entry.assembly),
        _identity_fold(entry.source),
        _identity_fold(entry.source_release),
    )


def same_reference_identity(left: ReferenceEntry, right: ReferenceEntry) -> bool:
    """Whether two entries describe the same reference (folded 4-key)."""
    return reference_identity(left) == reference_identity(right)


def reference_registry_file(path: str | Path | None) -> Path | None:
    """The registry file a path names, when it exists.

    A directory means its registry.yaml. None means "no registry at all": a
    deployment without one is legitimate, while a file that exists but does not
    parse is a configuration error (load_reference_entries raises it).
    """
    if path is None:
        return None
    target = Path(path)
    if target.is_dir():
        target = target / "registry.yaml"
    return target if target.is_file() else None


def load_reference_entries(path: str | Path | None) -> tuple[ReferenceEntry, ...]:
    """The registry entries a selector or a stored digest resolves against.

    A missing file is best-effort (an empty tuple): a deployment without a
    reference registry is legitimate, and the compiler's own error lists what
    is known. A file that exists but does not parse is NOT swallowed: it is a
    configuration error, and the caller must see the loader's message instead
    of "the registry is empty". A directory path is read as its registry.yaml.
    """
    target = reference_registry_file(path)
    if target is None:
        return ()
    return tuple(load_references(target))


def _resolve_params(root: Path, params: dict[str, str]) -> dict[str, str]:
    """Map relative params onto absolute files under ``root``."""
    resolved_root = root.resolve()
    absolute: dict[str, str] = {}
    missing: list[str] = []
    outside: list[str] = []
    for name, relative in params.items():
        candidate = (root / relative).resolve()
        if not candidate.is_relative_to(resolved_root):
            outside.append(relative)
        elif not candidate.is_file():
            missing.append(relative)
        else:
            absolute[name] = str(candidate)
    if outside:
        raise ValueError(
            f"reference params point outside the reference root {root}: {', '.join(outside)}"
        )
    if missing:
        raise ValueError(f"reference params missing under {root}: {', '.join(missing)}")
    return absolute


def _verify_archive(archive: Path, expected: str, locator: str) -> None:
    actual = sha256_file(archive)
    if actual != expected:
        raise ValueError(
            f"sha256 mismatch for reference archive {locator}: expected {expected}, got {actual}"
        )


def _extract_into_cache(archive: Path, cache_dir: Path, sha256: str) -> Path:
    """Extract ``archive`` into ``cache_dir/<sha256>/`` via a staging dir."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    final = cache_dir / sha256
    staging = Path(tempfile.mkdtemp(prefix=f".{sha256}.", suffix=".tmp", dir=cache_dir))
    try:
        extract_archive(archive, staging)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    tree = hash_tree(staging)
    try:
        staging.rename(final)
    except OSError:
        shutil.rmtree(staging, ignore_errors=True)
        if not final.is_dir():
            raise
        # Another process won the race: its sidecar is authoritative.
        return final
    _verification_record(cache_dir, sha256).write_text(
        json.dumps({"sha256": sha256, "tree": tree}), encoding="utf-8"
    )
    return final


def _verification_record(cache_dir: Path, sha256: str) -> Path:
    """Sidecar recording the fingerprint of an extracted reference tree."""
    return cache_dir / f"{sha256}.json"


def _cached_tree_verified(cache_dir: Path, sha256: str, root: Path) -> bool:
    """Whether a cache entry still matches the fingerprint recorded at extraction.

    The cache directory is user-writable; without this check a modified FASTA
    would be served while the report still claims the pinned hash. A *modified*
    tree is an error (someone changed verified data); a *missing or malformed*
    record only means the write was interrupted, so the caller discards the
    entry and re-extracts instead of poisoning the cache forever.

    Raises:
        ValueError: The recorded fingerprint no longer matches the tree.
    """
    record = _verification_record(cache_dir, sha256)
    try:
        recorded = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if recorded.get("sha256") != sha256 or not isinstance(recorded.get("tree"), str):
        return False
    actual = hash_tree(root)
    if actual != recorded["tree"]:
        raise ValueError(
            f"cached reference {root} was modified after extraction "
            f"(expected tree {recorded['tree']}, got {actual}); "
            "delete the directory to re-fetch the reference"
        )
    return True


def _download_archive(locator: str, cache_dir: Path, sha256: str, fetcher: Fetcher) -> Path:
    """Download the locator into ``cache_dir/downloads/<sha256><suffix>``."""
    suffix = archive_suffix(urlparse(locator).path)
    if not suffix:
        raise ValueError(
            f"reference URL is not a supported archive: {locator} "
            f"(expected a .tar.gz, .tgz or .zip URL)"
        )
    downloads = cache_dir / "downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    destination = downloads / f"{sha256}{suffix}"
    if not (destination.is_file() and sha256_file(destination) == sha256):
        destination.unlink(missing_ok=True)
        fetcher(locator, destination)
    _verify_archive(destination, sha256, locator)
    return destination


def resolve_reference(
    entry: ReferenceEntry,
    cache_dir: str | Path,
    *,
    fetcher: Fetcher | None = None,
) -> ResolvedReference:
    """Fetch, verify and map a registry entry to a :class:`ResolvedReference`.

    Args:
        entry: Registry entry with ``locator`` and a real (non-placeholder)
            ``sha256``.
        cache_dir: Root cache directory (``config.reference_cache_dir``).
        fetcher: Optional download function ``(url, dest)``; defaults to
            :func:`loom.registry.fetch.download`.

    Returns:
        Verified reference with absolute ``params`` paths.

    Raises:
        ValueError: Missing locator, unpinned checksum, checksum mismatch,
            unsupported archive, or params that escape/miss the root.

    """
    locator = entry.locator
    if locator is None:
        raise ValueError("reference has no locator: set locator in references/registry.yaml")
    if entry.sha256 == PLACEHOLDER_SHA256:
        raise ValueError(
            "refusing to use an unpinned reference: sha256 is PLACEHOLDER — "
            "fill the real checksum in references/registry.yaml"
        )

    sha256 = entry.sha256.lower()
    cache = Path(cache_dir)
    cached_root = cache / sha256
    is_url = _is_http_url(locator)
    source = Path(locator)

    if not is_url and source.is_dir():
        actual = hash_tree(source)
        if actual != sha256:
            raise ValueError(
                f"sha256 mismatch for local directory {source}: expected {sha256}, got {actual}"
            )
        return ResolvedReference(
            root=source,
            params=_resolve_params(source, entry.params),
            sha256=sha256,
            source=locator,
            cached=False,
        )

    if not is_url and not archive_suffix(locator):
        raise ValueError(
            f"reference locator does not exist or is not a supported archive: {locator}"
        )

    if cached_root.is_dir() and not _cached_tree_verified(cache, sha256, cached_root):
        logger.warning(
            "reference cache %s has no verification record (interrupted write?) "
            "— discarding and re-extracting",
            cached_root,
        )
        shutil.rmtree(cached_root, ignore_errors=True)
    if cached_root.is_dir():
        return ResolvedReference(
            root=cached_root,
            params=_resolve_params(cached_root, entry.params),
            sha256=sha256,
            source=locator,
            cached=True,
        )
    if is_url:
        archive = _download_archive(
            locator, cache, sha256, download if fetcher is None else fetcher
        )
    else:
        if not source.is_file():
            raise ValueError(f"reference archive not found: {locator}")
        _verify_archive(source, sha256, locator)
        archive = source
    root = _extract_into_cache(archive, cache, sha256)
    return ResolvedReference(
        root=root,
        params=_resolve_params(root, entry.params),
        sha256=sha256,
        source=locator,
        cached=False,
    )


def _params_escape_root(relative: str) -> bool:
    """Whether a params value would resolve outside the reference root."""
    normalized = os.path.normpath(relative)
    return os.path.isabs(relative) or normalized == ".." or normalized.startswith(f"..{os.sep}")


def verify_registry(entries: Sequence[ReferenceEntry]) -> list[str]:
    """Report human-readable problems that would block reference resolution.

    Checks: placeholder checksums, missing locators, params escaping the
    reference root, and duplicate 4-key identities. Returns an empty list when
    the registry is usable.

    Args:
        entries: Entries loaded from references/registry.yaml.

    Returns:
        Problem descriptions, one per issue.

    """
    problems: list[str] = []
    for entry in entries:
        label = f"{entry.organism}/{entry.assembly} ({entry.source} {entry.source_release})"
        if entry.sha256 == PLACEHOLDER_SHA256:
            problems.append(f"{label}: sha256 is PLACEHOLDER — fill the real checksum")
        if entry.locator is None:
            problems.append(f"{label}: no locator — set locator in references/registry.yaml")
        elif not entry.locator.lower().startswith(("http://", "https://")):
            # Local locators can be checked without network I/O; URLs are
            # reported as "not checked" by the CLI rather than guessed green.
            local = Path(entry.locator)
            if not local.exists():
                problems.append(f"{label}: locator does not exist: {entry.locator}")
            elif local.is_file() and not archive_suffix(local.name):
                problems.append(
                    f"{label}: locator {entry.locator} is not a supported archive "
                    f"({', '.join(ARCHIVE_SUFFIXES)}) or a directory"
                )
        for name, relative in entry.params.items():
            if _params_escape_root(relative):
                problems.append(
                    f"{label}: param '{name}' points outside the reference root: {relative}"
                )
    for identity in _duplicate_identities(entries):
        problems.append(f"duplicate reference 4-key {identity}")
    return problems


def find_reference(
    references: Sequence[ReferenceEntry], key: ReferenceKey
) -> ReferenceEntry | None:
    """Find a reference by its 4-key identity; ``None`` if absent."""
    for entry in references:
        if entry.key == key:
            return entry
    return None


__all__ = [
    "PLACEHOLDER_SHA256",
    "ReferenceEntry",
    "ResolvedReference",
    "find_reference",
    "hash_tree",
    "load_reference_entries",
    "load_references",
    "reference_identity",
    "reference_registry_file",
    "resolve_reference",
    "same_reference_identity",
    "verify_registry",
]
