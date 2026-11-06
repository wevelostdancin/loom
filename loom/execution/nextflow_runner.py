"""NextflowStepRunner: launch one plan step with a durable launch intent.

The runner owns exactly the process side of a step: it creates the launch lock
before any Popen, records an atomic launch.json (run_id, pid, start_time,
cmdline) around the launch, waits for the exit code and cancels through the
existing process-group helpers. RunLedger state (prelaunch/running/terminal)
stays in the executor.

launch.json is the liveness source. A record with a null pid means the launch
intent exists but the process id was not recorded yet (the Popen-to-write
window); recovery treats it as interrupted, never as finished and never as a
reason to launch again. nextflow.pid remains a legacy fallback only.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import subprocess
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

from loom.core.config import NextflowConfig
from loom.execution.executor import CancellationToken, StepExecution
from loom.execution.models import PlanStep, RunState
from loom.registry.loader import PipelineSpec, load_pipeline
from loom.registry.references import ReferenceEntry
from loom.runner.nextflow import (
    CANCEL_GRACE_S,
    PipelineRunRequest,
    cancel,
    detect_run_state,
    process_cmdline,
    run_pipeline,
    unregister_run,
    wait,
)

logger = logging.getLogger(__name__)

__all__ = [
    "LAUNCH_JSON",
    "LAUNCH_LOCK",
    "NextflowStepRunner",
    "PipelineRegistry",
    "RunnerFnStepRunner",
    "cancel_work_dir",
    "process_start_time",
]

#: Created with O_EXCL before any Popen; its existence is the launch intent.
LAUNCH_LOCK = "launch.lock"
#: Atomic durable record of the launched process: run_id, pid, start_time,
#: cmdline. pid is null between the lock and the post-Popen write.
LAUNCH_JSON = "launch.json"
#: Legacy liveness marker written by run_pipeline (fallback/diagnostic only).
LEGACY_PID = "nextflow.pid"
#: A process ended by a signal: abnormal, never retried as a plain failure.
SIGNALLED = "signalled"
_POLL_S = 0.05
_KILL_TIMEOUT_S = 10.0
_PS_TIMEOUT_S = 5.0


class PipelineRegistry(Protocol):
    """The slice of the registry the runner needs (RegistryIndex satisfies it)."""

    def require_runnable(self, name: str) -> PipelineSpec: ...


def process_start_time(pid: int) -> str | None:
    """Best-effort process start time, used to detect a recycled pid.

    /proc/<pid>/stat field 22 on Linux; ps -o lstart= on macOS/BSD. Returns
    None when no probe can answer (never a guess).
    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        raw = ""
    if raw:
        try:
            fields = raw.rsplit(")", 1)[1].split()
            return fields[19]
        except (IndexError, ValueError):
            return None
    try:
        probe = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            check=False,
            timeout=_PS_TIMEOUT_S,
            # lstart= is a formatted date: pin the formatting environment so a
            # record written under one TZ/locale still matches after a restart
            # under another (a mismatch would read as a recycled pid).
            env={**os.environ, "TZ": "UTC", "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if probe.returncode != 0:
        return None
    value = probe.stdout.strip()
    return value or None


def _read_launch(work_dir: Path) -> dict[str, object] | None:
    """Parse launch.json, or None when it is missing/unparseable/incomplete."""
    try:
        data = json.loads((work_dir / LAUNCH_JSON).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    run_id = data.get("run_id")
    pid = data.get("pid")
    start_time = data.get("start_time")
    cmdline = data.get("cmdline")
    if not isinstance(run_id, str) or not run_id:
        return None
    if pid is not None and (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0):
        return None
    if start_time is not None and not isinstance(start_time, str):
        return None
    if cmdline is not None and not isinstance(cmdline, str):
        return None
    return {
        "run_id": run_id,
        "pid": pid,
        "start_time": start_time or "",
        "cmdline": cmdline or "",
    }


def _write_launch(
    work_dir: Path,
    *,
    run_id: str,
    pid: int | None,
    start_time: str | None = None,
    cmdline: str | None = None,
) -> None:
    """Write launch.json atomically (tmp + rename)."""
    payload = {
        "run_id": run_id,
        "pid": pid,
        "start_time": start_time or "",
        "cmdline": cmdline or "",
    }
    target = work_dir / LAUNCH_JSON
    temporary = work_dir / f"{LAUNCH_JSON}.tmp"
    temporary.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    os.replace(temporary, target)


def _remove_quiet(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink()


def _cleanup_launch_files(work_dir: Path) -> None:
    _remove_quiet(work_dir / LAUNCH_JSON)
    _remove_quiet(work_dir / f"{LAUNCH_JSON}.tmp")
    _remove_quiet(work_dir / LAUNCH_LOCK)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _normalized(value: str | None) -> str:
    return " ".join((value or "").split()).lower()


def _launch_liveness(meta: Mapping[str, object]) -> str:
    """Classify the recorded process: live, dead, or unknown.

    The start time is the identity discriminator: it survives the launcher's
    exec into java, while the command line legitimately changes (bash launcher
    -> java nextflow.cli.Launcher). Once the start time has proven the identity,
    a command line that no longer mentions nextflow (java argv, a custom
    launcher, a truncated probe) is not proof of death: it is unknown - never
    killed, never cleaned up. Anything that cannot be attributed is unknown.
    """
    pid = meta.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return "unknown"  # launch intent without a recorded pid (crash window)
    if not _pid_alive(pid):
        return "dead"
    recorded_start = str(meta.get("start_time") or "")
    if not recorded_start:
        return "unknown"  # no exec-stable identity: never kill
    current_start = process_start_time(pid)
    if current_start is None:
        return "unknown"  # cannot compare the identity
    if recorded_start != current_start:
        return "dead"  # the pid was recycled by another process
    cmdline = process_cmdline(pid)
    if cmdline is None:
        return "unknown"  # alive but unattributable: never kill
    normalized = _normalized(cmdline)
    if not normalized or normalized.startswith("[") or "<defunct>" in normalized:
        return "dead"  # zombie
    if "nextflow" not in normalized:
        # Identity is already proven by the start time: the cmdline cannot
        # veto it. Keep the record and kill nothing.
        return "unknown"
    return "live"


def _wait_until_dead(meta: Mapping[str, object], timeout_s: float) -> bool:
    """Poll the launch record until the recorded process is confirmed dead.

    Only "dead" counts: an unknown liveness is not proof of death, so a cancel
    that cannot confirm death must keep the record for recovery.
    """
    deadline = time.monotonic() + max(timeout_s, 0.0)
    delay = _POLL_S
    while time.monotonic() < deadline:
        if _launch_liveness(meta) == "dead":
            return True
        time.sleep(delay)
        delay = min(delay * 1.5, 0.5)
    return _launch_liveness(meta) == "dead"


def cancel_work_dir(
    work_dir: str | Path,
    *,
    grace_s: float = CANCEL_GRACE_S,
    expected_run_id: str | None = None,
) -> bool:
    """Terminate the run recorded in work_dir/launch.json; False if refused.

    The durable record is the liveness source. A live pid is signalled only
    when its recorded start time still identifies it and it is its own
    process-group leader; SIGTERM goes to the group and SIGKILL escalates after
    grace_s. A refused or unattributable run is a no-op and keeps its metadata
    (the caller raises HITL); a confirmed dead run is cleaned up.
    """
    work_dir = Path(work_dir)
    if not (work_dir / LAUNCH_JSON).exists():
        return False
    meta = _read_launch(work_dir)
    if meta is None:
        return False  # unparseable metadata is HITL, never a reason to delete
    if expected_run_id is not None and meta["run_id"] != expected_run_id:
        return False
    liveness = _launch_liveness(meta)
    if liveness == "dead":
        _cleanup_launch_files(work_dir)
        return False
    if liveness == "unknown":
        return False  # keep the record: recovery must reconcile it
    pid = meta["pid"]
    assert isinstance(pid, int)  # live implies a positive pid
    try:
        pgid = os.getpgid(pid)
    except OSError:
        return False
    if pgid != pid:
        return False  # not the process-group leader run_pipeline created
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError as exc:
        logger.warning("cancel_work_dir: SIGTERM failed for pid %s: %s", pid, exc)
        return False
    if not _wait_until_dead(meta, grace_s):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError as exc:
            logger.warning("cancel_work_dir: SIGKILL failed for pid %s: %s", pid, exc)
            return False
        if not _wait_until_dead(meta, _KILL_TIMEOUT_S):
            # Still alive: never delete the only record of a live process.
            return False
    _cleanup_launch_files(work_dir)
    return True


class NextflowStepRunner:
    """Launch one plan step through the existing Nextflow runner.

    Args:
        registry: Resolves a step's pipeline name to its runnable spec.
        config: Nextflow binary/profile/work-root settings.
        session_id: Session the run belongs to (recorded in the request).
        reference: Reference entry for pipelines that require one; Task 6
            wires the session's resolved reference.

    """

    def __init__(
        self,
        registry: PipelineRegistry,
        config: NextflowConfig,
        *,
        session_id: str,
        reference: ReferenceEntry | None = None,
    ) -> None:
        self._registry = registry
        self._config = config
        self._session_id = session_id
        self._reference = reference

    def run(
        self,
        step: PlanStep,
        inputs: Mapping[str, str],
        token: CancellationToken,
        *,
        run_id: str,
        work_dir: Path,
    ) -> StepExecution:
        """Launch one attempt, wait for it, and report the outcome."""
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        if token.cancelled:
            return StepExecution(
                state=RunState.CANCELLED, work_dir=work_dir, error_code="cancelled"
            )
        lock = work_dir / LAUNCH_LOCK
        try:
            descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            return StepExecution(
                state=RunState.INTERRUPTED,
                work_dir=work_dir,
                error_code="open_run",
                error="a launch lock already exists; recovery must reconcile it",
            )
        except OSError as exc:
            return StepExecution(
                state=RunState.FAILED,
                work_dir=work_dir,
                error_code="prelaunch_failed",
                error=f"cannot create the launch lock: {exc}",
            )
        os.close(descriptor)
        try:
            if (work_dir / LAUNCH_JSON).exists():
                existing = _read_launch(work_dir)
                if existing is None:
                    # Unparseable metadata is HITL: never guess and never launch.
                    return StepExecution(
                        state=RunState.INTERRUPTED,
                        work_dir=work_dir,
                        error_code="open_run",
                        error="launch.json is unparseable; recovery must reconcile it",
                    )
                liveness = _launch_liveness(existing)
                if liveness == "dead":
                    return StepExecution(
                        state=RunState.INTERRUPTED,
                        work_dir=work_dir,
                        error_code="existing_run",
                        error="this work dir already contains a finished run",
                    )
                return StepExecution(
                    state=RunState.INTERRUPTED,
                    work_dir=work_dir,
                    error_code="open_run",
                    error="a launch record already exists; recovery must reconcile it",
                )
            state = detect_run_state(work_dir)  # legacy nextflow.pid fallback
            if state == "live":
                return StepExecution(
                    state=RunState.INTERRUPTED,
                    work_dir=work_dir,
                    error_code="open_run",
                    error="a live run already owns this work dir",
                )
            if state == "finished":
                return StepExecution(
                    state=RunState.INTERRUPTED,
                    work_dir=work_dir,
                    error_code="existing_run",
                    error="this work dir already contains a finished run",
                )
            try:
                # Durable intent before the process exists: a crash between the
                # lock and the pid write leaves a record recovery can read.
                _write_launch(work_dir, run_id=run_id, pid=None)
            except OSError as exc:
                return StepExecution(
                    state=RunState.FAILED,
                    work_dir=work_dir,
                    error_code="prelaunch_failed",
                    error=f"cannot record the launch intent: {exc}",
                )
            try:
                request = PipelineRunRequest(
                    pipeline=self._pipeline_for(step),
                    params=dict(step.params),
                    inputs=dict(inputs),
                    reference=self._reference,
                    session_id=self._session_id,
                )
                handle = run_pipeline(
                    request,
                    self._config,
                    run_id=run_id,
                    work_dir=work_dir,
                    resume=False,
                )
            except (KeyError, OSError, RuntimeError, ValueError) as exc:
                _remove_quiet(work_dir / LAUNCH_JSON)
                _remove_quiet(work_dir / f"{LAUNCH_JSON}.tmp")
                return StepExecution(
                    state=RunState.FAILED,
                    work_dir=work_dir,
                    error_code="prelaunch_failed",
                    error=str(exc),
                )
            except BaseException:
                # A manifest error (e.g. a malformed reproduce YAML) must not
                # leave a phantom launch intent behind.
                _remove_quiet(work_dir / LAUNCH_JSON)
                _remove_quiet(work_dir / f"{LAUNCH_JSON}.tmp")
                raise
            pid = handle.process.pid if handle.process is not None else 0
            if pid <= 0:
                cancel(handle)
                _remove_quiet(work_dir / LAUNCH_JSON)
                return StepExecution(
                    state=RunState.FAILED,
                    work_dir=work_dir,
                    error_code="prelaunch_failed",
                    error="the launcher returned no process id",
                )
            meta = {
                "pid": pid,
                "start_time": process_start_time(pid) or "",
                "cmdline": process_cmdline(pid) or "",
            }
            try:
                _write_launch(
                    work_dir,
                    run_id=run_id,
                    pid=pid,
                    start_time=str(meta["start_time"]),
                    cmdline=str(meta["cmdline"]),
                )
            except OSError as exc:
                cancel(handle)
                if _wait_until_dead(meta, CANCEL_GRACE_S):
                    _cleanup_launch_files(work_dir)
                    return StepExecution(
                        state=RunState.FAILED,
                        work_dir=work_dir,
                        error_code="prelaunch_failed",
                        error=f"cannot record the launch intent: {exc}",
                    )
                return StepExecution(
                    state=RunState.INTERRUPTED,
                    work_dir=work_dir,
                    error_code="open_run",
                    error="cannot record the launch intent and the process is still alive",
                )

            def on_cancel() -> None:
                cancel(handle)

            token.on_cancel(on_cancel)
            try:
                code = wait(handle)
            except BaseException:
                if handle.process is not None:
                    cancel(handle)
                raise
            finally:
                token.remove_callback(on_cancel)
                unregister_run(run_id)
            _cleanup_launch_files(work_dir)
            if code == 0:
                return StepExecution(
                    state=RunState.SUCCEEDED,
                    exit_code=0,
                    work_dir=work_dir,
                    pid=pid,
                )
            if token.cancelled:
                return StepExecution(
                    state=RunState.CANCELLED,
                    exit_code=code,
                    work_dir=work_dir,
                    error_code="cancelled",
                    pid=pid,
                )
            if code < 0:
                return StepExecution(
                    state=RunState.FAILED,
                    exit_code=code,
                    work_dir=work_dir,
                    error_code=SIGNALLED,
                    error=f"nextflow was terminated by signal {-code}",
                    pid=pid,
                )
            return StepExecution(
                state=RunState.FAILED,
                exit_code=code,
                work_dir=work_dir,
                error_code="runner_failed",
                error=f"nextflow exited with {code}",
                pid=pid,
            )
        finally:
            _remove_quiet(lock)

    def _pipeline_for(self, step: PlanStep) -> PipelineSpec:
        if step.source:
            return load_pipeline(step.source)
        return self._registry.require_runnable(step.pipeline)


class RunnerFnStepRunner:
    """Adapt a session synchronous launch function to the StepRunner protocol.

    Temporary 6a bridge; Task 6b replaces it with NextflowStepRunner for every
    production caller.

    Task 6a routes the graph chain and QC-preflight plans through the existing
    launch function (the trace-polling, cancel-aware wrapper the server already
    builds) instead of inventing a second launch path. The launch function gets
    the same PipelineRunRequest the legacy run node built; output verification
    stays in the executor, so this adapter reports only the exit code and the
    attempt work dir.

    The pid this adapter reports is NOT the pipeline process. The legacy launch
    is synchronous and does not report the pid of the child it spawns, so the
    recorded pid is the launching (server) process: diagnostic only, and present
    solely because the executor freezes outputs of a RUNNING record, i.e. it
    refuses a success that carries no pid at all. Task 6b replaces this adapter
    with NextflowStepRunner, which records the real child pid plus launch.json.

    Args:
        launch: ``(request, config, *, run_id, work_dir, resume) -> result`` with
            a ``run_id``, ``work_dir`` and ``exit_code`` result.
        config: Nextflow execution settings handed to the launch function.
        registry: Resolves a step pipeline name to its runnable spec.
        session_id: Session the run belongs to (recorded in the request).
        reference: Reference entry of the session; passed only to pipelines that
            require one (a pipeline that does not require a reference must not
            receive the session reference, spec section 5).

    """

    def __init__(
        self,
        launch: Callable[..., Any],
        config: NextflowConfig,
        registry: PipelineRegistry,
        *,
        session_id: str,
        reference: ReferenceEntry | None = None,
    ) -> None:
        self._launch = launch
        self._config = config
        self._registry = registry
        self._session_id = session_id
        self._reference = reference

    def run(
        self,
        step: PlanStep,
        inputs: Mapping[str, str],
        token: CancellationToken,
        *,
        run_id: str,
        work_dir: Path,
    ) -> StepExecution:
        """Launch one attempt synchronously and report its exit code."""
        work_dir = Path(work_dir)
        if token.cancelled:
            return StepExecution(
                state=RunState.CANCELLED, work_dir=work_dir, error_code="cancelled"
            )
        try:
            spec = (
                load_pipeline(step.source)
                if step.source
                else self._registry.require_runnable(step.pipeline)
            )
            request = PipelineRunRequest(
                pipeline=spec,
                params=dict(step.params),
                inputs=dict(inputs),
                reference=self._reference if spec.reference_required else None,
                session_id=self._session_id,
            )
            result = self._launch(
                request,
                self._config,
                run_id=run_id,
                work_dir=work_dir,
                resume=False,
            )
        except (KeyError, OSError, RuntimeError, ValueError) as exc:
            # A pre-launch refusal (manifest, parameters, reference policy):
            # the process never started, so this is a plain failed attempt.
            # Known limitation of this temporary bridge: the synchronous launch
            # does not distinguish a post-launch OSError/timeout from a
            # pre-launch refusal, so such a failure is also reported as
            # prelaunch_failed (non-retryable). NextflowStepRunner owns the
            # real launch states from Task 6b on.
            return StepExecution(
                state=RunState.FAILED,
                work_dir=work_dir,
                error_code="prelaunch_failed",
                error=str(exc),
            )
        # Diagnostic only: the synchronous launch does not report its child pid,
        # so this is the launching (server) process. The executor only needs a
        # non-null pid to freeze outputs on a RUNNING record; 6b replaces this
        # adapter with NextflowStepRunner and records the real child pid.
        pid = os.getpid()
        if result.exit_code == 0:
            return StepExecution(state=RunState.SUCCEEDED, exit_code=0, work_dir=work_dir, pid=pid)
        return StepExecution(
            state=RunState.FAILED,
            exit_code=result.exit_code,
            work_dir=work_dir,
            error_code="runner_failed",
            error=f"the pipeline exited with {result.exit_code}",
            pid=pid,
        )
