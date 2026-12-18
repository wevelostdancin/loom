"""Shared FASTQ helpers for the local pipelines (python3 stdlib only).

Both local pipelines run inside the platform image with no containers and no
network: plain gzip + text parsing is enough for the synthetic fixture and for
any modest FASTQ folder.
"""

from __future__ import annotations

import gzip
import re
from collections.abc import Iterator
from pathlib import Path

__all__ = ["collect_files", "iter_fastq", "sample_mate"]

_SUFFIXES = {".fastq", ".fq"}
_FQ_SUFFIX = re.compile(r"^(?P<sample>.+?)[._-]?(?:R?(?P<mate>[12]))$")
#: 12-base cores of the usual Illumina/Nextera adapters.
ADAPTER_CORES = ("AGATCGGAAGAG", "CTGTCTCTTATA", "AAGTCGGAGGCC")


def _is_fastq(path: Path) -> bool:
    if path.suffix.lower() in _SUFFIXES:
        return True
    return path.suffix.lower() == ".gz" and path.stem.rsplit(".", 1)[-1].lower() in {
        "fastq",
        "fq",
    }


def collect_files(source: str | Path) -> list[Path]:
    """FASTQ files of a file or directory input, in stable (sorted) order."""
    path = Path(source)
    if path.is_dir():
        files = sorted(item for item in path.iterdir() if item.is_file() and _is_fastq(item))
    elif _is_fastq(path):
        files = [path]
    else:
        files = []
    if not files:
        raise SystemExit(f"no FASTQ files found in {path}")
    return files


def sample_mate(path: Path) -> tuple[str, int | None]:
    """Sample id and mate number from a filename (EC1_R1.fastq.gz -> EC1, 1)."""
    name = path.name
    for suffix in (".gz", ".fastq", ".fq", ".trimmed"):
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
    match = _FQ_SUFFIX.match(name)
    if match is None:
        return name, None
    mate = match.group("mate")
    return match.group("sample"), int(mate) if mate else None


def iter_fastq(path: Path) -> Iterator[tuple[str, str, str, str]]:
    """Yield (header, sequence, plus, quality) records of a (gzipped) FASTQ."""
    opener = gzip.open if path.suffix.lower() == ".gz" else open
    with opener(path, "rt", encoding="utf-8", errors="replace") as handle:
        while True:
            header = handle.readline().rstrip("\n")
            if not header:
                return
            sequence = handle.readline().rstrip("\n")
            plus = handle.readline().rstrip("\n")
            quality = handle.readline().rstrip("\n")
            if not sequence or not plus or not quality:
                raise SystemExit(f"{path}: truncated FASTQ record after {header[:60]!r}")
            yield header, sequence, plus, quality
