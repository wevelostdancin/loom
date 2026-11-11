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
import tomllib  # stdlib since 3.11 (requires-python in pyproject.toml)
from pathlib import Path

#: Distributions loom must not depend on (tech-spec §2.4). ``biopython`` is
#: deliberately absent: the sandbox preloads the scientific stack for generated
#: code (``DEFAULT_SANDBOX_PACKAGES`` includes ``Bio``), so it is a declared
#: runtime dependency, not loom's own API surface. The import ban below still
#: applies to loom's modules.
FORBIDDEN: frozenset[str] = frozenset(
    {
        "scanpy",
        "cobra",
        "biom-format",
        "langchain",
        "langchain-community",
        "langchain-text-splitters",
        "nest-asyncio",
    }
)

#: Import names banned in loom, tests and ci. A superset of :data:``FORBIDDEN``:
#: the sandbox may *install* biopython for generated code, but no loom module may
#: import ``Bio``.
FORBIDDEN_IMPORTS: frozenset[str] = FORBIDDEN | {"bio"}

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


#: Directories scanned for forbidden imports (project code, not deps).
SCAN_ROOTS: tuple[str, ...] = ("loom", "tests", "ci")

_IMPORT_RE = re.compile(r"^\s*(?:from|import)\s+([A-Za-z0-9_.]+)")


def find_import_violations(roots: tuple[str, ...] = SCAN_ROOTS) -> list[str]:
    """Return forbidden imports found in the project's Python sources.

    The previous workflow grep only matched a column-0 ``import biomni`` and
    passed silently when a scanned path did not exist (grep exit 2). This
    walker checks real files and every indented import.
    """
    violations: list[str] = []
    for root_name in roots:
        root = Path(root_name)
        if not root.is_dir():
            violations.append(f"  {root_name}: scan root does not exist")
            continue
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeError) as exc:
                violations.append(f"  {path}: cannot read: {exc}")
                continue
            for number, line in enumerate(lines, start=1):
                match = _IMPORT_RE.match(line)
                if match is None:
                    continue
                module = match.group(1).split(".")[0].lower().replace("_", "-")
                if module in FORBIDDEN_IMPORTS:
                    violations.append(f"  {path}:{number}: forbidden import '{module}'")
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

    violations = find_violations(data) + find_import_violations()
    if violations:
        print("FORBIDDEN DEPENDENCIES OR IMPORTS FOUND:")
        print("\n".join(violations))
        print(
            "\nBiomed-stack and nest-asyncio are banned (tech-spec §2.4). "
            "Remove them from pyproject.toml and the Python sources."
        )
        return 1

    print(f"OK: no forbidden dependencies in {pyproject_path} and no forbidden imports")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
