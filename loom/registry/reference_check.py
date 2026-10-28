"""Validation of user-provided references (docs/pilot.md, D3 path A).

Pure stdlib and file-based: the local reference store
(:mod:`loom.registry.reference_local`) runs these checks before copying
anything, and a failure is a refusal — invariant 8 requires contig names to
match before a run starts.
"""

from __future__ import annotations

import gzip
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import IO

#: Annotation format names understood by the store.
AnnotationFormat = str

_GZIP_SUFFIXES = (".gz", ".bgz")
_MITO_ALIASES = frozenset({"m", "mt", "mito", "mitochondria", "mitochondrion", "mitochondrial"})
_GTF_ATTRIBUTE = re.compile(r'[A-Za-z_][\w.]*\s+"[^"]*"')
_GFF3_ATTRIBUTE = re.compile(r"[A-Za-z_][\w.]*=[^;]*")
_MAX_EXAMPLES = 3


@dataclass(frozen=True)
class ContigOverlap:
    """How well FASTA contig names and annotation seqids agree.

    Names are compared after normalisation (the ``chr`` prefix and the
    mitochondrial aliases are ignored); the tuples keep the original spelling so
    a refusal can show the user exactly what to fix.

    Attributes:
        shared: FASTA contig names that have a matching annotation seqid.
        only_fasta: FASTA contigs the annotation never mentions.
        only_annotation: annotation seqids missing from the FASTA.
        ratio: ``len(shared) / max(len(fasta), len(annotation))``; 0.0 when
            either side has no contigs.
        suggestions: human-readable hints for a refusal message.

    """

    shared: tuple[str, ...]
    only_fasta: tuple[str, ...]
    only_annotation: tuple[str, ...]
    ratio: float
    suggestions: tuple[str, ...]


def open_text(path: str | Path) -> IO[str]:
    """Open ``path`` for reading, transparently decompressing gzip.

    Gzip is detected by suffix (``.gz``/``.bgz``). Undecodable bytes are
    replaced instead of raising, so a broken line shows up as a reported
    problem rather than crashing the caller.
    """
    source = Path(path)
    if source.suffix.lower() in _GZIP_SUFFIXES:
        return gzip.open(source, "rt", encoding="utf-8", errors="replace")
    return source.open("r", encoding="utf-8", errors="replace")


def _fasta_records(path: Path) -> Iterator[tuple[str, int]]:
    """Yield ``(contig name, sequence length)`` in file order."""
    name: str | None = None
    length = 0
    with open_text(path) as handle:
        for raw in handle:
            line = raw.strip()
            if not line:
                continue
            if line.startswith(">"):
                if name is not None:
                    yield name, length
                fields = line[1:].split()
                name = fields[0] if fields else ""
                length = 0
            elif name is not None:
                length += len(line)
    if name is not None:
        yield name, length


def fasta_contigs(fasta: str | Path) -> list[str]:
    """Contig names in file order, duplicates removed (first occurrence wins)."""
    return list(dict.fromkeys(name for name, _ in _fasta_records(Path(fasta))))


def check_fasta(fasta: str | Path) -> list[str]:
    """Return the problems that make ``fasta`` unusable (empty list = fine).

    Missing/empty files, a file without headers, duplicate contig names and
    contigs with no sequence are the failures that would otherwise surface as a
    silent wrong reference downstream.
    """
    path = Path(fasta)
    if not path.is_file():
        return [f"fasta: file not found: {path}"]
    if path.stat().st_size == 0:
        return [f"fasta: file is empty: {path}"]
    try:
        records = list(_fasta_records(path))
    except (OSError, EOFError) as exc:
        return [f"fasta: cannot be read: {exc}"]
    if not records:
        return ["fasta: no headers found (expected '>' at the start of a contig)"]

    problems: list[str] = []
    counts = Counter(name for name, _ in records)
    duplicates = [f"{name} ({count}x)" for name, count in counts.items() if count > 1]
    if duplicates:
        problems.append(f"fasta: duplicate contig names: {_examples(duplicates)}")
    empty: list[str] = []
    for name, length in records:
        if length == 0 and name not in empty:
            empty.append(name)
    if empty:
        problems.append(f"fasta: contigs with an empty sequence: {_examples(empty)}")
    return problems


def _annotation_columns(path: Path) -> Iterator[tuple[int, list[str]]]:
    """Yield ``(line number, tab-separated columns)`` for annotation data lines."""
    with open_text(path) as handle:
        for lineno, raw in enumerate(handle, 1):
            line = raw.rstrip("\r\n")
            if not line.strip():
                continue
            if line.startswith("##FASTA"):
                break  # embedded FASTA in GFF3 is not annotation
            if line.startswith("#"):
                continue
            yield lineno, line.split("\t")


def annotation_contigs(annotation: str | Path) -> list[str]:
    """Seqids in annotation order, duplicates removed (first occurrence wins)."""
    seqids = (
        cols[0].strip() for _, cols in _annotation_columns(Path(annotation)) if cols[0].strip()
    )
    return list(dict.fromkeys(seqids))


def detect_annotation_format(annotation: str | Path) -> str:
    """Return ``"gtf"``, ``"gff3"`` or ``"unknown"`` from the file content.

    The ``##gff-version 3`` directive wins; otherwise the first data line with
    nine columns decides: ``key "value"`` attributes mean GTF, ``key=value``
    attributes mean GFF3.
    """
    path = Path(annotation)
    if not path.is_file():
        return "unknown"
    try:
        with open_text(path) as handle:
            for raw in handle:
                line = raw.strip()
                if not line:
                    continue
                if line.startswith("##gff-version"):
                    return "gff3" if line.split()[-1] == "3" else "unknown"
                if line.startswith("##FASTA"):
                    break
                if line.startswith("#"):
                    continue
                columns = line.split("\t")
                if len(columns) != 9:
                    continue
                if _GTF_ATTRIBUTE.search(columns[8]):
                    return "gtf"
                if _GFF3_ATTRIBUTE.search(columns[8]):
                    return "gff3"
    except (OSError, EOFError):
        return "unknown"
    return "unknown"


def check_annotation(annotation: str | Path) -> list[str]:
    """Return the problems that make ``annotation`` unusable (empty list = fine).

    Malformed lines are counted and summarised, never raised: a broken
    annotation is bad input, which the caller turns into a refusal.
    """
    path = Path(annotation)
    if not path.is_file():
        return [f"annotation: file not found: {path}"]
    problems: list[str] = []
    if detect_annotation_format(path) == "unknown":
        problems.append("annotation: unknown format (expected GTF or GFF3)")
    malformed: list[int] = []
    empty_seqid: list[int] = []
    try:
        for lineno, columns in _annotation_columns(path):
            if len(columns) != 9:
                malformed.append(lineno)
            elif not columns[0].strip():
                empty_seqid.append(lineno)
    except (OSError, EOFError) as exc:
        problems.append(f"annotation: cannot be read: {exc}")
        return problems
    if malformed:
        problems.append(
            f"annotation: {len(malformed)} malformed lines "
            f"(expected 9 tab-separated columns), first at line {malformed[0]}"
        )
    if empty_seqid:
        problems.append(
            f"annotation: {len(empty_seqid)} lines with an empty seqid, "
            f"first at line {empty_seqid[0]}"
        )
    return problems


def _contig_key(name: str) -> str:
    """Comparison key: no ``chr`` prefix, case-folded, mitochondria unified."""
    key = name.strip().casefold()
    if key.startswith("chr") and len(key) > 3:
        key = key[3:]
    return "mt" if key in _MITO_ALIASES else key


def _examples(items: list[str]) -> str:
    shown = ", ".join(items[:_MAX_EXAMPLES])
    hidden = len(items) - _MAX_EXAMPLES
    return f"{shown} (+{hidden} more)" if hidden > 0 else shown


def _suggestions(only_fasta: tuple[str, ...], only_annotation: tuple[str, ...]) -> tuple[str, ...]:
    hints: list[str] = []
    if only_fasta:
        hints.append(f"fasta contigs missing from the annotation: {_examples(list(only_fasta))}")
    if only_annotation:
        hints.append(
            f"annotation seqids missing from the fasta: {_examples(list(only_annotation))}"
        )
    if not hints:
        hints.append("contig names match")
    return tuple(hints)


def contig_overlap(fasta: str | Path, annotation: str | Path) -> ContigOverlap:
    """Compare FASTA contig names with annotation seqids.

    ``chr1``/``1`` and ``chrM``/``MT``/``mito`` are the same contig.
    """
    fasta_by_key: dict[str, str] = {}
    for name in fasta_contigs(fasta):
        fasta_by_key.setdefault(_contig_key(name), name)
    annotation_by_key: dict[str, str] = {}
    for name in annotation_contigs(annotation):
        annotation_by_key.setdefault(_contig_key(name), name)

    shared = tuple(fasta_by_key[key] for key in fasta_by_key if key in annotation_by_key)
    only_fasta = tuple(name for key, name in fasta_by_key.items() if key not in annotation_by_key)
    only_annotation = tuple(
        name for key, name in annotation_by_key.items() if key not in fasta_by_key
    )
    total = max(len(fasta_by_key), len(annotation_by_key))
    return ContigOverlap(
        shared=shared,
        only_fasta=only_fasta,
        only_annotation=only_annotation,
        ratio=len(shared) / total if total else 0.0,
        suggestions=_suggestions(only_fasta, only_annotation),
    )


def require_contig_overlap(
    fasta: str | Path, annotation: str | Path, min_ratio: float = 0.5
) -> ContigOverlap:
    """Return the overlap, or raise ``ValueError`` when it is below ``min_ratio``.

    Raises:
        ValueError: Fewer than ``min_ratio`` of the contig names match; the
            message names example contigs from both sides.

    """
    overlap = contig_overlap(fasta, annotation)
    if overlap.ratio < min_ratio:
        raise ValueError(
            "reference contig names do not match: "
            f"{overlap.ratio:.0%} shared, need at least {min_ratio:.0%}; "
            + "; ".join(overlap.suggestions)
        )
    return overlap


__all__ = [
    "AnnotationFormat",
    "ContigOverlap",
    "annotation_contigs",
    "check_annotation",
    "check_fasta",
    "contig_overlap",
    "detect_annotation_format",
    "fasta_contigs",
    "open_text",
    "require_contig_overlap",
]
