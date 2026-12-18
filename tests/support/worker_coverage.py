"""Wire the raw sandbox worker's child-process coverage into pytest-cov.

pytest-cov does not set ``COVERAGE_PROCESS_START`` for child processes, and the
worker's own audit hook refuses writes outside the session workspace — so the
usual "child writes next to the parent's .coverage" trick fails closed. This
helper keeps the isolation intact:

* the child gets a coverage config **inside its workspace** and writes its data
  there (an allowed write root), never into the repository;
* after the child exits, the test process reads that data and merges it into
  pytest-cov's active ``Coverage`` instance.

Without an active coverage run every function here is a no-op: we look at
``sys.modules`` instead of importing coverage, so a plain pytest run pays no
import cost and leaves no coverage files behind.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

_BOOT = Path(__file__).with_name("worker_coverage_boot.py")
_WORKER = Path(__file__).resolve().parents[2] / "loom" / "core" / "sandbox_worker.py"

#: Basename of the data file and of its suffixed children (coverage adds
#: ``.<host>.<pid>.<random>`` when parallel data is enabled).
_DATA_FILE = ".coverage.worker"


def _active_coverage() -> Any | None:
    """The running pytest-cov instance, or None when nothing is measuring."""
    module = sys.modules.get("coverage")
    if module is None:
        return None
    return module.Coverage.current()


def worker_command(config: Path, *extra: str) -> list[str]:
    """The interpreter command for a raw worker, with coverage boot when active."""
    return [sys.executable, "-I", str(_BOOT), str(_WORKER), str(config), *extra]


def coverage_env(workspace: Path) -> dict[str, str]:
    """Environment overrides for the child, and its coverage config on disk.

    The config and data file live in ``workspace``: they are written before the
    worker starts and read/written by coverage before/after the worker's audit
    hook is installed, so no write root is widened and production code is not
    touched.
    """
    if _active_coverage() is None:
        return {}
    data_file = workspace / _DATA_FILE
    config = workspace / ".loom-sandbox-coverage.rc"
    config.write_text(
        f"[run]\nbranch = True\ninclude = {_WORKER}\ndata_file = {data_file}\nparallel = True\n",
        encoding="utf-8",
    )
    return {
        "COVERAGE_PROCESS_START": str(config),
        "COVERAGE_FILE": str(data_file),
    }


def collect(workspace: Path) -> None:
    """Merge the child's coverage data into pytest-cov and remove its files."""
    cov = _active_coverage()
    if cov is None:
        return
    module = sys.modules["coverage"]
    for path in sorted(workspace.glob(f"{_DATA_FILE}.*")):
        data = module.CoverageData(basename=str(path), suffix=False)
        data.read()
        cov.get_data().update(data)
        path.unlink()
