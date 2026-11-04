"""Background pipeline launcher (docs/agent-auto.md §6).

The agent gets a run id immediately and polls it; the worker itself is
injected, so the real Nextflow wiring stays in the runner service and tests
run a fake worker in milliseconds.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

__all__ = ["RunState", "ThreadedLauncher"]

#: Terminal runs kept for polling after they finish.
_MAX_RUNS = 200

#: (run_id, pipeline, params, inputs) -> (exit_code, logs)
Worker = Callable[[str, str, Mapping[str, Any], Mapping[str, str]], tuple[int, str]]


@dataclass
class RunState:
    """Snapshot of one launched run."""

    run_id: str
    status: str  # "running" | "done" | "failed"
    exit_code: int | None = None
    logs: str = ""
    error: str | None = None
    started_at: float = field(default_factory=time.monotonic)


class ThreadedLauncher:
    """Run a blocking worker on a thread and remember its terminal state."""

    def __init__(self, worker: Worker) -> None:
        self._worker = worker
        self._runs: dict[str, RunState] = {}
        self._lock = threading.Lock()

    def launch(
        self,
        pipeline: str,
        params: Mapping[str, Any],
        inputs: Mapping[str, str],
        *,
        run_id: str | None = None,
    ) -> str:
        """Start the worker on a background thread and return the run id.

        ``run_id`` lets a subclass that must register run-scoped context
        *before* the worker thread starts supply the id itself (the agent
        launcher records the owning session that way). Default: a fresh id.
        """
        run_id = run_id or f"run-{uuid.uuid4().hex}"
        with self._lock:
            self._runs[run_id] = RunState(run_id=run_id, status="running")
            self._evict_locked()
        thread = threading.Thread(
            target=self._drive,
            args=(run_id, pipeline, dict(params), dict(inputs)),
            name=f"loom-run-{run_id}",
            daemon=True,
        )
        thread.start()
        return run_id

    def _drive(
        self, run_id: str, pipeline: str, params: dict[str, Any], inputs: dict[str, str]
    ) -> None:
        try:
            exit_code, logs = self._worker(run_id, pipeline, params, inputs)
            status = "done" if exit_code == 0 else "failed"
            with self._lock:
                state = self._runs[run_id]
                state.status = status
                state.exit_code = exit_code
                state.logs = logs
        except Exception as exc:  # a runner crash is a failed run, not a thread leak
            with self._lock:
                state = self._runs[run_id]
                state.status = "failed"
                state.error = str(exc)

    def _evict_locked(self) -> None:
        """Keep the run map bounded: terminal runs are dropped oldest-first."""
        if len(self._runs) <= _MAX_RUNS:
            return
        finished = [state.run_id for state in self._runs.values() if state.status != "running"]
        for run_id in finished[: max(0, len(self._runs) - _MAX_RUNS)]:
            self._runs.pop(run_id, None)

    def status(self, run_id: str) -> RunState | None:
        with self._lock:
            state = self._runs.get(run_id)
            if state is None:
                return None
            return RunState(
                run_id=state.run_id,
                status=state.status,
                exit_code=state.exit_code,
                logs=state.logs,
                error=state.error,
                started_at=state.started_at,
            )

    def logs(self, run_id: str) -> str:
        with self._lock:
            state = self._runs.get(run_id)
            return state.logs if state is not None else ""
