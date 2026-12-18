"""Streaming browser uploads for one session (spec: docs/skills-uploads-spec.md §B).

One directory per session under ``config.upload_root``. A file arrives as the
raw request body, is written to a hidden ``.part`` sibling while its sha256 and
size are computed, then atomically renamed into place (fsyncing the file and,
best effort, the directory). Every path is resolved through ``realpath`` and
must stay inside the session directory, so neither a traversal name nor a
symlink planted in the directory can reach the rest of the filesystem.

Deleted files are moved into a session-local ``.trash/`` instead of unlinked:
a mistaken delete stays recoverable from the shell.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import tempfile
import time
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

from loom.core.config import LoomConfig
from loom.intake.formats import detect_format

__all__ = [
    "DATA_DIRNAME",
    "UploadError",
    "binary_note",
    "complete_upload",
    "delete_upload",
    "detect_kind",
    "list_uploads",
    "promote_uploads",
    "receive_chunk",
    "receive_upload",
    "resolve_upload",
    "sanitize_name",
    "upload_dir",
    "upload_status",
]

#: Deleted uploads move here instead of vanishing; each name keeps its time.
_TRASH = ".trash"
#: Longest accepted name: the filesystem stops at 255 bytes and a ``.part``
#: prefix plus a suffix must still fit next to it.
_MAX_NAME = 200
_SEPARATORS = frozenset("/\\")
_GZIP_MAGIC = b"\x1f\x8b"
_ZIP_MAGIC = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
#: Record markers that only a PDB file opens with.
_PDB_MAGIC = (
    b"ATOM  ",
    b"COMPND",
    b"CRYST1",
    b"END   ",
    b"HEADER",
    b"HETATM",
    b"MODEL ",
    b"REMARK",
    b"SEQRES",
    b"TER   ",
    b"TITLE ",
)
_STRUCTURE_SUFFIXES = frozenset({".cif", ".ent", ".mmcif", ".pdb"})
_FASTA_SUFFIXES = frozenset({".fa", ".faa", ".fasta", ".ffn", ".fna", ".fnn", ".frn", ".mpfa"})
_TABLE_SUFFIXES = frozenset({".csv", ".psv", ".tab", ".tsv"})


class UploadError(ValueError):
    """A rejected upload request, carrying the HTTP status to answer with."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def sanitize_name(name: str, *, what: str = "name") -> str:
    """One safe path component, or a 422 ``UploadError``.

    The browser supplies the name, so it must stand on its own: a path
    separator, a control character, a dotfile or a name made only of dots is
    refused rather than silently rewritten into something the user did not
    choose.
    """
    clean = name.strip()
    if not clean:
        raise UploadError(422, f"{what} is empty")
    if clean.startswith("."):
        raise UploadError(422, f"{what} must not be hidden or relative: {name!r}")
    if len(clean) > _MAX_NAME:
        raise UploadError(422, f"{what} is longer than {_MAX_NAME} characters")
    if any(char in _SEPARATORS or ord(char) < 32 or ord(char) == 127 for char in clean):
        raise UploadError(422, f"{what} contains a forbidden character: {name!r}")
    return clean


def _root(config: LoomConfig) -> Path:
    return Path(config.upload_root).expanduser()


def _contained(base: Path, candidate: Path) -> Path:
    """``candidate`` resolved, refusing anything that leaves ``base``."""
    root = base.resolve()
    resolved = candidate.resolve()
    if resolved != root and not resolved.is_relative_to(root):
        raise UploadError(422, f"path escapes the upload directory: {candidate.name}")
    return resolved


def _session_dir(config: LoomConfig, session_id: str, *, create: bool) -> Path:
    root = _root(config)
    directory = root / sanitize_name(session_id, what="session_id")
    if create:
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise UploadError(503, f"upload root is not writable: {exc}") from exc
    return _contained(root, directory)


def upload_dir(config: LoomConfig, session_id: str) -> Path:
    """Resolve <upload_root>/<session_id>, creating it on demand."""
    return _session_dir(config, session_id, create=True)


def resolve_upload(config: LoomConfig, *, session_id: str, name: str) -> Path:
    """The existing file of one session; 404 when absent, 422 when outside."""
    directory = _session_dir(config, session_id, create=False)
    target = _contained(directory, directory / sanitize_name(name))
    if not target.is_file():
        raise UploadError(404, f"unknown upload: {target.name}")
    return target


def _declared_length(content_length: str | None) -> int | None:
    if content_length is None:
        return None
    try:
        value = int(content_length)
    except ValueError:
        return None
    return value if value >= 0 else None


def _fsync_dir(directory: Path) -> None:
    """Persist the rename itself; best effort, not every platform allows it."""
    try:
        descriptor = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


async def receive_upload(
    config: LoomConfig,
    *,
    session_id: str,
    name: str,
    stream: AsyncIterator[bytes],
    content_length: str | None = None,
    replace: bool = False,
) -> dict[str, Any]:
    """Stream one upload to disk atomically; raise ``UploadError`` on refusal."""
    directory = upload_dir(config, session_id)
    clean = sanitize_name(name)
    target = _contained(directory, directory / clean)
    cap = config.upload_max_mb * 1024 * 1024
    declared = _declared_length(content_length)
    if declared is not None and declared > cap:
        raise UploadError(413, f"upload is larger than {config.upload_max_mb} MB")
    if target.is_dir():
        raise UploadError(409, f"a directory named {clean} already exists in the session")
    if target.exists() and not replace:
        raise UploadError(409, f"upload already exists: {clean} (replace to overwrite)")

    size = 0
    digest = hashlib.sha256()
    descriptor, temp_name = tempfile.mkstemp(dir=directory, prefix=".upload-", suffix=".part")
    part = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            async for chunk in stream:
                if not chunk:
                    continue
                size += len(chunk)
                if size > cap:
                    raise UploadError(413, f"upload is larger than {config.upload_max_mb} MB")
                digest.update(chunk)
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        if not replace and target.exists():
            # A concurrent upload won the race after our pre-check.
            raise UploadError(409, f"upload already exists: {clean} (replace to overwrite)")
        os.replace(part, target)
        _fsync_dir(directory)
    except OSError as exc:
        # A full or read-only volume: the file never reached its final name.
        raise UploadError(503, f"cannot store the upload: {exc}") from exc
    finally:
        with contextlib.suppress(OSError):
            part.unlink(missing_ok=True)

    return {
        "name": clean,
        "path": str(target),
        "size": size,
        "sha256": digest.hexdigest(),
        "kind": detect_kind(target),
    }


#: Uploaded files are promoted into this sub-directory, which then becomes the
#: session's data_dir: the inbox keeps its trash and partial files out of the
#: directory the profiler walks.
DATA_DIRNAME = "data"


def _part_path(directory: Path, clean: str) -> Path:
    """The hidden partial file one upload assembles into (stable across retries)."""
    return _contained(directory, directory / f".{clean}.part")


def _sha256_file(path: Path) -> str:
    """Digest of an assembled file, read in bounded blocks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _upload_payload(path: Path, clean: str) -> dict[str, Any]:
    """The shape receive_upload returns, for an already finished file."""
    return {
        "name": clean,
        "path": str(path),
        "size": path.stat().st_size,
        "sha256": _sha256_file(path),
        "kind": detect_kind(path),
    }


def _lock_writer(handle: Any) -> None:
    """Serialize the writers of one partial file (POSIX advisory lock)."""
    try:
        import fcntl
    except ImportError:  # pragma: no cover - native Windows is refused upstream
        return
    with contextlib.suppress(OSError):
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)


def upload_status(config: LoomConfig, *, session_id: str, name: str) -> dict[str, Any]:
    """How far an interrupted upload got: assembled bytes and whether it finished.

    A client calls this before resuming: the answer is the offset to send from,
    so a cancelled upload never restarts from zero.
    """
    directory = _session_dir(config, session_id, create=False)
    clean = sanitize_name(name)
    target = _contained(directory, directory / clean)
    part = _part_path(directory, clean)
    complete = target.is_file() and not target.is_dir()
    received = part.stat().st_size if part.is_file() else 0
    return {
        "name": clean,
        "received": received,
        "complete": complete,
        "size": target.stat().st_size if complete else received,
        "sha256": _sha256_file(target) if complete else None,
    }


async def receive_chunk(
    config: LoomConfig,
    *,
    session_id: str,
    name: str,
    offset: int,
    stream: AsyncIterator[bytes],
    total: int | None = None,
) -> dict[str, Any]:
    """Append one chunk of a resumable upload at the given offset.

    The offset must equal the bytes already received: the client learns it from
    upload_status, so a retried chunk is never written twice and a gap never
    silently shifts the file. The partial file is fsynced, so a crash keeps the
    bytes that were already acknowledged.
    """
    directory = upload_dir(config, session_id)
    clean = sanitize_name(name)
    cap = config.upload_max_mb * 1024 * 1024
    target = _contained(directory, directory / clean)
    part = _part_path(directory, clean)
    if target.is_dir():
        raise UploadError(409, f"a directory named {clean} already exists in the session")
    if offset < 0:
        raise UploadError(422, "chunk offset must not be negative")
    received = part.stat().st_size if part.is_file() else 0
    if offset != received:
        raise UploadError(
            409,
            f"chunk offset {offset} does not match the {received} bytes already received;"
            f" resume from {received}",
        )
    if total is not None and total > cap:
        raise UploadError(413, f"upload is larger than {config.upload_max_mb} MB")
    written = 0
    try:
        # A partial file must never be world-readable, including one left by an
        # older version: fchmod fixes inherited modes as well as fresh creates.
        descriptor = os.open(part, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
        except OSError:
            with contextlib.suppress(OSError):
                os.close(descriptor)
            raise
    except OSError as exc:
        raise UploadError(503, f"cannot store the upload: {exc}") from exc
    try:
        with os.fdopen(descriptor, "r+b") as handle:
            _lock_writer(handle)
            handle.seek(offset)
            async for chunk in stream:
                if not chunk:
                    continue
                written += len(chunk)
                if received + written > cap:
                    raise UploadError(413, f"upload is larger than {config.upload_max_mb} MB")
                handle.write(chunk)
            handle.truncate(received + written)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise UploadError(503, f"cannot store the upload: {exc}") from exc
    _fsync_dir(directory)
    size = received + written
    if total is not None and size > total:
        raise UploadError(422, f"received {size} bytes but the upload declares {total}")
    return {"name": clean, "received": size, "complete": False, "chunk_bytes": written}


def complete_upload(
    config: LoomConfig,
    *,
    session_id: str,
    name: str,
    sha256: str | None = None,
    total: int | None = None,
    replace: bool = False,
) -> dict[str, Any]:
    """Finish a resumable upload: verify the digest, then rename it into place.

    A repeated completion of an already finished file is idempotent: a client
    that lost the response gets the same payload instead of a conflict.
    """
    directory = upload_dir(config, session_id)
    clean = sanitize_name(name)
    target = _contained(directory, directory / clean)
    part = _part_path(directory, clean)
    if target.is_dir():
        raise UploadError(409, f"a directory named {clean} already exists in the session")
    if not part.is_file():
        if target.is_file():
            return _upload_payload(target, clean)
        raise UploadError(409, "no bytes were received for this upload")
    size = part.stat().st_size
    if total is not None and size != total:
        raise UploadError(422, f"received {size} of {total} bytes")
    digest = _sha256_file(part)
    declared = (sha256 or "").strip().lower()
    if declared and declared != digest:
        raise UploadError(422, "the assembled file does not match the declared sha256")
    if target.exists() and not replace:
        raise UploadError(409, f"upload already exists: {clean} (replace to overwrite)")
    try:
        os.replace(part, target)
        _fsync_dir(directory)
    except OSError as exc:
        raise UploadError(503, f"cannot store the upload: {exc}") from exc
    return _upload_payload(target, clean)


def promote_uploads(
    config: LoomConfig,
    *,
    session_id: str,
    names: Sequence[str] | None = None,
    subdir: str | None = None,
) -> dict[str, Any]:
    """Move uploads into the session's data directory and return it.

    The data directory is a dedicated data/ sub-directory of the session inbox:
    the profiler then walks only real inputs, while partial files and the trash
    stay out of it. Files are moved, not copied, so the same bytes are not
    stored twice; the caller records the result as the session data_dir.
    """
    source = _session_dir(config, session_id, create=False)
    if not source.is_dir():
        raise UploadError(404, "the session has no uploads")
    selected = (
        [sanitize_name(item) for item in names]
        if names
        else [
            entry.name
            for entry in sorted(source.iterdir())
            if entry.is_file() and not entry.name.startswith(".")
        ]
    )
    if not selected:
        raise UploadError(422, "there is nothing to promote")
    folder = sanitize_name(subdir) if subdir and subdir.strip() else None
    root = source / DATA_DIRNAME
    if folder is not None:
        root = root / folder
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UploadError(503, f"the data directory is not writable: {exc}") from exc
    data_dir = _contained(source, root)
    moved: list[str] = []
    for clean in selected:
        origin = _contained(source, source / clean)
        if not origin.is_file():
            raise UploadError(404, f"unknown upload: {clean}")
        destination = _contained(data_dir, data_dir / clean)
        try:
            os.replace(origin, destination)
        except OSError as exc:
            raise UploadError(503, f"cannot move {clean} into the data directory: {exc}") from exc
        moved.append(clean)
    _fsync_dir(data_dir)
    return {
        "session_id": session_id,
        "data_dir": str(data_dir),
        "moved": moved,
        "files": len(moved),
    }


def list_uploads(config: LoomConfig, *, session_id: str) -> dict[str, Any]:
    """Every file of one session, sorted by name; bookkeeping entries are hidden.

    Reading never creates the session directory: a session with no uploads
    (or a read-only upload root) lists as empty instead of failing.
    """
    directory = _session_dir(config, session_id, create=False)
    files: list[dict[str, Any]] = []
    if directory.is_dir():
        for entry in directory.iterdir():
            if entry.name.startswith(".") or not entry.is_file():
                continue
            try:
                resolved = _contained(directory, entry)
            except UploadError:
                continue
            stat = resolved.stat()
            files.append(
                {
                    "name": entry.name,
                    "size": stat.st_size,
                    "mtime": stat.st_mtime,
                    "kind": detect_kind(resolved),
                }
            )
    files.sort(key=lambda item: item["name"])
    return {"session_id": session_id, "root": str(directory), "files": files}


def delete_upload(config: LoomConfig, *, session_id: str, name: str) -> dict[str, Any]:
    """Move one upload into the session trash, keeping it recoverable."""
    directory = _session_dir(config, session_id, create=False)
    clean = sanitize_name(name)
    target = _contained(directory, directory / clean)
    if not target.is_file():
        raise UploadError(404, f"unknown upload: {clean}")
    trash = directory / _TRASH
    try:
        trash.mkdir(exist_ok=True)
    except OSError as exc:
        raise UploadError(503, f"upload trash is not writable: {exc}") from exc
    stamp = int(time.time())
    destination = _contained(directory, trash / f"{stamp}-{clean}")
    suffix = 1
    while destination.exists():
        destination = _contained(directory, trash / f"{stamp}-{suffix}-{clean}")
        suffix += 1
    try:
        os.replace(target, destination)
    except OSError as exc:
        raise UploadError(503, f"cannot move {clean} into the trash: {exc}") from exc
    return {"deleted": clean}


def _head(path: Path, limit: int = 4096) -> bytes:
    try:
        with path.open("rb") as handle:
            return handle.read(limit)
    except OSError as exc:
        raise UploadError(503, f"cannot read {path.name}: {exc}") from exc


def _looks_like_pdb(head: bytes) -> bool:
    return head.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(_PDB_MAGIC)


def detect_kind(path: Path) -> str:
    """Viewer kind of one file, from its extension plus magic bytes.

    gzip and zip containers are "binary": their contents are only meaningful
    after decompression, so the viewer offers a download instead of a parse.
    """
    head = _head(path)
    suffix = Path(path.name.lower()).suffix
    if head[:2] == _GZIP_MAGIC or head[:4] in _ZIP_MAGIC:
        return "binary"
    if suffix in _STRUCTURE_SUFFIXES or _looks_like_pdb(head):
        return "structure"
    if b"\x00" in head:
        # A NUL byte means binary whatever the extension claims: a ".csv" of
        # random bytes must not be parsed as a table.
        return "binary"
    sniffed = detect_format(path)
    if sniffed == "fasta":
        return "fasta"
    if sniffed == "vcf":
        return "vcf"
    if sniffed in {"csv", "tsv", "table"}:
        return "table"
    if sniffed in {"fastq", "gff", "gtf"}:
        return "text"
    if sniffed in {"bam", "bcf", "cram", "h5ad", "parquet"}:
        return "binary"
    if suffix in _FASTA_SUFFIXES:
        return "fasta"
    if suffix in _TABLE_SUFFIXES:
        return "table"
    if suffix == ".vcf":
        return "vcf"
    return "text"


def binary_note(path: Path) -> str:
    """Why a binary upload has no text preview."""
    head = _head(path, 8)
    if head[:2] == _GZIP_MAGIC:
        return "gzip-compressed file; download it to open the contents"
    if head[:4] in _ZIP_MAGIC:
        return "zip archive; download it to open the contents"
    return "binary file; no text preview"
