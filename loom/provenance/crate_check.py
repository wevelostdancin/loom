"""Independent RO-Crate check: an external contract, not a Loom feature.

A crate is only worth something if someone who did not run Loom can verify it.
This module reads ro-crate-metadata.json with nothing but the standard library
and answers three questions: is it a valid RO-Crate descriptor, does it describe
a root dataset, and does every part it claims actually exist inside the crate.

It is deliberately strict about the parts. A crate whose hasPart names a file
that is missing, absolute, outside the crate or reached through a symlink is not
a reproduction package, and saying so is the whole point of a validator.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = ["MAX_DESCRIPTOR_BYTES", "METADATA_NAME", "CrateProblem", "CrateReport", "check_crate"]

#: File name of the descriptor inside a crate directory.
METADATA_NAME = "ro-crate-metadata.json"

#: Refuse to parse a descriptor larger than this: a hostile package must not be
#: able to exhaust the memory of the validator that checks it.
MAX_DESCRIPTOR_BYTES = 64 * 1024 * 1024

#: The only context a RO-Crate descriptor may declare (1.0 and 1.1).
CONTEXT_PREFIX = "https://w3id.org/ro/crate/"


@dataclass(frozen=True)
class CrateProblem:
    """One reason a crate does not verify."""

    code: str
    detail: str


@dataclass(frozen=True)
class CrateReport:
    """What the check found; ok is the only field a caller must read."""

    ok: bool
    path: str
    entities: int
    parts: int
    missing: tuple[str, ...]
    problems: tuple[CrateProblem, ...]


def _descriptor(path: Path) -> Path | None:
    """The metadata file of a crate directory, or the file itself."""
    if path.is_dir():
        candidate = path / METADATA_NAME
        return candidate if candidate.is_file() else None
    return path if path.is_file() else None


def _entity_ids(graph: list[Any]) -> set[str]:
    return {
        str(item.get("@id"))
        for item in graph
        if isinstance(item, dict) and isinstance(item.get("@id"), str)
    }


def _types(entity: Any) -> set[str]:
    if not isinstance(entity, dict):
        return set()
    raw = entity.get("@type")
    if isinstance(raw, str):
        return {raw}
    if isinstance(raw, list):
        return {str(item) for item in raw}
    return set()


def _context_references_crate(value: Any) -> bool:
    """Whether @context is the RO-Crate context (a list is legal too)."""
    items = value if isinstance(value, list) else [value]
    return any(isinstance(item, str) and item.startswith(CONTEXT_PREFIX) for item in items)


def _part_ids(entity: Any) -> tuple[list[str], int]:
    """The hasPart ids of one entity, in order, and how many were unusable."""
    if not isinstance(entity, dict):
        return [], 0
    raw = entity.get("hasPart")
    items = raw if isinstance(raw, list) else [raw]
    ids: list[str] = []
    invalid = 0
    for item in items:
        value = item.get("@id") if isinstance(item, dict) else item
        if not isinstance(value, str) or not value:
            invalid += 1
            continue
        if value not in ids:
            ids.append(value)
    return ids, invalid


def _is_remote(part: str) -> bool:
    """A URI is not a file of the crate (http(s), file:, urn:, ...)."""
    return "://" in part or part.startswith("urn:")


def _inside_crate(base: Path, part: str) -> tuple[Path | None, str | None]:
    """The path of a declared part, or the code of the reason it is refused.

    A crate may only name files inside itself: an absolute path, a ".." escape
    or a symlinked component would let the validator bless a package whose
    "part" is somebody else's file.
    """
    raw = Path(part)
    if raw.is_absolute():
        return None, "part_outside_crate"
    # A symlinked component is named first: it is the precise reason, and it
    # also covers the link that points outside the crate.
    for index in range(1, len(raw.parts) + 1):
        if base.joinpath(*raw.parts[:index]).is_symlink():
            return None, "part_is_symlink"
    root = base.resolve(strict=False)
    candidate = base / raw
    try:
        candidate.resolve(strict=False).relative_to(root)
    except (OSError, ValueError):
        return None, "part_outside_crate"
    return candidate, None


def check_crate(path: str | Path) -> CrateReport:
    """Validate one crate directory or descriptor file.

    Args:
        path: A crate directory (containing ro-crate-metadata.json) or the
            descriptor file itself. Both forms check the parts: a descriptor
            alone still tells where its siblings must be.

    Returns:
        A report; ok is False when any problem was found.
    """
    target = Path(path)
    descriptor = _descriptor(target)
    if descriptor is None:
        return CrateReport(
            ok=False,
            path=str(target),
            entities=0,
            parts=0,
            missing=(),
            problems=(CrateProblem("missing_descriptor", f"no {METADATA_NAME} at {target}"),),
        )
    try:
        size = descriptor.stat().st_size
    except OSError as exc:
        return CrateReport(
            ok=False,
            path=str(descriptor),
            entities=0,
            parts=0,
            missing=(),
            problems=(CrateProblem("unreadable_descriptor", str(exc)),),
        )
    if size > MAX_DESCRIPTOR_BYTES:
        return CrateReport(
            ok=False,
            path=str(descriptor),
            entities=0,
            parts=0,
            missing=(),
            problems=(
                CrateProblem(
                    "descriptor_too_large",
                    f"{size} bytes exceeds {MAX_DESCRIPTOR_BYTES}",
                ),
            ),
        )
    try:
        payload = json.loads(descriptor.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        return CrateReport(
            ok=False,
            path=str(descriptor),
            entities=0,
            parts=0,
            missing=(),
            problems=(CrateProblem("unreadable_descriptor", str(exc)),),
        )

    problems: list[CrateProblem] = []
    if not isinstance(payload, dict):
        problems.append(CrateProblem("not_an_object", "the descriptor is not a JSON object"))
        payload = {}
    if not _context_references_crate(payload.get("@context")):
        problems.append(CrateProblem("missing_context", "@context does not reference RO-Crate"))
    graph = payload.get("@graph")
    if not isinstance(graph, list):
        problems.append(CrateProblem("missing_graph", "@graph is not a list"))
        graph = []

    ids = _entity_ids(graph)
    roots = [item for item in graph if isinstance(item, dict) and item.get("@id") == "./"]
    root = roots[0] if roots else None
    if root is None:
        problems.append(CrateProblem("missing_root", "no entity with @id ./"))
    elif len(roots) > 1:
        problems.append(CrateProblem("duplicate_root", f"{len(roots)} entities with @id ./"))
    elif "Dataset" not in _types(root):
        problems.append(CrateProblem("root_is_not_a_dataset", "the root entity is not a Dataset"))

    metadata = next(
        (item for item in graph if isinstance(item, dict) and item.get("@id") == METADATA_NAME),
        None,
    )
    if metadata is None:
        problems.append(
            CrateProblem("missing_metadata_entity", f"no entity with @id {METADATA_NAME}")
        )
    elif not (isinstance(metadata.get("about"), dict) and metadata["about"].get("@id") == "./"):
        problems.append(
            CrateProblem("metadata_about_root", f"{METADATA_NAME} does not describe ./")
        )

    # Every claimed part must be described by the graph AND exist inside the
    # crate. The check runs for a descriptor path too: the siblings are known
    # from its parent, and skipping it made a broken package verify green.
    base = descriptor.parent
    parts, invalid = _part_ids(root) if root is not None else ([], 0)
    if invalid:
        problems.append(CrateProblem("invalid_has_part", f"{invalid} unusable hasPart entry(s)"))
    missing: list[str] = []
    for part in parts:
        if _is_remote(part) or part == "./":
            continue
        if part not in ids:
            problems.append(CrateProblem("part_not_described", part))
        candidate, refused = _inside_crate(base, part)
        if refused is not None:
            problems.append(CrateProblem(refused, part))
            continue
        if candidate is not None and not candidate.exists():
            missing.append(part)
    if missing:
        problems.append(CrateProblem("missing_files", ", ".join(sorted(missing))))

    return CrateReport(
        ok=not problems,
        path=str(descriptor),
        entities=len(graph),
        parts=len(parts),
        missing=tuple(sorted(missing)),
        problems=tuple(problems),
    )
