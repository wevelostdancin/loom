"""Download and archive helpers for the reference data plane (§6.5).

Deliberately stdlib-only: ``urllib.request`` for downloads, ``tarfile`` /
``zipfile`` for extraction, ``hashlib`` for checksums. The helpers know
nothing about ``ReferenceEntry`` — ``loom.registry.references`` composes
them — so they are importable and testable without touching the registry.
"""

from __future__ import annotations

import hashlib
import os
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Callable
from os import getenv
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from urllib.request import urlopen

if TYPE_CHECKING:
    from loom.agent.tools.network import Resolver

#: Archive extensions the reference data plane understands, longest first.
ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".zip")

#: Callable that places the bytes behind ``url`` at ``dest`` (default: download).
#: A return value is ignored; injection exists for tests and alternate transports.
Fetcher = Callable[[str, str | Path], object]

_CHUNK_SIZE = 1024 * 1024

#: Socket timeout for a reference download, in seconds.
DOWNLOAD_TIMEOUT_S = 120.0

#: Hard cap on a downloaded reference (a genome + annotation is a few GB;
#: anything past this is treated as a misconfigured locator, not data).
MAX_DOWNLOAD_BYTES = int(getenv("LOOM_REFERENCE_MAX_BYTES", str(64 * 1024**3)))


def sha256_file(path: str | Path) -> str:
    """Return the lowercase hex sha256 of a file's bytes."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def archive_suffix(name: str) -> str:
    """Return the recognised archive suffix of ``name``, or ``""``."""
    lowered = name.lower()
    for suffix in ARCHIVE_SUFFIXES:
        if lowered.endswith(suffix):
            return suffix
    return ""


def download(url: str, dest: str | Path) -> Path:
    """Download ``url`` to ``dest`` atomically (temp file + rename).

    Args:
        url: ``http(s)://`` or ``file://`` URL.
        dest: Destination file path.

    Returns:
        The destination path.

    Raises:
        OSError: The URL cannot be read.
        urllib.error.URLError: The server is unreachable.

    """
    target = Path(dest)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".part", dir=target.parent)
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        with urlopen(url, timeout=DOWNLOAD_TIMEOUT_S) as response, temp_path.open("wb") as out:
            written = 0
            while True:
                chunk = response.read(_CHUNK_SIZE)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_DOWNLOAD_BYTES:
                    raise ValueError(
                        f"reference download exceeds {MAX_DOWNLOAD_BYTES} bytes: {url} "
                        "(raise LOOM_REFERENCE_MAX_BYTES if this is legitimate)"
                    )
                out.write(chunk)
        temp_path.replace(target)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return target


def safe_download(url: str, dest: str | Path, *, resolver: Resolver | None = None) -> Path:
    """SSRF-safe counterpart of ``download`` for agent-supplied locators.

    An http(s) URL is validated and its connection pinned to a public IP before
    a single byte is read; ``file://`` and plain local paths keep the original
    local/admin behaviour. The body is streamed under the same byte cap.
    """
    if urlsplit(url).scheme not in {"http", "https"}:
        return download(url, dest)
    # Imported here so the low-level data plane does not depend on the agent
    # tool package at import time (the two modules otherwise stay independent).
    from loom.agent.tools.network import open_public_url

    target = Path(dest)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".part", dir=target.parent)
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        with (
            open_public_url(url, resolver=resolver, timeout_s=DOWNLOAD_TIMEOUT_S) as response,
            temp_path.open("wb") as out,
        ):
            written = 0
            while True:
                chunk = response.read(_CHUNK_SIZE)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_DOWNLOAD_BYTES:
                    raise ValueError(
                        f"reference download exceeds {MAX_DOWNLOAD_BYTES} bytes: {url} "
                        "(raise LOOM_REFERENCE_MAX_BYTES if this is legitimate)"
                    )
                out.write(chunk)
        temp_path.replace(target)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return target


def _safe_member_path(dest: Path, name: str) -> Path:
    """Resolve an archive member name under ``dest``, rejecting escapes."""
    pure = PurePosixPath(name.replace("\\", "/"))
    if pure.is_absolute():
        raise ValueError(f"archive member escapes destination: {name!r}")
    resolved = (dest / pure).resolve()
    root = dest.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"archive member escapes destination: {name!r}")
    return resolved


def _extract_tar(archive: Path, dest: Path) -> None:
    with tarfile.open(archive, "r:*") as tar:
        for member in tar.getmembers():
            _safe_member_path(dest, member.name)
            if member.issym() or member.islnk():
                link_target = (dest / member.name).parent / member.linkname
                if not link_target.resolve().is_relative_to(dest.resolve()):
                    raise ValueError(f"archive member link escapes destination: {member.name!r}")
        if sys.version_info >= (3, 12):
            tar.extractall(dest, filter="data")
        else:
            tar.extractall(dest)


def _extract_zip(archive: Path, dest: Path) -> None:
    with zipfile.ZipFile(archive) as zipped:
        for name in zipped.namelist():
            _safe_member_path(dest, name)
        zipped.extractall(dest)


def extract_archive(archive: str | Path, dest: str | Path) -> Path:
    """Extract a ``.tar.gz`` / ``.tgz`` / ``.zip`` archive into ``dest``.

    Every member must resolve inside ``dest``; a member such as ``../evil``
    is rejected with ``ValueError`` before anything is written.

    Args:
        archive: Path to the archive file.
        dest: Destination directory (created if absent).

    Returns:
        The destination directory.

    Raises:
        ValueError: Unknown archive format or a member escapes ``dest``.

    """
    source = Path(archive)
    target = Path(dest)
    suffix = archive_suffix(source.name)
    if not suffix:
        raise ValueError(
            f"unsupported archive format: {source.name} "
            f"(expected one of {', '.join(ARCHIVE_SUFFIXES)})"
        )
    target.mkdir(parents=True, exist_ok=True)
    try:
        if suffix == ".zip":
            _extract_zip(source, target)
        else:
            _extract_tar(source, target)
    except (tarfile.TarError, zipfile.BadZipFile) as exc:
        # Callers catch ValueError (the "bad input" contract); a corrupt
        # archive is bad input, not an internal error.
        raise ValueError(f"corrupt archive {source.name}: {exc}") from exc
    return target


__all__ = [
    "ARCHIVE_SUFFIXES",
    "DOWNLOAD_TIMEOUT_S",
    "MAX_DOWNLOAD_BYTES",
    "Fetcher",
    "archive_suffix",
    "download",
    "extract_archive",
    "safe_download",
    "sha256_file",
]
