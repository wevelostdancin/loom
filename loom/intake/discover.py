"""Non-recursive dataset discovery: fastqs, samplesheets, everything else."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["DatasetFiles", "discover_dataset", "fastq_stem", "mate_number", "sample_stem"]

_MATE_RE = re.compile(r"(?i)^(.*?)(?:_r|read|[._])([12])$")
_MATE_SUFFIX = re.compile(r"(?i)(?:_r|read|[._])[12]$")


@dataclass(frozen=True)
class DatasetFiles:
    """Files found at the top level of a dataset directory."""

    data_dir: Path
    fastqs: list[Path] = field(default_factory=list)
    samplesheets: list[Path] = field(default_factory=list)
    others: list[Path] = field(default_factory=list)
    pairs: list[tuple[Path, Path]] = field(default_factory=list)


def _is_fastq(name: str) -> bool:
    lower = name.lower()
    return lower.endswith((".fastq", ".fq", ".fastq.gz", ".fq.gz"))


def _is_samplesheet(path: Path) -> bool:
    return path.suffix.lower() in (".csv", ".tsv")


def fastq_stem(path: Path) -> str:
    """Filename without its gzip/FASTQ suffixes."""
    name = path.name
    for suffix in (".gz", ".fastq", ".fq"):
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
    return name


def sample_stem(path: Path) -> str:
    """Sample id of one FASTQ: the stem without its mate suffix (S1_R1 → S1)."""
    stem = fastq_stem(path)
    if mate_number(path) is None:
        return stem
    return _MATE_SUFFIX.sub("", stem).rstrip("._-") or stem


def _mate_match(path: Path) -> re.Match[str] | None:
    return _MATE_RE.match(fastq_stem(path))


def mate_number(path: Path) -> int | None:
    """1/2 for `_R1`/`_R2`, `_1`/`_2`, `.1`/`.2`, `read1`/`read2`; else None."""
    match = _mate_match(path)
    return int(match.group(2)) if match else None


def _pairs(fastqs: list[Path]) -> list[tuple[Path, Path]]:
    by_key: dict[str, dict[int, Path]] = {}
    for path in fastqs:
        match = _mate_match(path)
        if match is None:
            continue
        by_key.setdefault(match.group(1).casefold(), {})[int(match.group(2))] = path
    return [
        (mates[1], mates[2]) for _, mates in sorted(by_key.items()) if 1 in mates and 2 in mates
    ]


def discover_dataset(data_dir: str | Path) -> DatasetFiles:
    """List top-level fastqs, CSV/TSV samplesheets and other files.

    A read pair is reported only when both mates are present. Hidden files
    and subdirectories are ignored; a missing directory yields empty lists.
    """
    root = Path(data_dir)
    try:
        entries = sorted(root.iterdir(), key=lambda entry: entry.name.casefold())
    except OSError:
        return DatasetFiles(root)

    fastqs: list[Path] = []
    samplesheets: list[Path] = []
    others: list[Path] = []
    for path in entries:
        if path.name.startswith(".") or not path.is_file():
            continue
        if _is_fastq(path.name):
            fastqs.append(path)
        elif _is_samplesheet(path):
            samplesheets.append(path)
        else:
            others.append(path)
    return DatasetFiles(root, fastqs, samplesheets, others, _pairs(fastqs))
