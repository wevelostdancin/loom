"""Test-only launcher for the raw sandbox worker.

The production worker is started by ``loom.core.sandbox`` with a plain
``python -I <worker> <config>`` command. Tests that start it directly need the
child's lines to reach pytest-cov, but ``-I`` means no ``sitecustomize``/``.pth``
startup hook can start coverage for us. This launcher does it explicitly, and
only when the test run asked for subprocess coverage:

* with ``COVERAGE_PROCESS_START``/``COVERAGE_PROCESS_CONFIG`` in the environment
  it calls ``coverage.process_startup()`` **before** the worker installs its
  audit hook, then runs the real worker with ``runpy``;
* without either variable it just runs the worker, so production behaviour and
  non-coverage test runs are untouched (no coverage import, no extra files).

The worker keeps its own argv contract: this file is ``argv[0]`` for the
interpreter, so we shift ``argv`` to put the worker script first before
``runpy.run_path`` executes its ``__main__`` block.
"""

from __future__ import annotations

import os
import runpy
import sys


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("worker coverage boot: missing worker script path")
    if os.environ.get("COVERAGE_PROCESS_START") or os.environ.get("COVERAGE_PROCESS_CONFIG"):
        import coverage

        coverage.process_startup()

    worker = sys.argv[1]
    sys.argv = [worker, *sys.argv[2:]]
    runpy.run_path(worker, run_name="__main__")


if __name__ == "__main__":
    main()
