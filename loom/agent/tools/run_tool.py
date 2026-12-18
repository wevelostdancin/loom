"""run_tool and env_info: any CLI binary, and the measured environment.

A bioinformatics run needs blast+, samtools, bcftools, fastqc, minimap2, seqkit,
fasterq-dump -- and, more often than any curated list predicts, a tool nobody
thought of: mafft, iqtree2, diamond, prodigal, hmmer, spades. `run_tool` starts
any binary by name with an argv (never a shell line, so an argument stays one
literal argument), cwd inside the session workspace, and timeout/memory/disk
limits. The pilot kept a 14-name allowlist here; it turned every unlisted tool
into a dead end. What bounds the call instead is the same platform sandbox as
`bash`: no network, writes inside the workspace only, and a process group the
timeout can kill.

The binary runs under the same platform sandbox as bash (the shell.py seam:
sandbox-exec/bwrap over the session's read roots and no network, or the docker
backend), so the allowlist is not a way around the shell boundary: an
binary reads no more and reaches no further than `bash -c` would.
The container backend also resolves the binary in the image (never on the host)
and carries the call's memory/disk caps into the container, so the two backends
honour one contract.

The full command line reaches the run journal (the shell.py contract: the call
arguments carry it, and the durable journal renders them as a ``command:`` line).

`env_info` answers "what does this environment actually have": Python package
versions from importlib.metadata and, for the known CLI binaries, its path
and the first line of ``--version``. The agent plans an experiment on measured
capabilities instead of guessing (spec §7.2/§7.3).
"""

from __future__ import annotations

import importlib.metadata
import logging
import os
import platform
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import IO, Any

from pydantic import Field

from loom.agent.jobs import JobLimitError, JobRegistry
from loom.agent.output import DEFAULT_TOOL_OUTPUT_CHARS
from loom.agent.policy import RUN_TOOL_NAME
from loom.agent.tools.base import (
    TOOL_ERROR,
    ToolArgs,
    ToolEffect,
    ToolRegistry,
    ToolResult,
    ToolSpec,
)
from loom.agent.tools.environments import (
    ENVIRONMENT_NOT_FOUND,
    MANAGER_ORDER,
    environment_bin,
    environment_process_env,
    list_environments,
    resolve_env_argument,
)
from loom.agent.tools.shell import resolve_sandbox_mode, sandbox_launch
from loom.core.config import DEFAULT_SANDBOX_PACKAGES
from loom.core.sandbox import SandboxPolicy, SandboxStartError
from loom.core.sandbox_container import DockerExecutor

try:  # POSIX rlimits; Windows has none, where the timeout is the only bound
    import resource as _resource
except ImportError:  # pragma: no cover - Windows only
    _resource = None  # type: ignore[assignment]

__all__ = [
    "BACKGROUND_UNAVAILABLE",
    "DEFAULT_DISK_MB",
    "DEFAULT_MEMORY_MB",
    "DEFAULT_TIMEOUT_S",
    "ENV_INFO_NAME",
    "TOOL_NOT_ALLOWED",
    "TOOL_NOT_FOUND",
    "CliTools",
    "EnvInfoArgs",
    "RunToolArgs",
]

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 120
MAX_TIMEOUT_S = 600
DEFAULT_MEMORY_MB = 4096
MAX_MEMORY_MB = 32_768
DEFAULT_DISK_MB = 1024
MAX_DISK_MB = 65_536

#: How long one ``--version`` probe may take (a broken binary must not stall env_info).
VERSION_TIMEOUT_S = 2.0

#: How much of a version banner env_info keeps. A normal --version line is one
#: short sentence; a program that prints a pathological single line is cut
#: here, and the cut is named in the observation instead of happening silently.
MAX_VERSION_CHARS = 2_000

ENV_INFO_NAME = "env_info"

#: The name is a path, not a binary name: a tool never names its own location.
TOOL_NOT_ALLOWED = "tool_not_allowed"
#: The binary is not installed in this environment.
TOOL_NOT_FOUND = "tool_not_found"
#: Background execution was asked for but the tool has no job registry, the
#: registry is full, or the container backend cannot detach a run yet.
BACKGROUND_UNAVAILABLE = "background_unavailable"
#: Binaries `env_info` probes for its capability report. Not a gate: `run_tool`
#: starts any binary by name, because a curated list only ever tells the agent
#: what it cannot do. This set is what a bioinformatics run typically needs, so
#: the report answers "is mafft here?" without walking all of PATH.
BIO_BINARIES = (
    "bcftools",
    "bedtools",
    "blastn",
    "blastp",
    "bwa",
    "fastp",
    "fastqc",
    "fasterq-dump",
    "featureCounts",
    "hisat2",
    "iqtree2",
    "mafft",
    "makeblastdb",
    "minimap2",
    "multiqc",
    "prodigal",
    "salmon",
    "samtools",
    "seqkit",
    "spades.py",
    "star",
)

#: Distribution names that differ from the import name the sandbox preloads.
_DISTRIBUTIONS = {
    "Bio": "biopython",
    "matplotlib.pyplot": "matplotlib",
    "sklearn": "scikit-learn",
}


def _bounded(value: Any, default: int, low: int, high: int) -> int:
    """One integer argument clamped into [low, high]; a bad value uses the default."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(number, high))


def _tail(handle: IO[bytes], limit: int = DEFAULT_TOOL_OUTPUT_CHARS) -> str:
    """Last bytes of one captured stream (the shell.py pattern)."""
    handle.seek(0, os.SEEK_END)
    size = handle.tell()
    handle.seek(max(0, size - limit))
    return handle.read().decode("utf-8", "replace").strip()


def _kill(process: subprocess.Popen[bytes]) -> None:
    """SIGKILL the command's process group (falls back to the process)."""
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        process.kill()


def _limits_preexec(memory_mb: int, disk_mb: int) -> Callable[[], None] | None:
    """A preexec hook that caps address space and file size before the exec.

    preexec_fn is the only stdlib seam between fork and exec for an arbitrary
    binary; the hook calls setrlimit only (no locks, no allocation), which is
    what keeps the fork safe in the threaded server.
    """
    if _resource is None:  # pragma: no cover - Windows only
        return None
    address_space = memory_mb * 1024 * 1024
    file_size = disk_mb * 1024 * 1024

    def apply() -> None:
        for name, value in (("RLIMIT_AS", address_space), ("RLIMIT_FSIZE", file_size)):
            limit = getattr(_resource, name, None)
            if limit is None:
                continue
            try:
                _resource.setrlimit(limit, (value, value))
            except (ValueError, OSError):  # a hard limit the kernel refuses
                continue

    return apply


def _package_version(name: str) -> str:
    """The installed version of one package, or "missing" when it is absent."""
    try:
        return importlib.metadata.version(_DISTRIBUTIONS.get(name, name))
    except importlib.metadata.PackageNotFoundError:
        return "missing"


def _clip_version(text: str) -> str:
    """One version line, cut explicitly when a banner is pathological."""
    if len(text) <= MAX_VERSION_CHARS:
        return text
    return (
        text[:MAX_VERSION_CHARS]
        + f" [... version banner cut at {MAX_VERSION_CHARS} characters by env_info]"
    )


def _binary_version(path: str, timeout_s: float = VERSION_TIMEOUT_S) -> str | None:
    """The first non-empty line of ``--version``, or None when it does not answer."""
    try:
        completed = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_s,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for line in f"{completed.stdout}\n{completed.stderr}".splitlines():
        text = line.strip()
        if text:
            return _clip_version(text)
    return None


class RunToolArgs(ToolArgs):
    """One CLI invocation: a binary name and its argv."""

    tool: str
    args: list[str] = Field(default_factory=list)
    timeout_s: int = DEFAULT_TIMEOUT_S
    memory_mb: int = DEFAULT_MEMORY_MB
    disk_mb: int = DEFAULT_DISK_MB
    env: str | None = Field(
        default=None,
        description=(
            "Run inside an environment created by ensure_environment (its name, "
            "e.g. env-1a2b3c4d5e6f): its bin/ goes first on PATH. Omit to use the "
            "base environment."
        ),
    )
    background: bool = Field(
        default=False,
        description=(
            "Start the binary as a background job and return a job id instead of "
            "waiting for it. Use it for long alignments, assemblies and annotations: "
            "keep working, then poll read_job(job_id). The session is woken "
            "automatically when the job finishes."
        ),
    )


class EnvInfoArgs(ToolArgs):
    """No arguments: the environment is whatever this session runs with."""


class CliTools:
    """run_tool / env_info bound to one session workspace."""

    def __init__(
        self,
        *,
        workspace: str | Path,
        packages: Sequence[str] | None = None,
        binaries: Sequence[str] | None = None,
        policy: SandboxPolicy | None = None,
        sandbox_mode: str | None = None,
        version_timeout_s: float = VERSION_TIMEOUT_S,
        env_root: str | Path | None = None,
        jobs: JobRegistry | None = None,
        session_id: str | None = None,
    ) -> None:
        self._workspace = Path(workspace).resolve()
        # Background runs share the bash job registry: one read_job surface and
        # one completion hook wake the session for every long computation.
        self._jobs = jobs
        self._session_id = session_id
        # Where ensure_environment puts its environments; None disables the
        # env argument (a bare tool in a test keeps the base environment only).
        self._env_root = Path(env_root).expanduser() if env_root is not None else None
        self._packages = tuple(packages) if packages is not None else DEFAULT_SANDBOX_PACKAGES
        self._binaries = tuple(binaries) if binaries is not None else BIO_BINARIES
        self._policy = policy
        self._sandbox_mode = resolve_sandbox_mode(sandbox_mode)
        self._version_timeout_s = float(version_timeout_s)

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name=RUN_TOOL_NAME,
                description=(
                    "Run any CLI binary (blast+, samtools, bcftools, seqkit, minimap2, "
                    "mafft, iqtree2, fastp, spades, ...) with argv arguments, cwd inside "
                    "the session workspace and timeout/memory/disk limits. Output is "
                    "bounded; the full command is journaled. The binary runs under the "
                    "same platform sandbox as bash (no network, writes inside the "
                    "workspace), so no curated allowlist is needed: call env_info to see "
                    "what is installed. Pass env=<name> (from ensure_environment) to run "
                    "the binary from that environment instead of the base one."
                ),
                effect=ToolEffect.SHELL,
                args_model=RunToolArgs,
                run=self.run_tool,
                parallel_safe=False,
            )
        )
        registry.register(
            ToolSpec(
                name=ENV_INFO_NAME,
                description=(
                    "Report what this environment actually has: Python package versions, "
                    "the known bioinformatics CLI tools with their path and --version, "
                    "the available environment managers (pixi, micromamba, mamba, conda) "
                    "and the environments ensure_environment already built. "
                    "Plan an experiment on measured capabilities, not guesses."
                ),
                effect=ToolEffect.COMPUTE,
                args_model=EnvInfoArgs,
                run=self.env_info,
                parallel_safe=True,
            )
        )

    def run_tool(self, args: Mapping[str, Any]) -> ToolResult:
        """Start one binary; a failure is a result, never a raise."""
        try:
            return self._run_tool(args)
        except Exception as exc:  # the handler never raises (tool contract)
            logger.exception("run_tool: unexpected failure")
            return ToolResult(ok=False, error_code=TOOL_ERROR, error=f"run_tool: {exc}")

    def _run_tool(self, args: Mapping[str, Any]) -> ToolResult:
        name = str(args.get("tool") or "").strip()
        argv = [str(item) for item in (args.get("args") or [])]
        if not name or "/" in name or "\\" in name:
            return ToolResult(
                ok=False,
                error_code=TOOL_NOT_ALLOWED,
                error=(
                    f"run_tool: {name!r} is not a binary name; pass the tool alone "
                    "(e.g. samtools) and its arguments in args"
                ),
                data={"tool": name},
            )
        timeout_s = _bounded(args.get("timeout_s"), DEFAULT_TIMEOUT_S, 1, MAX_TIMEOUT_S)
        memory_mb = _bounded(args.get("memory_mb"), DEFAULT_MEMORY_MB, 64, MAX_MEMORY_MB)
        disk_mb = _bounded(args.get("disk_mb"), DEFAULT_DISK_MB, 1, MAX_DISK_MB)
        command = shlex.join([name, *argv])
        data: dict[str, Any] = {
            "command": command,
            "tool": name,
            "cwd": str(self._workspace),
            "timeout_s": timeout_s,
            "memory_mb": memory_mb,
            "disk_mb": disk_mb,
        }
        env_dir, env_refusal = self._environment(args.get("env"), name)
        if env_refusal is not None:
            return env_refusal
        if env_dir is not None:
            data["env"] = env_dir.name
        if self._policy is not None and self._policy.backend == "container":
            if bool(args.get("background")):
                # The container executor is synchronous and owns its own
                # process lifecycle: detaching would orphan a run the session
                # can never cancel. The honest answer is to run it in the turn.
                return ToolResult(
                    ok=False,
                    error_code=BACKGROUND_UNAVAILABLE,
                    error=(
                        "run_tool: background=true is not supported with the container "
                        "backend yet; run it synchronously"
                    ),
                    data=data,
                )
            if env_dir is not None:
                # A host environment prefix is not mounted into the sandbox
                # image, so running "inside" it would silently use the image's
                # binaries under an environment's name: refuse instead.
                return ToolResult(
                    ok=False,
                    error_code=ENVIRONMENT_NOT_FOUND,
                    error=(
                        f"run_tool: env={env_dir.name!r} is not available in the container "
                        "sandbox; create the environment inside the image or run without env"
                    ),
                    data={"tool": name, "env": env_dir.name},
                )
            # The binary lives in the sandbox image: resolving it here would
            # refuse a tool only the image has and run the host copy of one the
            # image lacks, while bash always uses the image's PATH.
            return self._run_container(
                self._policy, name, command, timeout_s, memory_mb, disk_mb, data
            )
        binary = self._resolve_binary(name, env_dir)
        if binary is None:
            return ToolResult(
                ok=False,
                error_code=TOOL_NOT_FOUND,
                error=(
                    f"run_tool: {name} is not installed in "
                    + (f"environment {env_dir.name}" if env_dir is not None else "this environment")
                    + "; env_info lists what is available"
                ),
                data={"tool": name, **({"env": env_dir.name} if env_dir is not None else {})},
            )
        # The same platform sandbox as bash (shell.py): read roots, no network,
        # a private HOME/TMPDIR. Without a policy (a bare CliTools in a test)
        # the legacy unwrapped launch is kept.
        launch_argv, env, sandboxed, refusal = sandbox_launch(
            [binary, *argv],
            self._policy,
            sandbox_mode=self._sandbox_mode,
            workspace=self._workspace,
            label=RUN_TOOL_NAME,
        )
        if refusal is not None:
            return ToolResult(
                ok=False,
                error=refusal,
                data={**data, "exit_code": None, "timed_out": False, "sandboxed": False},
            )
        if env_dir is not None:
            # The environment's bin/ must win over the base PATH, and the
            # sandbox env (when the wrapper built one) keeps its private
            # HOME/TMPDIR: the two are merged, not replaced.
            env = environment_process_env(env_dir, env)
        data["sandboxed"] = sandboxed
        if bool(args.get("background")):
            return self._run_background(
                name, command, launch_argv, env, timeout_s, memory_mb, disk_mb, data
            )
        started = time.monotonic()
        timed_out = False
        # Streams land in files, never in pipes the parent buffers whole: one
        # huge alignment dump must not be able to exhaust memory (the bash rule).
        with (
            tempfile.TemporaryFile() as stdout_file,
            tempfile.TemporaryFile() as stderr_file,
        ):
            try:
                process = subprocess.Popen(
                    launch_argv,
                    cwd=str(self._workspace),
                    stdout=stdout_file,
                    stderr=stderr_file,
                    env=env,
                    start_new_session=True,
                    preexec_fn=_limits_preexec(memory_mb, disk_mb),
                )
            except OSError as exc:
                return ToolResult(
                    ok=False,
                    error_code=TOOL_ERROR,
                    error=f"run_tool: cannot start {name}: {exc}",
                    data=data,
                )
            try:
                process.communicate(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill(process)
                process.communicate()
            stdout = _tail(stdout_file)
            stderr = _tail(stderr_file)
        elapsed = time.monotonic() - started
        code = process.returncode
        data["exit_code"] = code
        data["timed_out"] = timed_out
        text = stdout
        if stderr:
            text = f"{text}\n[stderr]\n{stderr}".strip()
        if timed_out:
            return ToolResult(
                ok=False,
                summary=f"run_tool: {command} (timed out after {timeout_s}s)",
                error=(
                    f"run_tool: timed out after {timeout_s}s; the process group was killed\n{text}"
                ).rstrip(),
                data=data,
            )
        if code != 0:
            return ToolResult(
                ok=False,
                output=text,
                summary=f"run_tool: {command} (exit {code}, {elapsed:.1f}s)",
                error=f"run_tool: exit code {code}\n{text}".rstrip(),
                data=data,
            )
        return ToolResult(
            ok=True,
            output=text,
            summary=f"run_tool: {command} (exit 0, {elapsed:.1f}s)",
            data=data,
        )

    def _environment(self, raw: object, tool: str) -> tuple[Path | None, ToolResult | None]:
        """The environment directory an invocation names, or a refusal result."""
        env_dir, error = resolve_env_argument(self._env_root, raw)
        if error is not None:
            return None, ToolResult(
                ok=False,
                error_code=ENVIRONMENT_NOT_FOUND,
                error=f"run_tool: {error}",
                data={"tool": tool, "env": str(raw or "")},
            )
        return env_dir, None

    @staticmethod
    def _resolve_binary(name: str, env_dir: Path | None) -> str | None:
        """The executable path, resolved inside the environment when one is named."""
        if env_dir is None:
            return shutil.which(name)
        return shutil.which(name, path=str(environment_bin(env_dir)))

    def _run_container(
        self,
        policy: SandboxPolicy,
        name: str,
        command: str,
        timeout_s: int,
        memory_mb: int,
        disk_mb: int,
        data: dict[str, Any],
    ) -> ToolResult:
        """Run the invocation inside the docker sandbox (the bash backend contract).

        The argv is shell-quoted by :func:`shlex.join` before it reaches the
        container's `bash -c`, so an argument stays one literal argument; the
        container itself carries the boundary (--network none, the workspace
        mount, read-only roots). The binary is whatever the image has: it is
        never resolved on this host, exactly like `bash`.

        The call's own caps reach the container too: `memory_mb` through the
        policy the executor reads (`docker run --memory`), `disk_mb` as
        RLIMIT_FSIZE in the container's bash -- the same limit the host path
        sets, and the only file cap `run_command` can carry. A missing docker is
        a failure, never a host fallback -- the same rule as `bash`.
        """
        started = time.monotonic()
        payload = {**data, "sandboxed": True}
        # bash counts ulimit -f in 1024-byte blocks; a refused ulimit must fail
        # the run instead of executing the tool unbounded.
        docker_command = (
            f"ulimit -f {disk_mb * 1024} || "
            f"{{ echo 'run_tool: cannot apply disk_mb={disk_mb}' >&2; exit 1; }}; "
            f"exec {command}"
        )
        try:
            response = DockerExecutor(replace(policy, memory_mb=memory_mb)).run_command(
                docker_command, timeout_s=timeout_s, cwd=self._workspace
            )
        except SandboxStartError as exc:
            return ToolResult(
                ok=False,
                error=f"run_tool: {exc}",
                data={**payload, "exit_code": None, "timed_out": False},
            )
        elapsed = time.monotonic() - started
        payload["exit_code"] = response.exit_code
        payload["timed_out"] = response.timed_out
        text = response.output
        if response.timed_out:
            return ToolResult(
                ok=False,
                summary=f"run_tool: {command} (timed out after {timeout_s}s)",
                error=(
                    f"run_tool: timed out after {timeout_s}s; the container was killed\n{text}"
                ).rstrip(),
                data=payload,
            )
        if response.exit_code != 0:
            error_code = None
            error = f"run_tool: exit code {response.exit_code}\n{text}".rstrip()
            if response.exit_code == 127:
                # bash's "command not found": the image, not the host, is the
                # environment, so say so instead of leaving a bare 127.
                error_code = TOOL_NOT_FOUND
                error = (
                    f"run_tool: {name} is not installed in the sandbox image "
                    f"(LOOM_SANDBOX_IMAGE); the image's PATH decides\n{text}"
                ).rstrip()
            return ToolResult(
                ok=False,
                output=text,
                summary=f"run_tool: {command} (exit {response.exit_code}, {elapsed:.1f}s)",
                error=error,
                data=payload,
                error_code=error_code,
            )
        return ToolResult(
            ok=True,
            output=text,
            summary=f"run_tool: {command} (exit 0, {elapsed:.1f}s)",
            data=payload,
        )

    def _run_background(
        self,
        name: str,
        command: str,
        launch_argv: list[str],
        env: dict[str, str] | None,
        timeout_s: int,
        memory_mb: int,
        disk_mb: int,
        data: dict[str, Any],
    ) -> ToolResult:
        """Start one binary as a background job; the wake turn reads its result.

        The job registry owns the process group, the timeout kill and the
        completion hook, exactly as it does for bash: a long alignment must not
        hold the agent turn hostage.
        """
        jobs = self._jobs
        if jobs is None:
            return ToolResult(
                ok=False,
                error_code=BACKGROUND_UNAVAILABLE,
                error=(
                    "run_tool: background execution needs a job registry; retry without background"
                ),
                data=data,
            )
        try:
            job = jobs.start(
                session_id=self._session_id,
                command=command,
                cwd=self._workspace,
                timeout_s=timeout_s,
                argv=launch_argv,
                env=env,
                preexec_fn=_limits_preexec(memory_mb, disk_mb),
            )
        except JobLimitError as exc:
            return ToolResult(
                ok=False,
                error_code=BACKGROUND_UNAVAILABLE,
                error=f"run_tool: cannot start a background job: {exc}",
                data=data,
            )
        except OSError as exc:
            return ToolResult(
                ok=False,
                error_code=TOOL_ERROR,
                error=f"run_tool: cannot start {name}: {exc}",
                data=data,
            )
        summary = f"run_tool: {command} (background job {job.job_id})"
        return ToolResult(
            ok=True,
            output=f"job {job.job_id} started in the background; poll it with read_job",
            summary=summary,
            data={**data, "background": True, "job_id": job.job_id},
        )

    def env_info(self, args: Mapping[str, Any]) -> ToolResult:
        """Measured package and CLI versions; a failure is a result, never a raise."""
        try:
            packages = {name: _package_version(name) for name in self._packages}
            tools: dict[str, dict[str, Any]] = {}
            for name in self._binaries:
                path = shutil.which(name)
                tools[name] = {
                    "path": path,
                    "version": (
                        _binary_version(path, self._version_timeout_s) if path is not None else None
                    ),
                }
            environments = list_environments(self._env_root) if self._env_root is not None else []
            managers = {name: shutil.which(name) for name in MANAGER_ORDER}
            # A --version probe is a subprocess with its own timeout. Without an
            # environment root the agent cannot build an environment anyway, so
            # report the path only instead of spending up to four timeouts.
            managers_info = {
                name: {
                    "path": path,
                    "version": (
                        _binary_version(path, self._version_timeout_s)
                        if path is not None and self._env_root is not None
                        else None
                    ),
                }
                for name, path in managers.items()
            }
        except Exception as exc:  # the handler never raises (tool contract)
            logger.exception("env_info: unexpected failure")
            return ToolResult(ok=False, error_code=TOOL_ERROR, error=f"env_info: {exc}")
        lines = [f"python {platform.python_version()}", "packages:"]
        lines.extend(f"  {name} {version}" for name, version in packages.items())
        lines.append("tools:")
        for name, info in tools.items():
            version = info["version"] or "missing"
            lines.append(f"  {name} {version}" + (f" ({info['path']})" if info["path"] else ""))
        lines.append("environment managers:")
        for name, info in managers_info.items():
            lines.append(f"  {name} {info['version'] or info['path'] or 'missing'}")
        if environments:
            # What ensure_environment already built: asking for the same
            # packages twice costs a conda solve and a second copy on disk.
            lines.append("environments (pass env=<name> to run_tool or bash):")
            for item in environments:
                label = f" ({item['label']})" if item.get("label") else ""
                packages_text = ", ".join(item["packages"]) or "no packages recorded"
                lines.append(f"  {item['name']}{label}: {packages_text} [{item['prefix']}]")
        installed = sum(1 for info in tools.values() if info["path"] is not None)
        present = sum(1 for version in packages.values() if version != "missing")
        return ToolResult(
            ok=True,
            output="\n".join(lines),
            summary=(
                f"env_info: {installed}/{len(tools)} tools, "
                f"{present}/{len(packages)} packages installed"
            ),
            data={
                "python": platform.python_version(),
                "packages": packages,
                "tools": tools,
                "environments": environments,
                "managers": managers_info,
            },
        )
