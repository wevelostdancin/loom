"""Checksum pinning for references/registry.yaml (Task 9).

Computes real sha256 checksums for registry entries and writes them back into
the registry together with the pin's source and date. The hashed source is
either the entry's locator (an http(s):// URL is downloaded through an
injectable Fetcher) or a local file / directory supplied by the admin
(--file on the CLI).

Checksum rules follow the registry data plane (§6.5): a file is hashed as its
own bytes (loom.registry.fetch.sha256_file), a directory as
loom.registry.references.hash_tree.

The registry is edited surgically at line level so the format documentation
comments in references/registry.yaml survive a pin.
"""

from __future__ import annotations

import os
import re
import tempfile
import uuid
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

import yaml

from loom.registry.fetch import Fetcher, download, sha256_file
from loom.registry.references import (
    PLACEHOLDER_SHA256,
    ReferenceEntry,
    hash_tree,
)

__all__ = [
    "PinResult",
    "entry_name",
    "hash_source",
    "pin_entry",
    "select_entries",
    "update_registry_entry",
    "verify_entry",
]


@dataclass(frozen=True)
class PinResult:
    """What pin_entry wrote into the registry."""

    name: str
    sha256: str
    pinned_from: str


def entry_name(entry: ReferenceEntry) -> str:
    """CLI name of an entry: organism/assembly (the identity's short form)."""
    return f"{entry.organism}/{entry.assembly}"


def select_entries(
    entries: list[ReferenceEntry], name: str | None, *, all_: bool
) -> list[ReferenceEntry]:
    """Pick entries by name (exact organism/assembly or unique organism) or all.

    Raises:
        ValueError: Neither name nor --all, unknown or ambiguous name.

    """
    if all_ and name is not None:
        raise ValueError("--all does not take a reference name")
    if all_:
        return list(entries)
    if name is None:
        raise ValueError("give a reference name (organism/assembly) or --all")
    matches = [entry for entry in entries if entry_name(entry) == name]
    if not matches:
        matches = [entry for entry in entries if entry.organism == name]
    if len(matches) == 1:
        return matches
    known = ", ".join(entry_name(entry) for entry in entries) or "(registry is empty)"
    if not matches:
        raise ValueError(f"unknown reference {name!r}; known: {known}")
    raise ValueError(f"ambiguous reference name {name!r}; known: {known}")


def _is_url(source: str) -> bool:
    return urlparse(source).scheme in ("http", "https")


def hash_source(source: str, *, fetcher: Fetcher | None = None) -> str:
    """sha256 of a local file, a directory tree, or a downloaded URL.

    Args:
        source: Local path or http(s):// URL.
        fetcher: Download function (url, dest); defaults to
            loom.registry.fetch.download.

    Returns:
        Lowercase hex sha256.

    Raises:
        ValueError: source is not a URL and does not exist.

    """
    if _is_url(source):
        with tempfile.TemporaryDirectory(prefix="loom-pin-") as tmp:
            destination = Path(tmp) / (Path(urlparse(source).path).name or "download")
            (fetcher or download)(source, destination)
            return sha256_file(destination)
    path = Path(source)
    if path.is_dir():
        return hash_tree(path)
    if path.is_file():
        return sha256_file(path)
    raise ValueError(f"source not found: {source}")


def pin_entry(
    registry: Path,
    entry: ReferenceEntry,
    *,
    file: Path | None = None,
    fetcher: Fetcher | None = None,
) -> PinResult:
    """Compute the checksum of one entry and write the pin into registry.

    Args:
        registry: Path to references/registry.yaml (edited in place).
        entry: The entry as loaded from registry.
        file: Local file / directory an admin placed on the volume; hashed
            instead of the locator and recorded as the new locator.
        fetcher: Download function for URL locators (tests inject a mock).

    Returns:
        The written pin.

    Raises:
        ValueError: No source to hash, or the registry cannot be updated.

    """
    source = str(file) if file is not None else entry.locator
    if source is None:
        raise ValueError(
            f"{entry_name(entry)}: no locator — set locator in the registry or pass --file"
        )
    digest = hash_source(source, fetcher=fetcher)
    updates = {"sha256": digest, "pinned_from": source, "pinned_at": date.today().isoformat()}
    if file is not None:
        updates["locator"] = source
    update_registry_entry(registry, entry, updates)
    return PinResult(name=entry_name(entry), sha256=digest, pinned_from=source)


def verify_entry(entry: ReferenceEntry, *, fetcher: Fetcher | None = None) -> tuple[bool, str]:
    """Recompute the checksum from the locator and compare with the pin.

    Returns:
        (ok, report line) — the line names the entry and the verdict.

    """
    name = entry_name(entry)
    if entry.sha256 == PLACEHOLDER_SHA256:
        return False, f"UNPINNED {name} — run 'loom references pin'"
    if entry.locator is None:
        return False, f"NO SOURCE {name} — set locator or pin with --file"
    try:
        actual = hash_source(entry.locator, fetcher=fetcher)
    except (OSError, ValueError) as exc:
        return False, f"ERROR {name} — {exc}"
    if actual == entry.sha256.lower():
        return True, f"ok {name} sha256={actual}"
    return False, f"MISMATCH {name} — expected {entry.sha256}, got {actual}"


_ENTRY_START = re.compile(r"^- ")
_KEY_LINE = re.compile(r"^(?P<indent>\s*)(?P<key>[A-Za-z_][A-Za-z0-9_]*):")


def _yaml_scalar(value: str) -> str:
    """Render value as a correctly quoted single-line YAML scalar."""
    # PyYAML closes plain scalars with a bare "..." document-end marker — drop it.
    return (
        yaml.safe_dump(value, default_flow_style=True, width=4096)
        .strip()
        .removesuffix("\n...")
        .strip()
    )


def _block_ranges(lines: list[str]) -> list[tuple[int, int]]:
    """Line ranges (start, stop) of top-level dash list items."""
    starts = [index for index, line in enumerate(lines) if _ENTRY_START.match(line)]
    return list(zip(starts, [*starts[1:], len(lines)], strict=True))


def update_registry_entry(registry: Path, entry: ReferenceEntry, updates: dict[str, str]) -> None:
    """Rewrite fields of one entry in place, preserving comments and layout.

    The entry is located by its 4-key identity; only the key: value lines at
    the entry's own indentation are touched (nested params keys are left
    alone), and unknown pin fields are inserted next to sha256.

    Raises:
        ValueError: The entry is not found, or is not block-style YAML.

    """
    text = registry.read_text(encoding="utf-8")
    trailing_newline = text.endswith("\n")
    lines = text.splitlines()
    identity = (
        entry.organism,
        entry.assembly,
        entry.source,
        entry.source_release,
    )
    for start, stop in _block_ranges(lines):
        block = lines[start:stop]
        try:
            parsed = yaml.safe_load("\n".join(block))
        except yaml.YAMLError:
            continue
        if not isinstance(parsed, list) or not parsed or not isinstance(parsed[0], dict):
            continue
        item = parsed[0]
        found = (
            item.get("organism"),
            item.get("assembly"),
            item.get("source"),
            item.get("source_release"),
        )
        if found != identity:
            continue
        anchor = None
        indent = ""
        for index, line in enumerate(block):
            match = _KEY_LINE.match(line)
            if (
                match
                and match.group("key") == "sha256"
                and (anchor is None or len(match.group("indent")) < len(indent))
            ):
                anchor, indent = index, match.group("indent")
        if anchor is None:
            raise ValueError(
                f"{entry_name(entry)}: no 'sha256:' line in the registry entry — "
                "unsupported YAML layout (expected block style)"
            )
        inserted: list[str] = []
        for key, value in updates.items():
            rendered = f"{indent}{key}: {_yaml_scalar(value)}"
            for index, line in enumerate(block):
                match = _KEY_LINE.match(line)
                if match and match.group("key") == key and match.group("indent") == indent:
                    block[index] = rendered
                    break
            else:
                inserted.append(rendered)
        block[anchor + 1 : anchor + 1] = inserted
        lines[start:stop] = block
        # Write atomically: a launch re-reads this file on every attempt, and a
        # half-written registry must never surface as "invalid YAML".
        text = "\n".join(lines) + ("\n" if trailing_newline else "")
        temporary = registry.with_name(f".{registry.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_text(text, encoding="utf-8")
            os.replace(temporary, registry)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        return
    raise ValueError(f"{entry_name(entry)}: entry not found in {registry}")
