"""NextflowStepRunner: launch one plan step with a durable launch intent.

The runner owns exactly the process side of a step: it creates the launch lock
before any Popen, records an atomic launch.json (run_id, pid, start_time,
cmdline) around the launch, waits for the exit code and cancels through the
existing process-group helpers. RunLedger state (prelaunch/running/terminal)
stays in the executor.

launch.json is the liveness source. A record with a null pid means the launch
intent exists but the process id was not recorded yet (the Popen-to-write
window); recovery treats it as interrupted, never as finished and never as a
reason to launch again. A work dir holding a legacy nextflow.pid but no
launch.json predates that record: it is refused as interrupted/HITL until an
operator reconciles it, never relaunched automatically.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import signal
import subprocess
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from loom.agent.tools.environments import (
    environment_prefix,
    environment_process_env,
    resolve_environment,
)
from loom.core.config import NextflowConfig
from loom.execution.compiler import DEFAULT_MEMORY_GB
from loom.execution.executor import CancellationToken, StepExecution
from loom.execution.models import PlanStep, RunState
from loom.registry.enums import AnalysisType
from loom.registry.loader import NextflowSpec, PipelineSpec, load_pipeline
from loom.registry.references import (
    ReferenceEntry,
    load_reference_entries,
    reference_registry_file,
    same_reference_identity,
)
from loom.runner.nextflow import (
    CANCEL_GRACE_S,
    PipelineRunRequest,
    cancel,
    get_active_run,
    process_cmdline,
    run_pipeline,
    unregister_run,
    wait,
)

logger = logging.getLogger(__name__)

__all__ = [
    "LAUNCH_JSON",
    "LAUNCH_LOCK",
    "PRE_COMMANDS_LOG",
    "PRE_COMMANDS_MARKER",
    "LaunchState",
    "NextflowStepRunner",
    "PipelineRegistry",
    "cancel_live_run",
    "cancel_work_dir",
    "clear_launch_record",
    "inspect_launch",
    "process_start_time",
]

#: Created with O_EXCL before any Popen; its existence is the launch intent.
LAUNCH_LOCK = "launch.lock"
#: Atomic durable record of the launched process: run_id, pid, start_time,
#: cmdline. pid is null between the lock and the post-Popen write.
LAUNCH_JSON = "launch.json"
#: Legacy marker from work dirs created before launch.json existed. Read only
#: to refuse those dirs as HITL; this runner never writes it.
LEGACY_PID_MARKER = "nextflow.pid"
#: Records which preparation commands a resume must NOT run again.
PRE_COMMANDS_MARKER = "pre_commands.done"
#: Durable copy of the preparation output: a fresh launch truncates runner.log.
PRE_COMMANDS_LOG = "pre_commands.log"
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


def _remove_launch_intent(work_dir: Path) -> None:
    """Remove the launch record only, never the lock this process now holds."""
    _remove_quiet(work_dir / LAUNCH_JSON)
    _remove_quiet(work_dir / f"{LAUNCH_JSON}.tmp")


@dataclass(frozen=True)
class LaunchState:
    """The durable launch record of one attempt work dir (spec 4.6).

    present is False when no launch.json exists (the attempt never recorded an
    intent, or its record was cleaned up after a confirmed death). parseable is
    False when the file exists but cannot be attributed: recovery must treat that
    as interrupted/HITL and never delete it. liveness is one of "live", "dead",
    "unknown" (a recorded intent without a pid, an alive-but-unattributable
    process, or a probe that cannot answer) or "absent".
    """

    present: bool = False
    parseable: bool = False
    liveness: str = "absent"
    run_id: str | None = None
    pid: int | None = None


def inspect_launch(work_dir: str | Path) -> LaunchState:
    """Classify the launch record of one work dir without touching anything."""
    work_dir = Path(work_dir)
    if not (work_dir / LAUNCH_JSON).exists():
        return LaunchState()
    meta = _read_launch(work_dir)
    if meta is None:
        return LaunchState(present=True, parseable=False, liveness="unknown")
    pid = meta["pid"]
    return LaunchState(
        present=True,
        parseable=True,
        liveness=_launch_liveness(meta),
        run_id=str(meta["run_id"]),
        pid=pid if isinstance(pid, int) else None,
    )


def clear_launch_record(work_dir: str | Path, *, force: bool = False) -> bool:
    """Remove the launch record of a run whose process is confirmed dead.

    A live or unattributable process keeps its record (False): deleting it would
    destroy the only way to find that process. An unparseable record is kept too,
    unless force=True: that is the explicit human assertion that the process is
    gone, and it is the only way to clear corrupt metadata (the caller records
    who asserted it). A work dir with no launch.json has its stale launch lock
    removed only when no intent was ever recorded (the lock is then the remains
    of a crashed prelaunch).
    """
    work_dir = Path(work_dir)
    state = inspect_launch(work_dir)
    if state.present and state.liveness != "dead" and not force:
        return False
    _cleanup_launch_files(work_dir)
    return True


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


def cancel_live_run(run_id: str) -> bool:
    """Cancel a run this process launched, by its executor run id.

    The session service keeps the live run id of a plan step for shutdown and
    batch cancel, and the low-level registry is keyed by that same id. Going
    through the execution layer keeps the low-level runner module out of the
    server: an unknown id is a no-op (the run finished, or another process
    owns it) and never an error.
    """
    handle = get_active_run(run_id)
    if handle is None:
        return False
    cancel(handle)
    return True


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


def _completed_pre_commands(work_dir: Path) -> tuple[tuple[int, tuple[str, ...]], ...]:
    """The preparation commands a previous attempt in this work dir completed.

    A corrupt or unreadable marker yields nothing: re-running an idempotent
    index build is harmless, while trusting a half-written record is not.
    """
    try:
        data = json.loads((work_dir / PRE_COMMANDS_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    if not isinstance(data, list):
        return ()
    completed: list[tuple[int, tuple[str, ...]]] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        index = entry.get("index")
        argv = entry.get("argv")
        if not isinstance(index, int) or isinstance(index, bool):
            continue
        if not isinstance(argv, list) or not all(isinstance(item, str) for item in argv):
            continue
        completed.append((index, tuple(argv)))
    return tuple(completed)


def _record_pre_command(work_dir: Path, index: int, argv: tuple[str, ...]) -> None:
    """Append one completed preparation command to the resume marker."""
    completed = (*_completed_pre_commands(work_dir), (index, argv))
    payload = [
        {"index": item_index, "argv": list(item_argv)} for item_index, item_argv in completed
    ]
    target = work_dir / PRE_COMMANDS_MARKER
    temporary = work_dir / f"{PRE_COMMANDS_MARKER}.tmp"
    try:
        temporary.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.replace(temporary, target)
    except OSError:
        # The marker only spares a resume a repeated (idempotent) build: losing
        # it never fails the step.
        logger.warning("cannot record the completed pre-command in %s", work_dir, exc_info=True)


def _append_pre_command_log(work_dir: Path, text: str) -> None:
    """Append one preparation block to the run log and a durable copy.

    run_pipeline opens runner.log with "w" for a fresh launch, so the block is
    mirrored into pre_commands.log: the evidence of what was prepared must
    survive the launcher truncating the run log.
    """
    for name in ("runner.log", PRE_COMMANDS_LOG):
        try:
            with (work_dir / name).open("a", encoding="utf-8") as handle:
                handle.write(text)
        except OSError:
            logger.warning("cannot append the pre-command log in %s", work_dir, exc_info=True)


#: Serializes the process-environment patch of one launch. The launcher starts
#: Nextflow with the inherited environment (it takes no env mapping), so a
#: step's prefix is made visible for the duration of the launch call only.
_LAUNCH_ENV_LOCK = threading.Lock()

#: The process-environment keys a step's environment overrides.
_ENV_KEYS = ("PATH", "CONDA_PREFIX")


@contextlib.contextmanager
def _launched_environment(env_dir: Path | None) -> Iterator[None]:
    """Run one launch with an environment's bin/ first on PATH.

    A conda prefix is not usable by activation alone when the caller is not a
    shell: bin/ on PATH is what makes samtools resolve, and CONDA_PREFIX is
    what lets the packaged scripts find their own libraries. The launcher takes
    no env mapping, so the patch is applied to the process environment for the
    duration of the launch call: the child snapshots it when it forks, and the
    lock keeps two concurrent launches from seeing each other's prefix.
    """
    # The lock is taken even when the step declared no environment: an
    # env-less launch that forked while another thread had a prefix patched
    # into os.environ inherited it, and its provenance then claimed the
    # deployment environment while it ran another step's binaries
    # (2026-11-12 audit). run_pipeline is non-blocking (Popen), so the lock
    # covers validation plus the fork, not the run itself.
    with _LAUNCH_ENV_LOCK:
        if env_dir is None:
            yield
            return
        patched = environment_process_env(env_dir, os.environ)
        previous = {key: os.environ.get(key) for key in _ENV_KEYS}
        for key in _ENV_KEYS:
            os.environ[key] = patched[key]
        try:
            yield
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def _script_pins_container(step: PlanStep) -> bool:
    """Whether the step's local script names a container image for its processes.

    The same directive check the capability probe applies: a script that pins
    an image needs the deployment's container profile, one that does not would
    make that profile demand an image the script never names.
    """
    try:
        body = Path(str(step.script)).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(line.strip().startswith("container ") for line in body.splitlines())


def _script_pipeline(step: PlanStep) -> PipelineSpec:
    """The executable spec of a step carrying the agent's own Nextflow script.

    A local script has no registry manifest, so the runner synthesizes the
    minimum spec the launcher needs: the absolute script path (Nextflow gets
    it as the project argument, without `-revision`), free-form passthrough
    parameters and no reference block. The bytes are re-hashed first: a plan
    compiled against one script must not launch a file edited afterwards.
    """
    script = Path(str(step.script))
    try:
        digest = hashlib.sha256(script.read_bytes()).hexdigest()
    except OSError as exc:
        raise ValueError(f"local script is unreadable: {script}: {exc}") from exc
    if step.script_sha256 is not None and digest != step.script_sha256:
        raise ValueError(f"local script changed since the plan was compiled: {script}")
    return PipelineSpec(
        schema_version=1,
        name=step.pipeline,
        version="0.0.0",
        description=f"local Nextflow script {script.name}",
        analysis_type=AnalysisType.PREPROCESSING,
        organism_scope=[],
        input_types=[],
        reference_required=False,
        tier="optional",
        status="approved",
        nextflow=NextflowSpec(pipeline=str(script), revision="local", profile=None),
        parameters=[],
        thresholds={},
        expected_outputs=[],
        resources=None,
        passthrough_params=True,
    )


def _manifest_memory(spec: PipelineSpec) -> float:
    """The memory the manifest pins (the compiler's default when it pins none)."""
    if spec.resources is not None:
        return float(spec.resources.memory_gb)
    return DEFAULT_MEMORY_GB


class NextflowStepRunner:
    """Launch one plan step through the existing Nextflow runner.

    Args:
        registry: Resolves a step's pipeline name to its runnable spec.
        config: Nextflow binary/profile/work-root settings.
        session_id: Session the run belongs to (recorded in the request).
        reference: Reference entry for pipelines that require one. A step whose
            pipeline does not require a reference never receives it, even when
            the session resolved one (a chain mixes pipelines).
        references: Registry entries used to resolve a step's pinned digest. A
            text-only session has no session entry, so the plan's own
            reference_sha256 is looked up here; a digest the registry no longer
            holds fails closed instead of launching with another reference.
        run_timeout_s: Wall-clock cap for one launch; None takes the value of
            config.run_timeout_s (which the session service fills from
            LOOM_RUN_TIMEOUT_SECONDS). A timed-out run is cancelled and reaped,
            never left owning the session's concurrency slot.
        config.pre_command_timeout_s: Wall-clock cap for one preparation
            command, read from LOOM_PRE_COMMAND_TIMEOUT_S by the session service.
        env_root: Root of the environments ensure_environment builds. A step
            that names an environment runs Nextflow in that prefix; None means
            this runner cannot honour an env step, which is a launch-time
            refusal rather than a silent fallback to the base environment.

    """

    def __init__(
        self,
        registry: PipelineRegistry,
        config: NextflowConfig,
        *,
        session_id: str,
        reference: ReferenceEntry | None = None,
        references: Sequence[ReferenceEntry] = (),
        references_path: str | Path | None = None,
        run_timeout_s: float | None = None,
        env_root: str | Path | None = None,
    ) -> None:
        self._registry = registry
        self._config = config
        self._session_id = session_id
        self._reference = reference
        self._references = tuple(references)
        # The live registry file: re-read on every launch, so a reference
        # pinned mid-session (the runner was built before the pin) is found.
        self._references_path = Path(references_path) if references_path is not None else None
        self._run_timeout_s = config.run_timeout_s if run_timeout_s is None else run_timeout_s
        self._pre_command_timeout_s = config.pre_command_timeout_s
        self._env_root = Path(env_root) if env_root is not None else None

    def _entries(self) -> Sequence[ReferenceEntry]:
        """The registry entries as they are NOW: a pin rewrites the file."""
        if self._references_path is not None:
            return load_reference_entries(self._references_path)
        return self._references

    def _session_entry(self, entries: Sequence[ReferenceEntry]) -> ReferenceEntry | None:
        """The session entry refreshed by 4-key identity, or a fail-closed refusal.

        The drive's runner is built before a mid-session pin, so self._reference
        may still carry PLACEHOLDER; the live registry is consulted first. A
        readable registry that no longer holds the identity is an error, never
        a silent fallback to another reference.
        """
        entry = self._reference
        if entry is None:
            return None
        for candidate in entries:
            if same_reference_identity(candidate, entry):
                return candidate
        if reference_registry_file(self._references_path) is not None:
            raise ValueError(
                f"the session reference {entry.organism}/{entry.assembly} is no longer in "
                "the registry: re-pin it before launching another plan"
            )
        return entry

    def _reference_for(self, step: PlanStep) -> ReferenceEntry | None:
        """The entry a step consumes: its pinned digest, resolved live.

        A plan records only the digest. A manifest session pins the entry, and
        the step must agree with it (relaunch_attempt bypasses validate_plan,
        so the runner is the last guard). A text-only session has no entry, so
        the digest is looked up in the live registry; a digest that is absent,
        or maps to several identities, fails closed: launching with another
        reference would claim a provenance the plan never recorded.
        """
        entries = self._entries()
        session_entry = self._session_entry(entries)
        digest = step.reference_sha256
        if not digest:
            return session_entry
        wanted = digest.lower()
        if session_entry is not None:
            if session_entry.sha256.lower() != wanted:
                raise ValueError(
                    f"step {step.id!r}: the plan pins {wanted}, but the session pins "
                    f"{session_entry.sha256.lower()}; a manifest session cannot override "
                    "its reference"
                )
            return session_entry
        matches = [entry for entry in entries if entry.sha256.lower() == wanted]
        if not matches:
            raise ValueError(f"step {step.id!r}: reference digest {digest} is not in the registry")
        identities = {
            (entry.organism, entry.assembly, entry.source, entry.source_release)
            for entry in matches
        }
        if len(identities) > 1:
            raise ValueError(
                f"step {step.id!r}: reference digest {digest} maps to several registry "
                "identities; the registry must disambiguate"
            )
        return matches[0]

    # -- preparation commands -------------------------------------------------

    def _run_pre_commands(
        self,
        step: PlanStep,
        work_dir: Path,
        token: CancellationToken,
        *,
        resume: bool,
    ) -> StepExecution | None:
        """Run the step's argv preparation commands; None when all succeeded.

        The commands run in the attempt work dir BEFORE Nextflow starts (a
        repair step's index build). A resume skips the commands an earlier
        attempt already completed, recorded in PRE_COMMANDS_MARKER: the
        preparation of a dead attempt is not repeated, just like the launch it
        belonged to. A non-zero exit (or a timeout) is a distinct failure, so
        the pipeline is never started on an unprepared work dir.
        """
        if not step.pre_commands:
            return None
        completed = _completed_pre_commands(work_dir) if resume else ()
        for index, argv in enumerate(step.pre_commands):
            if token.cancelled:
                return StepExecution(
                    state=RunState.CANCELLED, work_dir=work_dir, error_code="cancelled"
                )
            if (index, argv) in completed:
                continue
            outcome = self._run_pre_command(argv, work_dir, token)
            if outcome is not None:
                return outcome
            _record_pre_command(work_dir, index, argv)
        return None

    def _run_pre_command(
        self, argv: tuple[str, ...], work_dir: Path, token: CancellationToken
    ) -> StepExecution | None:
        """Run one preparation command in the work dir; None on success."""
        label = " ".join(argv)
        header = f"[pre-command] {label}\n"
        try:
            process = subprocess.Popen(
                list(argv),
                cwd=str(work_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                # Own session, like the launcher: a timeout can end the whole
                # group instead of a wrapper whose children keep writing.
                start_new_session=True,
            )
        except OSError as exc:
            _append_pre_command_log(work_dir, header + f"[pre-command] cannot start: {exc}\n")
            return StepExecution(
                state=RunState.FAILED,
                work_dir=work_dir,
                error_code="pre_command_failed",
                error=f"pre-command {label!r} cannot start: {exc}",
            )

        def on_cancel() -> None:
            with contextlib.suppress(OSError):
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)

        token.on_cancel(on_cancel)
        try:
            try:
                raw, _ = process.communicate(timeout=self._pre_command_timeout_s)
            except subprocess.TimeoutExpired:
                on_cancel()
                process.communicate()
                message = f"pre-command {label!r} timed out after {self._pre_command_timeout_s:g}s"
                _append_pre_command_log(work_dir, header + f"[pre-command] {message}\n")
                return StepExecution(
                    state=RunState.FAILED,
                    work_dir=work_dir,
                    error_code="pre_command_failed",
                    error=message,
                )
        finally:
            token.remove_callback(on_cancel)
        output = (raw or b"").decode("utf-8", errors="replace")
        code = process.returncode
        _append_pre_command_log(work_dir, header + output + f"[pre-command] exit {code}\n")
        if token.cancelled:
            return StepExecution(
                state=RunState.CANCELLED, work_dir=work_dir, error_code="cancelled"
            )
        if code != 0:
            return StepExecution(
                state=RunState.FAILED,
                work_dir=work_dir,
                error_code="pre_command_failed",
                error=f"pre-command {label!r} exited with {code}",
            )
        return None

    def _environment(self, step: PlanStep) -> Path | None:
        """The environment directory a step names, resolved under the env root.

        A step without an env runs in the deployment environment. A name this
        runner cannot resolve is a launch-time refusal: silently falling back to
        the base environment would run a pipeline without the tools the plan
        asked for, and the run would fail later for a reason nobody can read.
        """
        name = step.env
        if name is None:
            return None
        if self._env_root is None:
            raise ValueError(
                f"step {step.id!r} names environment {name!r}, but this runner has no "
                "environment root"
            )
        env_dir = resolve_environment(self._env_root, name)
        # A half-created environment has no bin/: fail before Nextflow starts.
        environment_prefix(env_dir)
        return env_dir

    def _launch_config(self, spec: PipelineSpec, step: PlanStep) -> NextflowConfig:
        """The config one launch runs with: profile precedence and local scripts.

        A manifest may pin its own profile (e.g. "local" for a pipeline that
        needs no container engine) and an explicit one always wins. A local
        script carries no manifest and usually no container directive, so the
        deployment's container profile would make Nextflow demand an image the
        script never names: such a step launches without a profile (the
        standard run) in the environment it declared.
        """
        if spec.nextflow.profile is not None:
            return replace(self._config, profile=spec.nextflow.profile)
        if step.script is not None and not _script_pins_container(step):
            return replace(self._config, profile="")
        return self._config

    def run(
        self,
        step: PlanStep,
        inputs: Mapping[str, str],
        token: CancellationToken,
        *,
        run_id: str,
        work_dir: Path,
        resume: bool = False,
    ) -> StepExecution:
        """Launch one attempt, wait for it, and report the outcome.

        resume=True re-launches the SAME attempt in the same work dir with
        Nextflow -resume (spec 4.6: a finished process whose outputs do not
        verify). It is the only mode that accepts an existing dead launch
        record: a live or unattributable one is still refused, and the default
        (resume=False) keeps every normal attempt's behaviour unchanged.
        """
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        if token.cancelled:
            return StepExecution(
                state=RunState.CANCELLED, work_dir=work_dir, error_code="cancelled"
            )
        # An old work dir can carry nextflow.pid from a run launched before
        # launch.json existed. No modern record proves that process is gone, so
        # a second launch here could start Nextflow twice. Refuse it for the
        # operator to reconcile; do not even take the lock.
        if (work_dir / LEGACY_PID_MARKER).exists() and not (work_dir / LAUNCH_JSON).exists():
            return StepExecution(
                state=RunState.INTERRUPTED,
                work_dir=work_dir,
                error_code="open_run",
                error=(
                    "this work dir has a legacy nextflow.pid but no launch.json; "
                    "reconcile it manually before relaunching (nothing was started)"
                ),
            )
        lock = work_dir / LAUNCH_LOCK
        try:
            descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            # A resume of a confirmed dead process may take over its stale lock;
            # anything else is the Popen window and must never be launched into.
            if not resume or _launch_liveness(_read_launch(work_dir) or {}) != "dead":
                return StepExecution(
                    state=RunState.INTERRUPTED,
                    work_dir=work_dir,
                    error_code="open_run",
                    error="a launch lock already exists; recovery must reconcile it",
                )
            _remove_quiet(lock)
            try:
                descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except OSError as exc:
                return StepExecution(
                    state=RunState.INTERRUPTED,
                    work_dir=work_dir,
                    error_code="open_run",
                    error=f"the stale launch lock cannot be taken over: {exc}",
                )
        except OSError as exc:
            return StepExecution(
                state=RunState.FAILED,
                work_dir=work_dir,
                error_code="prelaunch_failed",
                error=f"cannot create the launch lock: {exc}",
            )
        os.close(descriptor)
        # A live process that a timeout could not reap keeps its launch lock
        # and launch.json: the durable record must outlive this attempt so
        # cancel and recovery can find the process.
        keep_lock = False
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
                if liveness != "dead":
                    # Live or unattributable: never a duplicate, never a cleanup.
                    return StepExecution(
                        state=RunState.INTERRUPTED,
                        work_dir=work_dir,
                        error_code="open_run",
                        error="a launch record already exists; recovery must reconcile it",
                    )
                if not resume:
                    return StepExecution(
                        state=RunState.INTERRUPTED,
                        work_dir=work_dir,
                        error_code="existing_run",
                        error="this work dir already contains a finished run",
                    )
                # An explicit -resume of a confirmed dead process: the old
                # intent is replaced by the new one below (the lock this process
                # now holds stays).
                _remove_launch_intent(work_dir)
            # Preparation happens before the launch intent exists: a command
            # that fails leaves no phantom run behind, and the step never
            # starts Nextflow on an unprepared work dir.
            prepared = self._run_pre_commands(step, work_dir, token, resume=resume)
            if prepared is not None:
                return prepared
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
                spec = self._pipeline_for(step)
                request = PipelineRunRequest(
                    pipeline=spec,
                    params=dict(step.params),
                    inputs=dict(inputs),
                    # A step only receives the session reference when its
                    # pipeline requires one: an unrelated chain step must not
                    # get a block it never asked for (the runner warns about
                    # it and the pipeline may misread it).
                    reference=(self._reference_for(step) if spec.reference_required else None),
                    session_id=self._session_id,
                    # A repair revision may carry a higher memory request than
                    # the manifest hint (an OOM repair). The launcher turns it
                    # into a Nextflow process directive; without this the plan
                    # would ask for more memory and the launch would not.
                    metadata=(
                        {"memory_gb": step.resources.memory_gb}
                        if step.resources.memory_gb > _manifest_memory(spec)
                        else {}
                    ),
                )
                run_config = self._launch_config(spec, step)
                # The environment a step named is made visible to the launcher
                # for the duration of this call: bin/ first on PATH and
                # CONDA_PREFIX pointing at the prefix.
                environment = self._environment(step)
                with _launched_environment(environment):
                    handle = run_pipeline(
                        request,
                        run_config,
                        run_id=run_id,
                        work_dir=work_dir,
                        resume=resume,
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
                code = wait(handle, timeout_s=self._run_timeout_s)
            except TimeoutError as exc:
                # The wall-clock cap cancelled the process. wait() raises this
                # both when the run was reaped and when SIGTERM/SIGKILL could
                # not end it (D-state, a failing kill), so the durable record
                # may only be cleaned up after a confirmed death: a live
                # process keeps launch.json/launch.lock for cancel and
                # recovery, and the step is interrupted, never a clean timeout.
                if handle.process is not None and handle.process.poll() is None:
                    keep_lock = True
                    return StepExecution(
                        state=RunState.INTERRUPTED,
                        work_dir=work_dir,
                        error_code="timeout_unkillable",
                        error=str(exc),
                        pid=pid,
                    )
                _cleanup_launch_files(work_dir)
                return StepExecution(
                    state=RunState.FAILED,
                    work_dir=work_dir,
                    error_code="timeout",
                    error=str(exc),
                    pid=pid,
                )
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
            if not keep_lock:
                _remove_quiet(lock)

    def _pipeline_for(self, step: PlanStep) -> PipelineSpec:
        """The executable spec of the step's pipeline.

        A `source` that is a pipeline manifest wins (the off-registry
        reproduce case). A `source` that is provenance only - the paper file
        of a reproduction, which is not a pipeline manifest - does not parse
        as one, so the registry entry is used instead: that is the spec
        `validate_plan` re-checked the sealed plan against. A source that is
        not even YAML is not provenance: the parser error propagates and the
        attempt fails before any launch intent exists.
        """
        if step.script is not None:
            return _script_pipeline(step)
        if step.source:
            try:
                return load_pipeline(step.source)
            except (OSError, ValueError):
                pass
        return self._registry.require_runnable(step.pipeline)
