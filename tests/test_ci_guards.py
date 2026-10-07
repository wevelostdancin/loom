"""Tests for the CI guard scripts in ``ci/`` (token-economy plan, Phase 6.1).

The MCP isolation guard must pass on the current tree and fail on an
intentional violating import of ``loom.mcp`` from a guarded package
(``loom/core``, ``loom/server``, ``loom/app``).
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

CI_DIR = Path(__file__).resolve().parent.parent / "ci"
LOOM_ROOT = Path(__file__).resolve().parent.parent / "loom"


def _load_guard_module(name: str):
    """Load a ``ci/<name>.py`` script as an importable module."""
    spec = importlib.util.spec_from_file_location(name, CI_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_mcp_isolation_guard_passes_on_current_tree() -> None:
    """The real loom/core, loom/server and loom/app contain no loom.mcp imports."""
    guard = _load_guard_module("check_mcp_isolation")
    assert guard.find_violations(LOOM_ROOT) == []


def test_mcp_isolation_guard_script_exits_zero() -> None:
    """Running the guard script as CI does exits 0 on the current tree."""
    result = subprocess.run(
        [sys.executable, str(CI_DIR / "check_mcp_isolation.py")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("violating_source", "expected_marker"),
    [
        ("from loom.mcp import McpClient\n", "from loom.mcp import McpClient"),
        ("import loom.mcp.client\n", "import loom.mcp.client"),
        ("from loom import mcp\n", "from loom import mcp"),
    ],
)
def test_mcp_isolation_guard_fails_on_violating_import(
    tmp_path: Path, violating_source: str, expected_marker: str
) -> None:
    """Each import spelling of loom.mcp inside a guarded package is flagged."""
    guard = _load_guard_module("check_mcp_isolation")
    package_dir = tmp_path / "core"
    package_dir.mkdir()
    (package_dir / "rogue.py").write_text(violating_source, encoding="utf-8")

    violations = guard.find_violations(tmp_path)
    assert len(violations) == 1
    assert "rogue.py" in violations[0]
    assert expected_marker in violations[0]


def test_mcp_isolation_guard_ignores_unguarded_packages(tmp_path: Path) -> None:
    """Imports of loom.mcp outside core/server/app are allowed (e.g. loom/mcp itself)."""
    guard = _load_guard_module("check_mcp_isolation")
    allowed_dir = tmp_path / "mcp"
    allowed_dir.mkdir()
    (allowed_dir / "client.py").write_text(
        "from loom.mcp import create_mcp_server\n", encoding="utf-8"
    )

    assert guard.find_violations(tmp_path) == []
