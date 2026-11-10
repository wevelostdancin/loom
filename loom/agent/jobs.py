"""Background jobs: the mini job registry, optionally with durable logs (Task 6a).

process-local by design (the documented mini version): job ids, statuses and
output tails live in this process's memory only — a restart orphans both the
records and the child processes. A caller that needs to survive a restart
passes log_dir: every job's full output then stays at <log_dir>/<job_id>.log
and an atomically replaced JSON manifest (<log_dir>/jobs.json) lets
JobRegistry.recover read the records back. A recovered entry the manifest still
calls "running" is reported as "orphaned": the process that owned the child is
gone, so the outcome is unknown and must never be presented as "done".

A job is one bash command started in the background. Output streams to a file
so read_job can return a tail while the job still runs; a daemon waiter thread
flips the record to done/failed when the process exits (killing the process
group if it exceeds the same timeout the foreground bash uses) and fires the
on_done hook — the Inbox notice and the journal row — followed by the
on_finished hook a caller uses to wake the owning session.
"""

from __future__ import annotations

import contextlib
import json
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
    "MANIFEST_NAME",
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

#: The durable registry's manifest, rewritten atomically on every state change.
MANIFEST_NAME = "jobs.json"
MANIFEST_VERSION = 1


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
    status: str = "running"  # running | done | failed | orphaned
    exit_code: int | None = None
    timed_out: bool = False
    output_tail: str = ""
    finished_at: str | None = None
    #: The persistent log in durable mode; None when the log was a temp file.
    log_path: str | None = None
    #: True for a job whose lifecycle the caller owns instead of a child process
    #: (a background plan run): it has no pid, no log file and no waiter thread,
    #: and only :meth:`JobRegistry.finish` can move it out of "running".
    external: bool = False
    _output_path: Path | None = field(default=None, repr=False)


class JobRegistry:
    """Collection of background jobs; durable when constructed with a log_dir."""

    def __init__(
        self,
        *,
        on_done: Callable[[JobRecord], None] | None = None,
        max_jobs: int = MAX_CONCURRENT_JOBS,
        log_dir: Path | None = None,
        on_finished: Callable[[JobRecord], None] | None = None,
    ) -> None:
        self._on_done = on_done
        self._on_finished = on_finished
        self._max_jobs = max_jobs
        self._log_dir = Path(log_dir).resolve() if log_dir is not None else None
        if self._log_dir is not None:
            self._log_dir.mkdir(parents=True, exist_ok=True)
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
        preexec_fn: Callable[[], None] | None = None,
    ) -> JobRecord:
        """Launch one background command; the waiter owns its lifecycle.

        Raises:
            JobLimitError: The concurrent-job limit is reached.

        """
        with self._lock:
            running = sum(1 for job in self._jobs.values() if job.status == "running")
            if running >= self._max_jobs:
                raise JobLimitError(f"at most {self._max_jobs} background jobs at once")
            job_id = uuid.uuid4().hex[:12]
            if self._log_dir is not None:
                # Durable mode: the log is the artifact, never a temp file, so a
                # restart can still explain what the job did.
                output_path = self._log_dir / f"{job_id}.log"
                output_fd = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            else:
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
                    preexec_fn=preexec_fn,
                )
            except OSError:
                os.close(output_fd)
                output_path.unlink(missing_ok=True)
                raise
            os.close(output_fd)  # the child owns its duplicated descriptor
            job = JobRecord(
                job_id=job_id,
                session_id=session_id,
                command=command,
                cwd=str(cwd),
                started_at=datetime.now(UTC).isoformat(),
                log_path=str(output_path) if self._log_dir is not None else None,
                _output_path=output_path,
            )
            self._jobs[job.job_id] = job
            self._write_manifest_locked()
        thread = threading.Thread(
            target=self._watch,
            args=(job, process, timeout_s),
            name=f"loom-job-{job.job_id}",
            daemon=True,
        )
        thread.start()
        return job

    def start_external(self, *, session_id: str | None, label: str) -> JobRecord:
        """Register a job whose lifecycle the caller owns (a background plan run).

        A plan run executes on its own thread inside this process, so there is
        no child process to wait for and no log file to tail. The record exists
        so the same registry, the same read_job status and the same completion
        hooks serve both kinds of work: `finish` is what moves it to done or
        failed. A restart reports it as orphaned exactly like a process job.

        Args:
            session_id: Session the job wakes when it finishes.
            label: One-line description (the command column of the record).

        Raises:
            JobLimitError: The concurrent-job limit is reached.

        """
        with self._lock:
            running = sum(1 for job in self._jobs.values() if job.status == "running")
            if running >= self._max_jobs:
                raise JobLimitError(f"at most {self._max_jobs} background jobs at once")
            job = JobRecord(
                job_id=uuid.uuid4().hex[:12],
                session_id=session_id,
                command=str(label),
                cwd="",
                started_at=datetime.now(UTC).isoformat(),
                external=True,
            )
            self._jobs[job.job_id] = job
            self._write_manifest_locked()
        return job

    def finish(
        self,
        job_id: str,
        *,
        exit_code: int | None = None,
        tail: str = "",
        timed_out: bool = False,
    ) -> JobRecord | None:
        """Close an external job and fire the completion hooks exactly once.

        Idempotent: a job that is already done or failed is returned untouched,
        so a late duplicate completion (a retry, a shutdown race) can never wake
        the session twice.

        Args:
            job_id: Job returned by `start_external`.
            exit_code: 0 for success; None or non-zero for a failure.
            tail: What the job produced, bounded to the read_job budget.
            timed_out: Whether the job was stopped by its deadline.

        Returns:
            The closed record, or None for an unknown id.

        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.status != "running":
                return job
            job.status = "done" if exit_code == 0 and not timed_out else "failed"
            job.exit_code = exit_code
            job.timed_out = timed_out
            job.output_tail = str(tail)[-OUTPUT_TAIL_CHARS:]
            job.finished_at = datetime.now(UTC).isoformat()
            self._write_manifest_locked()
        self._fire(job, self._on_done, "on_done")
        self._fire(job, self._on_finished, "on_finished")
        return job

    def get(self, job_id: str) -> JobRecord | None:
        """One job record, or None when unknown."""
        with self._lock:
            return self._jobs.get(job_id)

    def running_for_session(self, session_id: str) -> list[JobRecord]:
        """The session's jobs that are still running, in start order.

        A caller that attributes live work to a session (a restart check, a
        status view) must not see finished records. The returned list is a
        snapshot: appending to it never touches the registry.

        Returns:
            The running records of this session (an empty list when it has none).

        """
        with self._lock:
            return [
                job
                for job in self._jobs.values()
                if job.session_id == session_id and job.status == "running"
            ]

    def status(self, job_id: str) -> dict[str, Any] | None:
        """read_job's payload, or None when the id is unknown.

        Returns:
            {"job_id", "status", "exit_code", "output_tail", "log_path"}.

        """
        job = self.get(job_id)
        if job is None:
            return None
        return {
            "job_id": job.job_id,
            "status": job.status,
            "exit_code": job.exit_code,
            "output_tail": self.tail(job_id) or "",
            "log_path": job.log_path,
            "external": job.external,
            # Waiting on live work is progress: a poll of a running job returns
            # a different observation each second, so the no-progress ladder
            # does not kill an agent that is correctly waiting. Polling a
            # FINISHED job returns the same text, which is a real stall.
            "elapsed_s": _elapsed_s(job),
        }

    def tail(self, job_id: str, limit: int = OUTPUT_TAIL_CHARS) -> str | None:
        """The job's last limit characters, read from its file when it exists.

        Durable mode keeps the whole log, so a caller may ask for more than the
        in-memory OUTPUT_TAIL_CHARS; the temp-file mode falls back to the
        recorded tail once the waiter has removed the file.

        Returns:
            The tail, or None for an unknown job id.

        """
        job = self.get(job_id)
        if job is None:
            return None
        if limit <= 0:
            return ""
        path = Path(job.log_path) if job.log_path else job._output_path
        from_file = _tail(path, limit)
        return from_file or job.output_tail[-limit:]

    def _watch(self, job: JobRecord, process: subprocess.Popen, timeout_s: int) -> None:
        """Wait for the process; flip the record and fire the hooks exactly once."""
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
            self._note_timeout(job, timeout_s)
        with self._lock:
            job.status = "done" if code == 0 and not timed_out else "failed"
            job.exit_code = code
            job.timed_out = timed_out
            job.output_tail = tail
            job.finished_at = datetime.now(UTC).isoformat()
            output_path = job._output_path
            if self._log_dir is None:
                job._output_path = None
            self._write_manifest_locked()
        if self._log_dir is None and output_path is not None:
            output_path.unlink(missing_ok=True)
        self._fire(job, self._on_done, "on_done")
        self._fire(job, self._on_finished, "on_finished")

    def _note_timeout(self, job: JobRecord, timeout_s: int) -> None:
        """Append the timeout marker to a durable log so the artifact is self-describing."""
        if self._log_dir is None or job._output_path is None:
            return
        try:
            with job._output_path.open("a", encoding="utf-8") as handle:
                handle.write(f"\n[timed out after {timeout_s}s]\n")
        except OSError:
            logger.warning("job %s: cannot append the timeout marker", job.job_id)

    @staticmethod
    def _fire(job: JobRecord, hook: Callable[[JobRecord], None] | None, label: str) -> None:
        """Run one completion hook; a broken hook must not swallow the other one."""
        if hook is None:
            return
        try:
            hook(job)
        except Exception:
            logger.exception("job %s: %s hook failed", job.job_id, label)

    def _write_manifest_locked(self) -> None:
        """Replace the durable manifest atomically; the caller holds the lock."""
        if self._log_dir is None:
            return
        path = self._log_dir / MANIFEST_NAME
        payload = {
            "version": MANIFEST_VERSION,
            "jobs": [_manifest_entry(job) for job in self._jobs.values()],
        }
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            os.replace(temporary, path)
        except OSError:
            logger.exception("job manifest write failed: %s", path)
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)

    @staticmethod
    def recover(log_dir: Path) -> list[JobRecord]:
        """Read the durable manifest and return the records of an earlier process.

        A job the manifest still calls "running" is reported as "orphaned": the
        process that owned the child is gone (or died before writing the final
        state), so its outcome is unknown. An absent or corrupt manifest yields
        an empty list — a missing recovery file must not block startup.

        Returns:
            The recovered records in the order the manifest lists them.

        """
        manifest = Path(log_dir) / MANIFEST_NAME
        try:
            payload = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("job manifest %s is missing or unreadable", manifest)
            return []
        entries = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            logger.warning("job manifest %s carries no jobs list", manifest)
            return []
        records: list[JobRecord] = []
        for entry in entries:
            record = _record_from_manifest(entry)
            if record is None:
                continue
            if record.status == "running":
                record.status = "orphaned"
            records.append(record)
        return records


def _elapsed_s(job: JobRecord) -> float:
    """Seconds since the job started, rounded to one decimal (status payload)."""
    try:
        started = datetime.fromisoformat(job.started_at)
    except ValueError:
        return 0.0
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return round((datetime.now(UTC) - started).total_seconds(), 1)


def _manifest_entry(job: JobRecord) -> dict[str, Any]:
    """The JSON shape of one record in the durable manifest."""
    return {
        "job_id": job.job_id,
        "session_id": job.session_id,
        "command": job.command,
        "cwd": job.cwd,
        "started_at": job.started_at,
        "status": job.status,
        "exit_code": job.exit_code,
        "timed_out": job.timed_out,
        "output_tail": job.output_tail,
        "finished_at": job.finished_at,
        "log_path": job.log_path,
        "external": job.external,
    }


def _record_from_manifest(entry: Any) -> JobRecord | None:
    """Rebuild one JobRecord from a manifest entry; None when it is unusable."""
    if not isinstance(entry, dict):
        return None
    job_id = entry.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        return None
    session_id = entry.get("session_id")
    finished_at = entry.get("finished_at")
    log_path = entry.get("log_path")
    exit_code = entry.get("exit_code")
    return JobRecord(
        job_id=job_id,
        session_id=session_id if isinstance(session_id, str) else None,
        command=str(entry.get("command") or ""),
        cwd=str(entry.get("cwd") or ""),
        started_at=str(entry.get("started_at") or ""),
        status=str(entry.get("status") or "orphaned"),
        exit_code=exit_code if isinstance(exit_code, int) else None,
        timed_out=bool(entry.get("timed_out")),
        output_tail=str(entry.get("output_tail") or ""),
        finished_at=finished_at if isinstance(finished_at, str) else None,
        log_path=log_path if isinstance(log_path, str) else None,
        external=bool(entry.get("external")),
    )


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
    what lights up the pilot Inbox and now carries log_path, so the operator
    can open the durable log the job left behind. Best-effort bookkeeping:
    callers run it from a waiter thread, so failures are logged, never raised.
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
            "log_path": job.log_path,
        },
    )
