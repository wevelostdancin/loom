"""Research environment (spec §7.2): the preload set is configuration, not a literal.

The sandbox preloads the scientific stack before the audit hook is installed
(C extensions legitimately dlopen); §7.2 requires that this set comes from
config and is recorded in provenance, while ``%pip``/``%sh`` stay unavailable
so a session cannot mutate its environment.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom.core.config import DEFAULT_SANDBOX_PACKAGES, LoomConfig
from loom.core.execution import ExecutionContext, execute
from loom.core.sandbox import SandboxPolicy, sandbox_policy_for
from loom.provenance.environment import sandbox_environment_facts


def _context(tmp_path: Path, *, packages: tuple[str, ...] | None = None) -> ExecutionContext:
    policy = (
        SandboxPolicy(workspace=tmp_path / "workspace")
        if packages is None
        else SandboxPolicy(workspace=tmp_path / "workspace", packages=packages)
    )
    return ExecutionContext(policy)


def test_sandbox_preloads_configured_packages(tmp_path: Path) -> None:
    """The default set is preloaded: the modules are in the worker's sys.modules
    before user code imports anything, so ``import scipy``/``import duckdb`` work."""
    context = _context(tmp_path)

    result = execute(
        "import sys\n"
        "print(sorted(name for name in ('scipy', 'duckdb', 'sklearn', 'statsmodels',"
        " 'seaborn', 'networkx', 'Bio', 'pysam') if name in sys.modules))",
        context=context,
    )

    assert result.exit_code == 0, result.output
    preloaded = result.output.strip()
    for name in (
        "scipy",
        "duckdb",
        "sklearn",
        "statsmodels",
        "seaborn",
        "networkx",
        "Bio",
        "pysam",
    ):
        assert f"'{name}'" in preloaded, f"{name} is not preloaded: {preloaded}"
    # The default is the single source of truth and keeps the previous set.
    for name in ("numpy", "pandas", "matplotlib", "scipy", "duckdb", "Bio", "pysam"):
        assert name in DEFAULT_SANDBOX_PACKAGES


def test_sandbox_policy_packages_drive_the_preload(tmp_path: Path) -> None:
    """An explicit policy list, not the default, is what the worker imports."""
    context = _context(tmp_path, packages=("duckdb",))

    result = execute(
        "import sys\nprint('duckdb' in sys.modules, 'scipy' in sys.modules)",
        context=context,
    )

    assert result.exit_code == 0, result.output
    assert result.output.strip() == "True False"
    assert sandbox_policy_for(workspace=tmp_path / "w").packages == DEFAULT_SANDBOX_PACKAGES
    assert sandbox_policy_for(workspace=tmp_path / "w", packages=("duckdb",)).packages == (
        "duckdb",
    )


def test_pip_and_sh_magics_still_blocked(tmp_path: Path) -> None:
    """Installations mid-session stay impossible: magics are not a REPL feature."""
    context = _context(tmp_path)

    for code in ("%pip install duckdb", "%sh ls -la"):
        result = execute(code, context=context)
        assert result.exit_code == 1
        assert "SyntaxError" in (result.error or "")

    blocked = execute("import ftplib", context=context)
    assert blocked.exit_code == 1
    assert "module is blocked" in (blocked.error or "")

    # Preloading must not widen the importable surface: scikit-learn and seaborn
    # pull blocked modules in transitively, and they stay blocked for user code.
    for name in ("socket", "asyncio", "multiprocessing", "urllib"):
        result = execute(f"import {name}", context=context)
        assert result.exit_code == 1, name
        assert "module is blocked" in (result.error or ""), name

    # Even if a magic slipped through, an install cannot spawn a subprocess.
    spawn = execute("import subprocess\nsubprocess.run(['ls'])", context=context)
    assert spawn.exit_code == 1
    assert "operation is blocked" in (spawn.error or "")


def test_sandbox_packages_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOM_SANDBOX_PACKAGES", raising=False)
    assert LoomConfig().sandbox_packages == DEFAULT_SANDBOX_PACKAGES

    monkeypatch.setenv("LOOM_SANDBOX_PACKAGES", " numpy , duckdb ,, scipy ")
    config = LoomConfig()

    assert config.sandbox_packages == ("numpy", "duckdb", "scipy")
    assert config.to_dict()["sandbox_packages"] == ["numpy", "duckdb", "scipy"]


def test_provenance_env_records_package_versions() -> None:
    """Provenance records the exact composition and versions, not a guess."""
    env = sandbox_environment_facts(DEFAULT_SANDBOX_PACKAGES)

    assert json.loads(env["sandbox_packages"]) == list(DEFAULT_SANDBOX_PACKAGES)
    versions = json.loads(env["versions"])
    for module in ("numpy", "pandas", "scipy", "sklearn", "duckdb"):
        assert versions.get(module), f"no version recorded for {module}"
    # The distribution name differs from the import name for scikit-learn.
    assert versions["sklearn"] != "scikit-learn"
    assert all(isinstance(value, str) and value for value in versions.values())
