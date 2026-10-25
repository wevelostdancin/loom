"""Default pipeline launch path (§5, T14).

Extracted from [loom/server/runner_service.py](loom/server/runner_service.py):
the launch function depends only on [loom/runner/nextflow.py](loom/runner/nextflow.py),
so it belongs to the application layer (the CLI uses it too).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from loom.app.session_graph import RunResult
from loom.core.config import NextflowConfig
from loom.runner.nextflow import run_pipeline, unregister_run, wait

__all__ = ["default_runner_fn"]


def default_runner_fn(
    request: Any,
    nextflow_config: NextflowConfig,
    *,
    run_id: str,
    work_dir: str | Path,
    resume: bool,
) -> RunResult:
    """Launch the pipeline through [loom/runner/nextflow.py](loom/runner/nextflow.py)
    and block until it finishes — the only real launch path (§5).
    """
    handle = run_pipeline(request, nextflow_config, run_id=run_id, work_dir=work_dir, resume=resume)
    try:
        # A hung pipeline must not own the session (and its concurrency slot)
        # forever: the cap comes from LoomConfig.timeout_seconds.
        exit_code = wait(handle, timeout_s=getattr(nextflow_config, "run_timeout_s", None))
    finally:
        # Leak guard (audit T11.4): even if wait() is never reached or raises,
        # the handle must not stay registered in _ACTIVE_RUNS forever.
        unregister_run(handle.run_id)
    return RunResult(run_id=handle.run_id, work_dir=handle.work_dir, exit_code=exit_code)
