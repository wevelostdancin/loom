"""Output contracts: verify a step's declared outputs after the runner exits.

Pure functions: they read the attempt work dir, hash exactly what the plan
declared and return a verdict. Nothing here writes, touches the ledger or
decides a plan state -- the executor owns those decisions (Task 4b).

A failed verification never returns artifacts or hashes: the caller must not be
able to freeze a half-verified tree. The directory walk is explicit (scandir)
so an unreadable subtree or a planted symlink can never be silently skipped:
a tree manifest that omits real content would be a false success.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from loom.execution.models import (
    OutputContract,
    OutputEscapeError,
    PlanStep,
    canonical_json,
)

__all__ = [
    "EMPTY_OUTPUT",
    "MISSING_REQUIRED_OUTPUT",
    "OUTPUT_CHANGED",
    "OUTPUT_ESCAPED",
    "RESERVED_OUTPUT",
    "UNREADABLE_OUTPUT",
    "OutputVerification",
    "verify_frozen",
    "verify_outputs",
]

#: A declared output was not produced at all.
MISSING_REQUIRED_OUTPUT = "missing_required_output"
#: An output exists but is below its size contract (or a directory is empty).
EMPTY_OUTPUT = "empty_output"
#: An output exists but cannot be read, or has the wrong kind.
UNREADABLE_OUTPUT = "unreadable_output"
#: A frozen output no longer matches the recorded hashes.
OUTPUT_CHANGED = "output_changed"
#: A matched path resolves outside the attempt work dir (planted symlink).
OUTPUT_ESCAPED = "output_escaped"
#: A contract names the runner's own bookkeeping file: it proves nothing.
RESERVED_OUTPUT = "reserved_output"

_CHUNK_SIZE = 1024 * 1024

#: Bookkeeping the runner writes at the attempt work-dir root before any
#: pipeline output. They always exist, so a contract naming one would certify
#: itself: the step would "succeed" with no analytical result. Only the root is
#: reserved -- a pipeline may legitimately produce results/trace.txt.
_RESERVED_RUN_FILES = frozenset(
    {
        "runner.log",
        "trace.txt",
        "params.yaml",
        ".nextflow.log",
        "launch.json",
        "launch.lock",
        "pre_commands.log",
        "pre_commands.done",
        "nextflow.pid",
    }
)


@dataclass(frozen=True)
class OutputVerification:
    """The verdict for one step's declared outputs.

    artifacts are the matched paths relative to the work dir, in contract order
    (sorted inside a contract, so the first one is canonical, duplicates
    removed). hashes maps every artifact path to its sha256 -- the file digest,
    or the deterministic tree digest for a directory. matches keeps the full
    match list per contract name so every match stays visible in provenance.
    Both mappings are read-only: a verdict must not be editable by a caller.
    """

    ok: bool
    artifacts: tuple[str, ...] = ()
    hashes: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    matches: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: MappingProxyType({}))
    error_code: str | None = None
    error: str | None = None


class _ContractError(Exception):
    """A contract that cannot be satisfied; converted into a verdict."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _relative(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _entry(rel: str, content: Path) -> dict[str, Any]:
    try:
        size = content.stat().st_size
        digest = _sha256_file(content)
    except OSError as exc:
        raise _ContractError(UNREADABLE_OUTPUT, f"cannot read {content}: {exc}") from exc
    return {"path": rel, "size": size, "sha256": digest}


def _tree_manifest(directory: Path, root: Path) -> tuple[list[dict[str, Any]], str]:
    """Manifest every entry of a directory tree under a stable digest.

    The walk is explicit so that no content is ever dropped silently: an
    unreadable directory, a broken symlink, a FIFO or any other entry that is
    not a regular file or a directory fails the contract instead of vanishing
    from the digest. Symlinks are followed for content but must resolve inside
    the attempt work dir, and a symlink cycle is a hard failure.
    """
    entries: list[dict[str, Any]] = []
    stack: list[Path] = []

    def walk(current: Path, prefix: str) -> None:
        try:
            resolved_dir = current.resolve()
        except (OSError, RuntimeError) as exc:
            raise _ContractError(UNREADABLE_OUTPUT, f"cannot resolve {current}: {exc}") from exc
        if resolved_dir in stack:
            raise _ContractError(UNREADABLE_OUTPUT, f"symlink cycle at {current}")
        stack.append(resolved_dir)
        try:
            try:
                with os.scandir(current) as scanned:
                    children = sorted(scanned, key=lambda child: child.name)
            except OSError as exc:
                raise _ContractError(UNREADABLE_OUTPUT, f"cannot read {current}: {exc}") from exc
            for child in children:
                path = Path(child.path)
                rel = f"{prefix}/{child.name}" if prefix else child.name
                try:
                    if child.is_symlink():
                        try:
                            target = path.resolve()
                        except (OSError, RuntimeError) as exc:
                            raise _ContractError(
                                UNREADABLE_OUTPUT, f"cannot resolve {path}: {exc}"
                            ) from exc
                        if target != root and root not in target.parents:
                            raise _ContractError(
                                OUTPUT_ESCAPED,
                                f"output {path} resolves outside the run dir: {target}",
                            )
                        if target.is_dir():
                            walk(path, rel)
                        elif target.is_file():
                            entries.append(_entry(rel, target))
                        else:
                            raise _ContractError(
                                UNREADABLE_OUTPUT, f"unsupported entry type: {path}"
                            )
                    elif child.is_dir(follow_symlinks=False):
                        walk(path, rel)
                    elif child.is_file(follow_symlinks=False):
                        entries.append(_entry(rel, path))
                    else:
                        raise _ContractError(UNREADABLE_OUTPUT, f"unsupported entry type: {path}")
                except OSError as exc:
                    raise _ContractError(
                        UNREADABLE_OUTPUT, f"cannot inspect {path}: {exc}"
                    ) from exc
        finally:
            stack.pop()

    walk(directory, "")
    entries.sort(key=lambda entry: entry["path"])
    digest = hashlib.sha256(canonical_json(entries).encode("utf-8")).hexdigest()
    return entries, digest


def _verify_files(
    contract: OutputContract, matches: tuple[Path, ...], root: Path
) -> tuple[tuple[str, ...], dict[str, str]]:
    paths: list[str] = []
    hashes: dict[str, str] = {}
    for match in matches:
        if not match.is_file():
            raise _ContractError(
                UNREADABLE_OUTPUT, f"output {contract.name!r} is not a regular file: {match}"
            )
        show = _relative(match, root)
        try:
            size = match.stat().st_size
        except OSError as exc:
            raise _ContractError(UNREADABLE_OUTPUT, f"cannot stat {show}: {exc}") from exc
        if size < contract.min_bytes:
            raise _ContractError(
                EMPTY_OUTPUT,
                f"output {show} is {size} bytes, below min_bytes={contract.min_bytes}",
            )
        try:
            hashes[show] = _sha256_file(match)
        except OSError as exc:
            raise _ContractError(UNREADABLE_OUTPUT, f"cannot read {show}: {exc}") from exc
        paths.append(show)
    return tuple(paths), hashes


def _verify_directories(
    contract: OutputContract, matches: tuple[Path, ...], root: Path
) -> tuple[tuple[str, ...], dict[str, str]]:
    paths: list[str] = []
    hashes: dict[str, str] = {}
    for match in matches:
        if not match.is_dir():
            raise _ContractError(
                UNREADABLE_OUTPUT, f"output {contract.name!r} is not a directory: {match}"
            )
        show = _relative(match, root)
        entries, digest = _tree_manifest(match, root)
        if not entries:
            raise _ContractError(EMPTY_OUTPUT, f"directory output {show} contains no files")
        hashes[show] = digest
        paths.append(show)
    return tuple(paths), hashes


def _entry_exists_but_unresolved(root: Path, pattern: str) -> bool:
    """Whether a literal output pattern names an entry that cannot be resolved.

    Only literal patterns are checked: a wildcard does not name one entry, and
    ``os.path.lexists`` follows no symlink, so a broken link or a symlink loop is
    reported as unreadable rather than silently missing.
    """
    if any(char in pattern for char in "*?["):
        return False
    candidate = root / pattern
    if not os.path.lexists(candidate):
        return False
    try:
        candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return True
    return False


def _verify_contract(
    contract: OutputContract, root: Path
) -> tuple[tuple[str, ...], dict[str, str]]:
    try:
        matches = contract.resolve_matches(root)
    except OutputEscapeError as exc:
        raise _ContractError(OUTPUT_ESCAPED, str(exc)) from exc
    except (OSError, RuntimeError, ValueError, IndexError) as exc:
        # A bad pattern, an unresolvable path or a symlink loop: no verdict can
        # be produced for this output, so the contract fails closed.
        raise _ContractError(
            UNREADABLE_OUTPUT, f"cannot resolve output {contract.glob!r}: {exc}"
        ) from exc
    if not matches:
        # pathlib hides a symlink loop: on 3.11/3.12 a literal pattern whose entry
        # cannot be resolved yields nothing, which would report an existing but
        # unreadable output as missing. Ask the filesystem directly so the verdict
        # does not depend on the interpreter version.
        if _entry_exists_but_unresolved(root, contract.glob):
            raise _ContractError(
                UNREADABLE_OUTPUT,
                f"cannot resolve output {contract.glob!r}: the entry exists but does not resolve",
            )
        raise _ContractError(
            MISSING_REQUIRED_OUTPUT,
            f"required output {contract.name!r} not found: {contract.glob}",
        )
    for match in matches:
        # Case-insensitive: the filesystems this runs on (macOS APFS, Windows)
        # are, so RUNNER.LOG names the same bookkeeping file and used to pass
        # the check (review of the fixes, 2026-11-12).
        reserved = _relative(match, root).lower()
        if reserved in _RESERVED_RUN_FILES:
            raise _ContractError(
                RESERVED_OUTPUT,
                f"output {contract.name!r} names the runner's own bookkeeping file"
                f" {reserved!r}; declare a file the analysis produced",
            )
    if contract.kind == "dir":
        return _verify_directories(contract, matches, root)
    return _verify_files(contract, matches, root)


def verify_outputs(step: PlanStep, work_dir: str | Path) -> OutputVerification:
    """Verify every declared output of step inside work_dir.

    The work dir is the attempt directory fixed in the RunRecord before the
    side effect; outputs of an earlier attempt are never visible here.

    A glob whose parent directory is unreadable resolves to no match and is
    reported as missing_required_output rather than unreadable_output: the
    verdict is fail-closed either way, and pathlib hides the permission error.
    """
    try:
        root = Path(work_dir).resolve()
    except (OSError, RuntimeError) as exc:
        return OutputVerification(
            ok=False,
            error_code=UNREADABLE_OUTPUT,
            error=f"cannot resolve the work dir {work_dir}: {exc}",
        )
    if not step.outputs:
        return OutputVerification(
            ok=False,
            error_code=MISSING_REQUIRED_OUTPUT,
            error=f"step {step.id!r} declares no outputs; an analytical step cannot succeed",
        )
    artifacts: list[str] = []
    seen: set[str] = set()
    hashes: dict[str, str] = {}
    matches: dict[str, tuple[str, ...]] = {}
    for contract in step.outputs:
        try:
            paths, digests = _verify_contract(contract, root)
        except _ContractError as exc:
            return OutputVerification(ok=False, error_code=exc.code, error=exc.message)
        unique = tuple(dict.fromkeys(paths))
        matches[contract.name] = unique
        for path in unique:
            if path not in seen:
                seen.add(path)
                artifacts.append(path)
        hashes.update(digests)
    return OutputVerification(
        ok=True,
        artifacts=tuple(artifacts),
        hashes=MappingProxyType(hashes),
        matches=MappingProxyType(matches),
    )


def verify_frozen(
    step: PlanStep, work_dir: str | Path, frozen: Mapping[str, str]
) -> OutputVerification:
    """Compare the outputs on disk with the hashes frozen at completion.

    This is the reuse path: the recorded hashes stay authoritative, the disk is
    only compared against them. A disappeared or changed artifact means the
    recorded result can no longer be reused, never that it is still valid. The
    failure verdict carries no artifacts or hashes: the observed digests must
    never become freezable values.
    """
    current = verify_outputs(step, work_dir)
    if not current.ok:
        return OutputVerification(
            ok=False,
            error_code=OUTPUT_CHANGED,
            error=f"frozen outputs no longer verify ({current.error_code}): {current.error}",
        )
    if dict(current.hashes) != dict(frozen):
        return OutputVerification(
            ok=False,
            error_code=OUTPUT_CHANGED,
            error="outputs changed since they were frozen",
        )
    return current
