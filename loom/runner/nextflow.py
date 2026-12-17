"""Nextflow runner — the single path for launching pipelines (tech-spec §5).

The LLM never writes bash to run pipelines. Every launch goes through
:func:`run_pipeline`, which (no shell invocation anywhere — the command is
a ``list[str]`` passed to :class:`subprocess.Popen` without a shell):

1. validates parameters against the declarative ``pipeline.yaml`` schema
   (pydantic models — no regex over a command line);
2. enforces the reference policy (exactly one pinned version);
3. assembles the command as ``list[str]`` with parameters passed via a YAML
   params-file — the process is started without a shell, no f-strings in
   bash, no injections;
4. starts the process with :class:`subprocess.Popen` (non-blocking) and
   returns a :class:`RunHandle` for audit, waiting and cancellation.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loom.core.config import NextflowConfig
from loom.registry.loader import PipelineSpec
from loom.registry.references import ReferenceEntry
from loom.runner.params import (
    build_params_file,
    check_no_reference_mixing,
    check_reference,
    validate_inputs,
    validate_params,
)

logger = logging.getLogger(__name__)

_VERSION_RE = re.compile(r"version\s+(\S+)")

#: Env names a pipeline child may inherit from the server process (S1/B1/B27).
#: Everything else — LLM keys, tokens, DSNs, auth-file paths — is dropped.
_RUN_ENV_NAMES = frozenset({"PATH", "HOME", "TMPDIR", "LANG", "LC_ALL"})
_RUN_ENV_PREFIXES = ("NXF_", "JAVA_")
#: A caller may add explicit step/env variables, never a secret-looking one.
_SECRET_ENV_SUFFIXES = (
    "_KEY",
    "_TOKEN",
    "_SECRET",
    "_PASSWORD",
    "_PASSWD",
    "_DSN",
    "_CREDENTIALS",
)
_SECRET_ENV_NAMES = frozenset({"LOOM_AUTH_FILE"})

#: Timeout for the ``ps`` command-line probe in :func:`process_cmdline`; a
#: hung ``ps`` must never stall a cancellation.
_PS_PROBE_TIMEOUT_S = 5.0

#: Live runs started by this process, keyed by run_id (cancel/wait bookkeeping).
_ACTIVE_RUNS: dict[str, RunHandle] = {}


@dataclass
class PipelineRunRequest:
    """Everything needed to launch one pipeline run (§5).

    ``metadata`` carries non-launch markers (WP4 self-healing: e.g.
    ``build_index`` / ``pin_container_version`` set by healing strategies);
    the launcher itself ignores them in v0.
    """

    pipeline: PipelineSpec
    params: dict[str, Any]
    inputs: dict[str, str]
    reference: ReferenceEntry | None
    session_id: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class RunHandle:
    """Handle to a launched run: artefact paths, audit command, live process."""

    run_id: str
    work_dir: Path
    trace_path: Path
    params_file: Path
    command: list[str]  # assembled command, kept for audit
    process: subprocess.Popen[bytes] | None = field(default=None, repr=False, compare=False)


def _resolve_pipeline_source(source: str) -> tuple[str, bool]:
    """Return the Nextflow project argument and whether it is a local script.

    A repo-relative local `.nf` has to become an absolute path because the
    runner starts Nextflow inside the run work directory. Nextflow rejects
    `-revision` for local scripts, so the caller must omit it.
    """
    candidate = Path(source)
    if candidate.is_file():
        return str(candidate.resolve()), True
    return source, False


def _resolve_nextflow_binary(config: NextflowConfig) -> str:
    """Return the nextflow binary path; fail fast (§2.5) if unavailable."""
    if config.nextflow_path:
        if not Path(config.nextflow_path).exists():
            raise RuntimeError(
                f"nextflow binary not found at configured path: "
                f"{config.nextflow_path} (fail-fast, tech-spec §2.5)"
            )
        return config.nextflow_path
    found = shutil.which("nextflow")
    if found is None:
        raise RuntimeError(
            "nextflow binary not found: install nextflow and add it to PATH, "
            "or set nextflow_path in NextflowConfig (fail-fast, tech-spec §2.5)"
        )
    return found


def _is_run_secret(name: str) -> bool:
    """Whether an env name looks like a credential that must not reach a child."""
    upper = name.upper()
    return upper in _SECRET_ENV_NAMES or upper.endswith(_SECRET_ENV_SUFFIXES)


def build_run_env(
    overrides: Mapping[str, str] | None = None,
    *,
    base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build the environment of a Nextflow/pre-command child (S1, B1, B27).

    The base is an allowlist of the server process: PATH, HOME, TMPDIR,
    LANG/LC_ALL and the NXF_*/JAVA_* families the runtime needs. Explicit
    overrides (a step's environment: the prefix's bin/ on PATH, CONDA_PREFIX,
    ...) are merged on top. A secret-looking name is refused in BOTH sources:
    an allowed prefix is not a bypass (NXF_AUTH_TOKEN, JAVA_SECRET_KEY), and a
    pipeline or repair command must not be able to echo server credentials.
    """
    source = os.environ if base is None else base
    env = {
        name: value
        for name, value in source.items()
        if (name in _RUN_ENV_NAMES or name.startswith(_RUN_ENV_PREFIXES))
        and not _is_run_secret(name)
    }
    if overrides:
        env.update((name, value) for name, value in overrides.items() if not _is_run_secret(name))
    return env


def run_pipeline(
    request: PipelineRunRequest,
    config: NextflowConfig,
    *,
    run_id: str | None = None,
    work_dir: str | Path | None = None,
    resume: bool = False,
    env: Mapping[str, str] | None = None,
) -> RunHandle:
    """Validate, assemble and launch a pipeline run (non-blocking).

    Args:
        request: Pipeline, parameters, inputs, reference and session id.
        config: Nextflow execution settings (binary, profile, work dir).
        run_id: Pre-generated run id (WP2 graceful shutdown: fixed in the
            session state before the launch); None → generated here.
        work_dir: Pre-generated work dir; None → ``config.work_dir / run_id``.
        resume: Attach to an existing run (``-resume``) instead of starting
            a fresh one — used when a previous process was interrupted by a
            server restart (§13.1).
        env: Explicit step/environment overrides merged into the allowlist
            built from the server environment; None means allowlist only.

    Returns:
        Handle with run id, work dir, trace path, params-file path and the
        assembled command (for audit).

    Raises:
        ValueError: Parameter validation, reference policy, or input
            validation failed (all problems are reported before Nextflow is
            launched).
        RuntimeError: Nextflow binary or configured config file not found
            (fail-fast, §2.5).

    """
    normalized = validate_params(request.pipeline, request.params)
    check_reference(request.pipeline, request.reference)
    check_no_reference_mixing(request.inputs, request.reference)

    binary = _resolve_nextflow_binary(config)
    config_file = Path(config.config_file).resolve() if config.config_file else None
    if config_file is not None and not config_file.is_file():
        raise RuntimeError(
            f"nextflow config file not found: {config.config_file} "
            "(LOOM_NEXTFLOW_CONFIG, fail-fast before launch)"
        )

    if run_id is None:
        timestamp = time.strftime("%Y%m%dT%H%M%S")
        run_id = f"{request.session_id}-{timestamp}-{uuid.uuid4().hex[:8]}"
    if work_dir is None:
        work_dir = Path(config.work_dir) / run_id
    work_dir = Path(work_dir)

    # Fail before allocating the work dir or starting Nextflow: a typo in a
    # FASTQ path or a malformed samplesheet must not cost minutes of runtime.
    # Relative inputs resolve against the run work dir, which is also
    # Nextflow's cwd and the base for the default ``outdir: results``.
    input_problems = validate_inputs(request.inputs, base_dir=work_dir)
    if input_problems:
        raise ValueError("input validation failed: " + "; ".join(input_problems))

    work_dir.mkdir(parents=True, exist_ok=True)
    trace_path = work_dir / "trace.txt"
    params_file = build_params_file(
        request.pipeline, normalized, request.inputs, request.reference, work_dir
    )

    # Command as list[str]: parameters travel via the YAML params-file,
    # never via an interpolated bash string → no shell injections.
    pipeline_source, local_source = _resolve_pipeline_source(request.pipeline.nextflow.pipeline)
    # -c is a Nextflow launcher option: it must precede the run subcommand.
    # The path is resolved here because the run's cwd is the work dir.
    config_arg = ["-c", str(config_file)] if config_file is not None else []
    command = [binary, *config_arg, "run", pipeline_source]
    if not local_source:
        # Nextflow only accepts -revision for remote projects; a local .nf is
        # versioned by the repository checkout itself.
        command.extend(["-revision", request.pipeline.nextflow.revision])
    command.extend(
        [
            # An empty profile means the pipeline's own nextflow.config
            # decides the executor (e.g. the local synthetic fixture).
            *(["-profile", config.profile] if config.profile else []),
            "-params-file",
            str(params_file),
            "-work-dir",
            str(work_dir),
            "-with-trace",
            str(trace_path),
        ]
    )
    memory_gb = request.metadata.get("memory_gb")
    if isinstance(memory_gb, (int, float)) and memory_gb > 0:
        # A healing revision that asked for more memory. This is a Nextflow
        # DEFAULT, not a per-task override: the number applies to every
        # process the pipeline launches, and a process pinned by
        # withName/withLabel in the pipeline config still wins over it. The
        # plan budget therefore bounds one step's request, not the run's
        # total allocation; a scoped -c config would need the Nextflow process
        # name, which the manifest does not carry.
        command.extend(["-process.memory", f"{float(memory_gb):g} GB"])
    if resume:
        command.append("-resume")

    log_path = work_dir / "runner.log"
    log_handle = log_path.open("a" if resume else "w", encoding="utf-8")
    try:
        process = subprocess.Popen(
            command,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            cwd=str(work_dir),  # the run executes inside its work dir (T11.4)
            # Secrets of the server process never reach the pipeline's children.
            env=build_run_env(env),
            # Own session → nextflow is a process-group leader, so cancel()
            # can signal the whole group (launcher + JVM children), not just
            # the launcher pid (T6.2).
            start_new_session=True,
        )
    finally:
        log_handle.close()  # the child inherited the fd; parent must not leak it

    handle = RunHandle(
        run_id=run_id,
        work_dir=work_dir,
        trace_path=trace_path,
        params_file=params_file,
        command=command,
        process=process,
    )
    _ACTIVE_RUNS[run_id] = handle
    logger.info(
        "pipeline run started: run_id=%s pipeline=%s revision=%s local=%s profile=%s pid=%s resume=%s",
        run_id,
        request.pipeline.nextflow.pipeline,
        request.pipeline.nextflow.revision,
        local_source,
        config.profile,
        process.pid,
        resume,
    )
    return handle


def process_cmdline(pid: int) -> str | None:
    """Public attribution probe used by the execution layer's cancellation."""
    return _process_cmdline(pid)


def _process_cmdline(pid: int) -> str | None:
    """Best-effort command line of a live process, or ``None`` if unknown.

    ``/proc/<pid>/cmdline`` is the portable-on-Linux fast path; ``ps`` is the
    macOS/BSD fallback. Either probe can be unavailable (minimal container
    without ``procps``, a sandbox blocking ``ps``, a pid that exited between
    the liveness check and the probe) — in that case the caller must not treat
    "could not attribute this pid" as "the run finished".

    Args:
        pid: Process id to inspect.

    Returns:
        The command line with NUL separators replaced by spaces; ``""`` when
        the probe succeeded but produced no output while the pid still exists
        (zombie or vanished command line); ``None`` when no
        probe could answer at all (``ps`` missing, blocked by a sandbox, or
        exiting non-zero) — the caller must treat that as "unattributable",
        never as "finished".

    """
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        raw = b""
    if raw:
        return raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
    try:
        probe = subprocess.run(
            # -ww: macOS truncates the command line to the display width
            # without it, which would hide the launcher's name.
            ["ps", "-p", str(pid), "-ww", "-o", "command="],
            capture_output=True,
            text=True,
            check=False,
            timeout=_PS_PROBE_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        # `ps` missing, not executable, or blocked by a sandbox: no attribution.
        return None
    if probe.returncode != 0:
        # ps could not produce an answer (permission, unsupported pid, ...);
        # this is not evidence that the process is gone.
        return None
    # Probe succeeded: "" is a valid answer (no output) and means "not running
    # a pipeline", not "could not attribute".
    return probe.stdout.strip()


def check_nextflow(config: NextflowConfig) -> str:
    """Return the nextflow version (``nextflow -version``) — for /ready (§2.5).

    Args:
        config: Nextflow execution settings (binary resolution).

    Returns:
        Version string parsed from JSON output (``version`` key) or from
        plain stdout.

    Raises:
        RuntimeError: Binary not found, non-zero exit, timeout, or
            unparseable output.

    """
    binary = _resolve_nextflow_binary(config)
    try:
        proc = subprocess.run(
            [binary, "-version"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env=build_run_env(),  # the version probe starts a JVM too (S1)
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"nextflow -version timed out: {binary}") from exc
    if proc.returncode != 0:
        raise RuntimeError(
            f"nextflow -version failed (exit {proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict) and data.get("version"):
        return str(data["version"])

    match = _VERSION_RE.search(proc.stdout)
    if match:
        return match.group(1)
    raise RuntimeError(f"cannot parse nextflow version from output: {proc.stdout[:200]!r}")


#: Seconds a cancelled Nextflow process gets to exit on SIGTERM before SIGKILL.
CANCEL_GRACE_S = 10.0


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    """SIGKILL the launcher's process group (falls back to the process itself)."""
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        process.kill()


def _signal_group(process: subprocess.Popen[bytes], sig: int) -> None:
    """Send ``sig`` to the launcher's process group (fallback: the process)."""
    try:
        os.killpg(os.getpgid(process.pid), sig)
    except (OSError, ProcessLookupError):  # ProcessLookupError ⊂ OSError
        process.send_signal(sig)  # signal to the launcher only


def _escalate_kill(run_handle: RunHandle) -> None:
    """Wait out the SIGTERM grace period, then SIGKILL the process group."""
    process = run_handle.process
    if process is None:
        return
    try:
        process.wait(timeout=CANCEL_GRACE_S)
    except subprocess.TimeoutExpired:
        logger.warning(
            "cancel: run_id=%s ignored SIGTERM for %.0fs — sending SIGKILL",
            run_handle.run_id,
            CANCEL_GRACE_S,
        )
        _kill_process_group(process)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=10)
    finally:
        _ACTIVE_RUNS.pop(run_handle.run_id, None)


def cancel(run_handle: RunHandle) -> None:
    """Cancel a running pipeline: SIGTERM now, SIGKILL after the grace period.

    The process is started with ``start_new_session=True`` (see
    :func:`run_pipeline`), so the launcher is its own process-group leader —
    signalling the group reaches the launcher *and* its children (e.g. the
    JVM). Escalation runs on a daemon thread so the API call stays
    non-blocking, and the handle stays registered until the process is gone
    so a second ``cancel`` can escalate again. No-op if it already exited.

    """
    process = run_handle.process
    if process is None or process.poll() is not None:
        _ACTIVE_RUNS.pop(run_handle.run_id, None)
        return
    _signal_group(process, signal.SIGTERM)
    logger.info(
        "cancel requested: run_id=%s (SIGTERM sent, pid=%s)",
        run_handle.run_id,
        process.pid,
    )
    threading.Thread(
        target=_escalate_kill,
        args=(run_handle,),
        daemon=True,
        name=f"loom-cancel-{run_handle.run_id}",
    ).start()


def get_active_run(run_id: str) -> RunHandle | None:
    """Return the live run handle registered for ``run_id``, or ``None``.

    Used by the batch cancel path (WP7, §9.1): a running session's Nextflow
    process is cancelled through its handle. Only runs started by THIS
    process are registered (§13.1: after a restart the run is re-attached
    via ``-resume``, and the new process re-registers it on launch).

    """
    return _ACTIVE_RUNS.get(run_id)


def unregister_run(run_id: str) -> None:
    """Remove ``run_id`` from the active-runs registry (idempotent).

    Leak guard (audit T11.4): callers that drive a run to completion without
    necessarily calling :func:`wait` or :func:`cancel` (e.g.
    ``default_runner_fn``) must use this in a ``finally`` block so a failed
    wait never leaves a stale handle in :data:`_ACTIVE_RUNS`.

    Args:
        run_id: Run id whose handle should be forgotten; unknown ids are ignored.

    """
    _ACTIVE_RUNS.pop(run_id, None)


def wait(run_handle: RunHandle, timeout_s: float | None = None) -> int:
    """Block until the run finishes; return its exit code (CLI/tests).

    Args:
        run_handle: Handle from :func:`run_pipeline`.
        timeout_s: Max seconds to wait; ``None`` waits indefinitely.

    Returns:
        Process exit code.

    Raises:
        RuntimeError: The handle has no live process.
        TimeoutError: Timed out — the process is cancelled (SIGTERM) first.

    """
    if run_handle.process is None:
        raise RuntimeError(f"run {run_handle.run_id} has no live process")
    try:
        returncode = run_handle.process.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        cancel(run_handle)
        # A single SIGTERM is a request, not a guarantee: the JVM may ignore
        # it. Escalate to SIGKILL after a grace period and reap the process,
        # otherwise an orphan keeps writing into the (reused) run directory.
        try:
            run_handle.process.wait(timeout=CANCEL_GRACE_S)
        except subprocess.TimeoutExpired:
            _kill_process_group(run_handle.process)
            try:
                run_handle.process.wait(timeout=10)
            except subprocess.TimeoutExpired as still:
                raise TimeoutError(
                    f"run {run_handle.run_id} could not be killed after cancellation"
                ) from still
        _ACTIVE_RUNS.pop(run_handle.run_id, None)
        raise TimeoutError(
            f"run {run_handle.run_id} did not finish within {timeout_s}s — cancelled"
        ) from exc
    _ACTIVE_RUNS.pop(run_handle.run_id, None)
    return returncode


__all__ = [
    "PipelineRunRequest",
    "RunHandle",
    "build_run_env",
    "cancel",
    "check_nextflow",
    "get_active_run",
    "process_cmdline",
    "run_pipeline",
    "unregister_run",
    "wait",
]
