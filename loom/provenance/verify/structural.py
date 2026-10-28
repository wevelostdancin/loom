"""Structural self-checks on produced artifacts (docs/pilot.md, D7).

These checks are cheap, deterministic and never need the pipeline runner:
they answer "is the promised file there, non-empty and readable as gzip?".
A missing, empty or truncated artifact is a failure, not a warning — the
report can then say honestly what was not produced.
"""

from __future__ import annotations

import gzip
import zlib
from pathlib import Path

from loom.explore.models import CheckStatus, VerificationCheck

__all__ = ["check_gzip", "check_non_empty", "check_output"]

_CHUNK_BYTES = 1024 * 1024


def check_output(path: str | Path) -> VerificationCheck:
    """Pass when `path` exists (a directory output is a valid artifact)."""
    target = Path(path)
    name = f"output:{target.name}"
    if not target.exists():
        return _failed(name, f"missing output {target}")
    return _passed(name, "output present")


def check_non_empty(path: str | Path) -> VerificationCheck:
    """Pass when `path` is a regular file with at least one byte."""
    target = Path(path)
    name = f"non_empty:{target.name}"
    if not target.exists():
        return _failed(name, f"missing output {target}")
    if not target.is_file():
        return _failed(name, f"{target} is not a regular file")
    size = target.stat().st_size
    if size == 0:
        return _failed(name, f"{target} is empty")
    return _passed(name, f"{target.name} has {size} bytes")


def check_gzip(path: str | Path) -> VerificationCheck:
    """Pass when `path` is a complete, readable gzip stream.

    The whole stream is decompressed in chunks: gzip only validates the CRC
    and length trailer at the end of the member, so a truncated file can only
    be caught by reading it through.
    """
    target = Path(path)
    name = f"gzip:{target.name}"
    if not target.exists():
        return _failed(name, f"missing output {target}")
    if not target.is_file():
        return _failed(name, f"{target} is not a regular file")
    if target.stat().st_size == 0:
        return _failed(name, f"{target} is empty")
    try:
        with gzip.open(target, "rb") as handle:
            while handle.read(_CHUNK_BYTES):
                pass
    except (OSError, EOFError, zlib.error) as exc:
        return _failed(name, f"{target.name} is not a readable gzip stream: {exc}")
    return _passed(name, f"{target.name} is a valid gzip stream")


def _passed(name: str, message: str) -> VerificationCheck:
    return VerificationCheck(
        check=name, status=CheckStatus.PASS, message=message, kind="structural"
    )


def _failed(name: str, message: str) -> VerificationCheck:
    return VerificationCheck(
        check=name, status=CheckStatus.FAIL, message=message, kind="structural"
    )
