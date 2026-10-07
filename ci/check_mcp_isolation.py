#!/usr/bin/env python3
"""CI-guard: fail if ``loom.mcp`` is imported from loom/core, loom/server or loom/app.

``loom.mcp`` is deliberately NOT wired into the graph (see
``loom/mcp/README.md``): it is v2.0 lab equipment, stdio-only, and must never
become a dependency of the core execution path. This guard enforces that
boundary by scanning every ``*.py`` file under the guarded packages for
``import loom.mcp...``, ``from loom.mcp... import ...`` and
``from loom import mcp`` statements.

Exit code 0 = OK, 1 = violations found (printed as a list).

Usage:
    python ci/check_mcp_isolation.py [path/to/loom]
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

GUARDED_PACKAGES: tuple[str, ...] = ("core", "server", "app")

# One pattern per import spelling; matched line-by-line.
IMPORT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*import\s+loom\.mcp"),
    re.compile(r"^\s*from\s+loom\.mcp"),
    re.compile(r"^\s*from\s+loom\s+import\s+[^\n]*\bmcp\b"),
)


def find_violations(loom_root: Path) -> list[str]:
    """Return human-readable violation lines for all loom.mcp imports.

    Args:
        loom_root: Path to the ``loom/`` package directory.

    Returns:
        Violation descriptions (``file:line: source``); empty list means clean.
    """
    violations: list[str] = []
    for package in GUARDED_PACKAGES:
        package_dir = loom_root / package
        if not package_dir.is_dir():
            continue
        for py_file in sorted(package_dir.rglob("*.py")):
            source = py_file.read_text(encoding="utf-8")
            for lineno, line in enumerate(source.splitlines(), start=1):
                if any(pattern.match(line) for pattern in IMPORT_PATTERNS):
                    violations.append(f"  {py_file}:{lineno}: {line.strip()}")
    return violations


def main(argv: list[str]) -> int:
    """Entry point: scan the guarded packages, print OK or violations.

    Args:
        argv: Command-line arguments (optional loom package path as argv[1]).

    Returns:
        0 if no violations were found, 1 otherwise.
    """
    loom_root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent.parent / "loom"
    violations = find_violations(loom_root)
    if violations:
        print(f"loom.mcp isolation violated — {len(violations)} forbidden import(s):")
        print("\n".join(violations))
        print("loom.mcp must not be imported from loom/core, loom/server or loom/app")
        print("(see loom/mcp/README.md).")
        return 1
    print(f"OK: no loom.mcp imports in loom/{'/, loom/'.join(GUARDED_PACKAGES)}/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
