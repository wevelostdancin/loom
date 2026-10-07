"""Artifact storage — ArtifactStore protocol + LocalStore (WP5, plan §2 WP5).

MVP storage is a local folder ``runs/{session_id}/`` (§16: MinIO bucket
``reproduce-runs`` with keys ``runs/{session_id}/{date}/...`` — deferred
until the MinIO placement question is resolved, plan §4 open question №3).
The :class:`ArtifactStore` protocol is the seam: swapping in a ``MinioStore``
must not touch the rest of the code (plan §2 WP5).

Keys are opaque strings of the form ``runs/{session_id}/{name}``; the store
maps them onto its physical layout. Names are validated to prevent path
traversal (no ``..`` segments, no absolute paths).
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Protocol, runtime_checkable

__all__ = ["ArtifactStore", "LocalStore"]


@runtime_checkable
class ArtifactStore(Protocol):
    """Storage seam for run artifacts (report, RO-Crate, trace, outputs).

    Implementations: :class:`LocalStore` (MVP); ``MinioStore`` — v1.0 (§16).
    """

    def put_bytes(self, session_id: str, name: str, data: bytes) -> str:
        """Store bytes under ``name`` for the session; return the artifact key."""
        ...  # pragma: no cover

    def put_file(self, session_id: str, name: str, source: Path) -> str:
        """Store a file under ``name`` for the session; return the artifact key."""
        ...  # pragma: no cover

    def read_bytes(self, key: str) -> bytes:
        """Read artifact bytes by key.

        Raises:
            FileNotFoundError: Unknown key.
            ValueError: Malformed key.

        """
        ...  # pragma: no cover

    def exists(self, key: str) -> bool:
        """Whether the artifact key is present."""
        ...  # pragma: no cover

    def local_path(self, key: str) -> Path | None:
        """Filesystem path for the key, or ``None`` for non-local stores."""
        ...  # pragma: no cover


def _validate_name(name: str) -> str:
    """Reject path-traversal artifact names (``..``, absolute paths)."""
    candidate = Path(name)
    if candidate.is_absolute() or ".." in candidate.parts or not candidate.parts:
        raise ValueError(f"invalid artifact name: {name!r}")
    return name


class LocalStore:
    """Local-folder artifact store rooted at ``root`` (MVP, plan §2 WP5).

    Layout: ``{root}/runs/{session_id}/{name}`` — the key is the path
    relative to ``root`` (§16 key scheme without the date segment).

    Args:
        root: Storage root directory (created lazily on first write).

    """

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root)

    def _path(self, key: str) -> Path:
        """Map an artifact key onto a physical path under the root."""
        relative = Path(key)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError(f"invalid artifact key: {key!r}")
        return self._root / relative

    def put_bytes(self, session_id: str, name: str, data: bytes) -> str:
        """Store bytes under ``runs/{session_id}/{name}``; return the key."""
        _validate_name(name)
        key = f"runs/{session_id}/{name}"
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return key

    def put_file(self, session_id: str, name: str, source: Path) -> str:
        """Copy a file into ``runs/{session_id}/{name}``; return the key."""
        _validate_name(name)
        key = f"runs/{session_id}/{name}"
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, path)
        return key

    def read_bytes(self, key: str) -> bytes:
        """Read artifact bytes by key.

        Raises:
            FileNotFoundError: Unknown key.
            ValueError: Malformed key.

        """
        return self._path(key).read_bytes()

    def exists(self, key: str) -> bool:
        """Whether the artifact key is present."""
        try:
            return self._path(key).is_file()
        except ValueError:
            return False

    def local_path(self, key: str) -> Path | None:
        """Filesystem path for the key (LocalStore is always local)."""
        try:
            return self._path(key)
        except ValueError:
            return None
