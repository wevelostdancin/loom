"""Background jobs: the mini, process-local job registry (Task 6a, spec §2.5).

process-local by design (the documented mini version): job ids, statuses and
output tails live in this process's memory only — a restart orphans both the
records and the child processes. The durable version (a jobs table plus a
reaper that adopts orphans) is deliberately out of scope.

A job is one bash command started in the background. Output streams to a
temp file so read_job can return a tail while the job still runs; a daemon
waiter thread flips the record to done/failed when the process exits (killing
the process group if it exceeds the same timeout the foreground bash uses)
and fires the on_done hook — the Inbox notice and the journal row.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import tempfile
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = [
    "MAX_CONCURRENT_JOBS",
    "JobLimitError",
    "JobRecord",
    "JobRegistry",
    "notify_job_done",
]

logger = logging.getLogger(__name__)

#: How many background jobs may run at once (spec §2.5).
MAX_CONCURRENT_JOBS = 8

#: read_job never returns more than this much output (the tool budget).
OUTPUT_TAIL_CHARS = 4000


class JobLimitError(RuntimeError):
    """The registry is at its concurrent-job limit."""


@dataclass
class JobRecord:
    """One background job; the registry is the only writer."""

    job_id: str
    session_id: str | None
    command: str
    cwd: str
    started_at: str
    status: str = "running"  # running | done | failed
    exit_code: int | None = None
    timed_out: bool = False
    output_tail: str = ""
    finished_at: str | None = None
    _output_path: Path | None = field(default=None, repr=False)


class JobRegistry:
    """Process-local collection of background jobs (mini version, see module doc)."""

    def __init__(
        self,
        *,
        on_done: Callable[[JobRecord], None] | None = None,
        max_jobs: int = MAX_CONCURRENT_JOBS,
    ) -> None:
        self._on_done = on_done
        self._max_jobs = max_jobs
        self._jobs: dict[str, JobRecord] = {}
        self._lock = threading.Lock()

    def start(
        self,
        *,
        session_id: str | None,
        command: str,
        cwd: Path | str,
        timeout_s: int,
        argv: list[str] | None = None,
        env: dict[str, str] | None = None,
    ) -> JobRecord:
        """Launch one background command; the waiter owns its lifecycle.

        Raises:
            JobLimitError: The concurrent-job limit is reached.

        """
        with self._lock:
            running = sum(1 for job in self._jobs.values() if job.status == "running")
            if running >= self._max_jobs:
                raise JobLimitError(f"at most {self._max_jobs} background jobs at once")
            output_fd, output_name = tempfile.mkstemp(prefix="loom-job-", suffix=".log")
            output_path = Path(output_name)
            try:
                process = subprocess.Popen(
                    argv or ["bash", "-c", command],
                    cwd=str(cwd),
                    stdout=output_fd,
                    stderr=subprocess.STDOUT,
                    env=env,
                    start_new_session=True,
                )
            except OSError:
                os.close(output_fd)
                output_path.unlink(missing_ok=True)
                raise
            os.close(output_fd)  # the child owns its duplicated descriptor
            job = JobRecord(
                job_id=uuid.uuid4().hex[:12],
                session_id=session_id,
                command=command,
                cwd=str(cwd),
                started_at=datetime.now(UTC).isoformat(),
                _output_path=output_path,
            )
            self._jobs[job.job_id] = job
        thread = threading.Thread(
            target=self._watch,
            args=(job, process, timeout_s),
            name=f"loom-job-{job.job_id}",
            daemon=True,
        )
        thread.start()
        return job

    def get(self, job_id: str) -> JobRecord | None:
        """One job record, or None when unknown."""
        with self._lock:
            return self._jobs.get(job_id)

    def status(self, job_id: str) -> dict | None:
        """read_job's payload, or None when the id is unknown.

        Returns:
            {"job_id", "status", "exit_code", "output_tail"}.
        """
        job = self.get(job_id)
        if job is None:
            return None
        with self._lock:
            tail = job.output_tail if job.status != "running" else _tail(job._output_path)
        return {
            "job_id": job.job_id,
            "status": job.status,
            "exit_code": job.exit_code,
            "output_tail": tail,
        }

    def _watch(self, job: JobRecord, process: subprocess.Popen, timeout_s: int) -> None:
        """Wait for the process; flip the record and fire on_done exactly once."""
        timed_out = False
        try:
            code = process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_group(process)
            code = process.wait()
        tail = _tail(job._output_path)
        if timed_out:
            tail = f"{tail}\n[timed out after {timeout_s}s]".strip()
        with self._lock:
            job.status = "done" if code == 0 and not timed_out else "failed"
            job.exit_code = code
            job.timed_out = timed_out
            job.output_tail = tail
            job.finished_at = datetime.now(UTC).isoformat()
            output_path = job._output_path
            job._output_path = None
        if output_path is not None:
            output_path.unlink(missing_ok=True)
        if self._on_done is not None:
            try:
                self._on_done(job)
            except Exception:
                logger.exception("job %s: on_done notification failed", job.job_id)


def _tail(path: Path | None, limit: int = OUTPUT_TAIL_CHARS) -> str:
    """Last bytes of one output file (empty when the file is gone)."""
    if path is None:
        return ""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            return handle.read().decode("utf-8", "replace").strip()
    except OSError:
        return ""


def _kill_group(process: subprocess.Popen) -> None:
    """SIGKILL the job's process group (falls back to the process)."""
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        process.kill()


def notify_job_done(store: Any, job: JobRecord) -> None:
    """One finished background job -> journal row + Inbox notice (Task 6a).

    The journal entry is kind="tool_call", action="job_done"; the notice is
    what lights up the pilot Inbox. Best-effort bookkeeping: callers run it
    from a waiter thread, so failures are logged, never raised.
    """
    if not job.session_id:
        return
    store.record_decision(
        job.session_id,
        kind="tool_call",
        tool="bash",
        action="job_done",
        rationale=f"background job {job.job_id}: {job.command} (exit {job.exit_code})",
        outcome="ok" if job.exit_code == 0 and not job.timed_out else "error",
    )
    store.add_notification(
        job.session_id,
        "job_done",
        {
            "job_id": job.job_id,
            "command": job.command,
            "exit_code": job.exit_code,
            "created_at": job.finished_at,
        },
    )
