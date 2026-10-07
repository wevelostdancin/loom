#!/usr/bin/env python3
"""CI-guard: fail if forbidden (Biomed-stack) packages appear in pyproject.toml.

Checks [project.dependencies] and every entry of [project.optional-dependencies].
Exact package-name matching: ``langchain`` is forbidden while ``langchain-core``
is allowed. Exit code 0 = OK, 1 = violations found (printed as a list).

Usage:
    python ci/check_forbidden_deps.py [path/to/pyproject.toml]
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - CI runs on 3.11+, fallback for local 3.10
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError as e:  # pragma: no cover
        raise SystemExit(
            "python < 3.11 requires the 'tomli' package to parse pyproject.toml"
        ) from e

FORBIDDEN: frozenset[str] = frozenset(
    {
        "scanpy",
        "biopython",
        "cobra",
        "biom-format",
        "langchain",
        "langchain-community",
        "langchain-text-splitters",
        "nest-asyncio",
    }
)

# PEP 508 name token: everything up to an extras bracket / version specifier /
# marker / whitespace.
_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def normalize(req: str) -> str:
    """Extract the canonical lowercase package name from a requirement string.

    Args:
        req: Raw requirement line, e.g. ``langchain-core>=0.3`` or ``scanpy[qc]``.

    Returns:
        Lowercase package name with underscores normalized to dashes.
    """
    match = _REQ_NAME_RE.match(req)
    if match is None:
        return ""
    return match.group(1).lower().replace("_", "-")


def collect_requirements(data: dict) -> list[tuple[str, str]]:
    """Collect (source, requirement) pairs from dependencies and all extras.

    Args:
        data: Parsed pyproject.toml content.

    Returns:
        List of ``(source_label, requirement_string)`` tuples.
    """
    project = data.get("project", {})
    pairs: list[tuple[str, str]] = [
        ("dependencies", req) for req in project.get("dependencies", [])
    ]
    for extra_name, reqs in project.get("optional-dependencies", {}).items():
        pairs.extend((f"extra:{extra_name}", req) for req in reqs)
    return pairs


def find_violations(data: dict) -> list[str]:
    """Return human-readable violation lines for all forbidden requirements.

    Args:
        data: Parsed pyproject.toml content.

    Returns:
        Violation descriptions; empty list means the file is clean.
    """
    violations: list[str] = []
    for source, req in collect_requirements(data):
        name = normalize(req)
        if name in FORBIDDEN:
            violations.append(f"  {source}: '{req}' (forbidden package: {name})")
    return violations


def main(argv: list[str]) -> int:
    """Entry point: parse pyproject, print OK or violations, return exit code.

    Args:
        argv: Command-line arguments (optional pyproject path as argv[1]).

    Returns:
        0 if clean, 1 if forbidden packages found or the file cannot be read.
    """
    pyproject_path = Path(argv[1]) if len(argv) > 1 else Path("pyproject.toml")
    try:
        with pyproject_path.open("rb") as fh:
            data = tomllib.load(fh)
    except OSError as e:
        print(f"ERROR: cannot read {pyproject_path}: {e}")
        return 1
    except tomllib.TOMLDecodeError as e:
        print(f"ERROR: invalid TOML in {pyproject_path}: {e}")
        return 1

    violations = find_violations(data)
    if violations:
        print(f"FORBIDDEN DEPENDENCIES FOUND in {pyproject_path}:")
        print("\n".join(violations))
        print(
            "\nBiomed-stack and nest-asyncio are banned (tech-spec §2.4). "
            "Remove them from pyproject.toml."
        )
        return 1

    print(f"OK: no forbidden dependencies in {pyproject_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
