"""Cheap FASTQ probe: format, gzip, median read length, layout hint.

Reads at most `sample_reads` records and tolerates a truncated tail: a
partial last record is ignored rather than treated as malformed data.
"""

from __future__ import annotations

import gzip
import io
import re
import statistics
from dataclasses import dataclass
from pathlib import Path

__all__ = ["FastqProbe", "probe_fastq"]

_GZIP_MAGIC = b"\x1f\x8b"
_PAIR_IN_NAME = re.compile(r"(?i)^(.*?)(?:_r|read|[._])([12])$")


@dataclass(frozen=True)
class FastqProbe:
    """What a cheap sample says about one FASTQ file."""

    path: Path
    valid: bool = False
    gzip: bool = False
    read_length: int | None = None
    n_reads_sampled: int = 0
    first_read_id: str | None = None
    layout_hint: str | None = None


def _name_stem(path: Path) -> str:
    name = path.name
    for suffix in (".gz", ".fastq", ".fq"):
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
    return name


def _filename_layout_hint(path: Path) -> str | None:
    return "paired" if _PAIR_IN_NAME.match(_name_stem(path)) else None


def _header_layout_hint(header: str) -> str | None:
    fields = header.split()
    if len(fields) > 1 and re.match(r"^[12]:", fields[1]):
        return "paired"
    if fields and (fields[0].endswith("/1") or fields[0].endswith("/2")):
        return "paired"
    return None


def probe_fastq(path: str | Path, sample_reads: int = 1000) -> FastqProbe:
    """Sample up to `sample_reads` 4-line FASTQ records.

    Gzip is detected from the magic bytes (not the suffix), so a misnamed
    plain file still reads. Missing/unreadable files and empty files return
    an invalid probe instead of raising.
    """
    target = Path(path)
    is_gzip = False
    lengths: list[int] = []
    first_read_id: str | None = None
    header_hint: str | None = None

    try:
        with target.open("rb") as binary:
            is_gzip = binary.peek(2)[:2] == _GZIP_MAGIC
            raw = gzip.GzipFile(fileobj=binary, mode="rb") if is_gzip else binary
            text = io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="")
            try:
                while len(lengths) < sample_reads:
                    header = text.readline()
                    if not header:
                        break
                    sequence = text.readline()
                    plus = text.readline()
                    quality = text.readline()
                    if not sequence or not plus or not quality:
                        break  # truncated tail
                    if not header.startswith("@") or not plus.startswith("+"):
                        break
                    seq = sequence.rstrip("\r\n")
                    qual = quality.rstrip("\r\n")
                    if not seq or len(seq) != len(qual):
                        break  # truncated or malformed record
                    if first_read_id is None:
                        full_header = header.rstrip("\r\n")
                        first_read_id = full_header[1:].split()[0] or None
                        header_hint = _header_layout_hint(full_header)
                    lengths.append(len(seq))
            except (OSError, EOFError, UnicodeError):
                pass  # truncated gzip stream: keep what was sampled
            finally:
                text.close()
    except (OSError, EOFError, UnicodeError):
        pass

    return FastqProbe(
        path=target,
        valid=bool(lengths),
        gzip=is_gzip,
        read_length=round(statistics.median(lengths)) if lengths else None,
        n_reads_sampled=len(lengths),
        first_read_id=first_read_id,
        layout_hint=header_hint or _filename_layout_hint(target),
    )
