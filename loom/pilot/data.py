"""Pilot data roots: the only directories a browser may browse or select.

The classic Docker mistake is a host path that does not exist inside the
container. The browser therefore never accepts a free-form path: it lists the
configured roots (LOOM_DATA_ROOTS, set to /data in compose) and navigates
below them. Every selected path is resolved and re-checked for containment, so
symlinks and parent segments do not escape a root.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from pathlib import Path

from loom.core.config import LoomConfig

__all__ = [
    "DataRoot",
    "browse",
    "configured_roots",
    "validate_analysis_inputs",
    "validate_data_dir",
]


@dataclass(frozen=True)
class DataRoot:
    """One browsable directory as shown by the UI."""

    label: str
    path: str
    exists: bool
    writable: bool

    def as_dict(self) -> dict:
        """JSON-ready representation."""
        return asdict(self)


def _resolved(path: Path) -> Path:
    return path.expanduser().resolve(strict=False)


def _writable(path: Path) -> bool:
    return os.access(path, os.W_OK)


def configured_roots(config: LoomConfig) -> list[DataRoot]:
    """The configured data roots, in operator order.

    Empty when LOOM_DATA_ROOTS is unset: the picker is then disabled and the
    UI tells the operator to mount data and configure a root.
    """
    roots: list[DataRoot] = []
    for raw in config.data_roots:
        path = _resolved(Path(raw))
        roots.append(
            DataRoot(
                label=Path(raw).name or str(path),
                path=str(path),
                exists=path.is_dir(),
                writable=path.is_dir() and _writable(path),
            )
        )
    return roots


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _root_path(config: LoomConfig, root: str) -> Path:
    """Resolve a requested root and require it to be one of the configured ones."""
    requested = _resolved(Path(root))
    for entry in configured_roots(config):
        if _resolved(Path(entry.path)) == requested:
            return requested
    raise ValueError(f"data root is not configured: {root}")


def browse(config: LoomConfig, root: str, relative: str = "") -> dict:
    """List the subdirectories of one configured root.

    Args:
        config: Application config (the allowed roots).
        root: One of the configured root paths.
        relative: Path relative to the root (empty = the root itself).

    Returns:
        A mapping with root, relative, path and entries, where each entry is
        name / relative / path.

    Raises:
        ValueError: The root is not configured, or the relative path escapes
            it / is missing / is not a directory.
    """
    root_path = _root_path(config, root)
    if not root_path.is_dir():
        raise ValueError(f"data root does not exist: {root_path}")
    candidate = _resolved(root_path / relative) if relative else root_path
    if not _within(candidate, root_path):
        raise ValueError("path escapes the configured data root")
    if not candidate.is_dir():
        raise ValueError(f"not a directory: {relative or root}")
    entries: list[dict] = []
    try:
        children = sorted(candidate.iterdir(), key=lambda item: item.name.lower())
    except OSError as exc:
        raise ValueError(f"cannot read directory: {exc}") from exc
    for child in children:
        if child.name.startswith("."):
            continue
        try:
            resolved = _resolved(child)
        except OSError:
            continue
        if not _within(resolved, root_path) or not resolved.is_dir():
            continue
        entries.append(
            {
                "name": child.name,
                "relative": str(resolved.relative_to(root_path)),
                "path": str(resolved),
            }
        )
        if len(entries) >= 200:
            break
    return {
        "root": str(root_path),
        "relative": "" if candidate == root_path else str(candidate.relative_to(root_path)),
        "path": str(candidate),
        "entries": entries,
    }


def validate_data_dir(config: LoomConfig, value: str | None) -> str | None:
    """Validate an explicitly selected data directory.

    Returns the resolved path. None passes through (no selection). Raises
    ValueError for an unknown root, a missing directory, or an escape attempt.
    """
    if value is None or not value.strip():
        return None
    roots = configured_roots(config)
    if not roots:
        raise ValueError(
            "the data picker is disabled: set LOOM_DATA_ROOTS to the mounted data directories"
        )
    candidate = _resolved(Path(value))
    if not candidate.is_dir():
        raise ValueError(f"selected data directory does not exist: {value}")
    allowed = [_resolved(Path(entry.path)) for entry in roots if entry.exists]
    if not any(_within(candidate, root) for root in allowed):
        raise ValueError(f"selected data directory is outside the configured data roots: {value}")
    return str(candidate)


def validate_analysis_inputs(config: LoomConfig, inputs: dict[str, str] | None) -> None:
    """Reject absolute analysis inputs outside the configured roots.

    Only absolute paths are checked: relative inputs are resolved against the
    manifest directory by the runner, and the CLI path deliberately keeps its
    existing behaviour. With no roots configured nothing is enforced (a local
    pilot that never set LOOM_DATA_ROOTS).
    """
    roots = [_resolved(Path(entry.path)) for entry in configured_roots(config) if entry.exists]
    if not roots or not inputs:
        return
    for name, value in inputs.items():
        if not isinstance(value, str) or not value:
            continue
        path = Path(value)
        if not path.is_absolute():
            continue
        if not any(_within(_resolved(path), root) for root in roots):
            raise ValueError(f"input {name!r} points outside the configured data roots: {value}")
