"""The bash tool: one command in the session workspace, journaled and bounded.

The contract is deliberately narrow (spec §3.2): the command runs as
`bash -c <command>` with no other shell wrapping, cwd stays inside the session
workspace, a timeout kills the whole process group (the SandboxedPython
approach), and every executed command returns its full command line in the
summary so the run journal and the RO-Crate env/log record it.

Whether the tool may run at all is the policy's call (LOOM_AGENT_SHELL).

With the container backend (LOOM_SANDBOX_BACKEND=container) the command runs
in a locked-down docker container instead of the host shell, and an
unavailable docker is a hard error — never a silent host fallback.

With a SandboxPolicy (the server always supplies one) the host command is
wrapped by sandbox-exec/bwrap, controlled by LOOM_SHELL_SANDBOX: "auto" (the
default) wraps when the host supports it and otherwise leaves the effect
policy as the only gate, "require" fails closed, "off" never wraps. A wrapped
command gets a private HOME and TMPDIR inside the session workspace.

The same seam wraps every host process the agent starts: `run_tool` (see
:mod:`loom.agent.tools.run_tool`) calls :func:`sandbox_launch` with its own
argv, so an allowlisted binary cannot read more or reach further than bash.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import IO, Any

from loom.agent.jobs import JobLimitError, JobRegistry
from loom.agent.output import DEFAULT_TOOL_OUTPUT_CHARS
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.agent.tools.environments import environment_process_env, resolve_env_argument
from loom.core.sandbox import (
    SandboxPolicy,
    SandboxStartError,
    sandbox_available,
    sandboxed_command,
)
from loom.core.sandbox import sandbox_env as _core_sandbox_env
from loom.core.sandbox_container import DockerExecutor

__all__ = [
    "SHELL_SANDBOX_ENV",
    "SHELL_SANDBOX_MODES",
    "BashArgs",
    "ShellTools",
    "resolve_sandbox_mode",
    "sandbox_env",
    "sandbox_launch",
]

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 120
MAX_TIMEOUT_S = 600

#: Platform-sandbox mode for bash (spec §3.2, README security model):
#: "auto" wraps the command when sandbox-exec/bwrap works and otherwise runs
#: under the effect policy alone (with a warning); "require" fails closed when
#: no wrapper is available; "off" never wraps. The mode only applies when a
#: SandboxPolicy was supplied: a bare ShellTools keeps the legacy behaviour.
SHELL_SANDBOX_ENV = "LOOM_SHELL_SANDBOX"
SHELL_SANDBOX_MODES = ("auto", "require", "off")


def _tail(handle: IO[bytes], limit: int = DEFAULT_TOOL_OUTPUT_CHARS) -> str:
    """Last bytes of one captured stream (the jobs._tail pattern)."""
    handle.seek(0, os.SEEK_END)
    size = handle.tell()
    handle.seek(max(0, size - limit))
    return handle.read().decode("utf-8", "replace").strip()


def resolve_sandbox_mode(raw: str | None = None) -> str:
    """The validated LOOM_SHELL_SANDBOX mode: an explicit value, else the env, else "auto"."""
    mode = (raw or os.environ.get(SHELL_SANDBOX_ENV, "") or "auto").strip().lower()
    if mode not in SHELL_SANDBOX_MODES:
        raise ValueError(
            f"{SHELL_SANDBOX_ENV} must be one of {'/'.join(SHELL_SANDBOX_MODES)}, got {mode!r}"
        )
    return mode


def sandbox_env(workspace: Path) -> dict[str, str]:
    """Environment of a sandboxed command: private HOME and temp inside the workspace.

    The allowlist lives in :mod:`loom.core.sandbox` so bash and run_tool share
    one definition (S1: no server secrets in the agent's environment).
    """
    tmp = workspace / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    return _core_sandbox_env(workspace)


def sandbox_launch(
    argv: list[str],
    policy: SandboxPolicy | None,
    *,
    sandbox_mode: str,
    workspace: Path,
    label: str = "bash",
) -> tuple[list[str], dict[str, str] | None, bool, str | None]:
    """The argv/env of one host process, wrapped when the platform sandbox works.

    Returns (argv, env, sandboxed, refusal). A refusal is an actionable error
    the caller returns as a failed ToolResult. No policy (a bare tool in a
    test) or mode "off" keeps the legacy unwrapped behaviour; "auto" falls back
    to the effect policy with a warning when the host has no wrapper, and
    "require" fails closed. Every host process the agent starts goes through
    here, so `bash` and `run_tool` share one boundary.
    """
    if policy is None or sandbox_mode == "off":
        return argv, sandbox_env(workspace), False, None
    wrapped = sandboxed_command(argv, policy)
    if wrapped is not None and sandbox_available(policy):
        return wrapped, sandbox_env(workspace), True, None
    if sandbox_mode == "require":
        return (
            argv,
            None,
            False,
            (
                f"{label}: no platform sandbox (sandbox-exec/bwrap) is available; refusing to run "
                "outside it. Install bubblewrap, or set LOOM_SHELL_SANDBOX=auto to accept the "
                "effect policy as the only gate."
            ),
        )
    logger.warning("%s: platform sandbox unavailable; the effect policy is the only gate", label)
    return argv, sandbox_env(workspace), False, None


class BashArgs(ToolArgs):
    command: str
    cwd: str | None = None
    timeout: int = 120
    #: Start the command as a background job (returns job_id; poll read_job).
    background: bool = False
    #: Run inside an environment created by ensure_environment (its name): the
    #: environment's bin/ goes first on PATH.
    env: str | None = None


class ShellTools:
    """The bash tool bound to one session workspace."""

    def __init__(
        self,
        *,
        workspace: str | Path,
        policy: SandboxPolicy | None = None,
        session_id: str | None = None,
        jobs: JobRegistry | None = None,
        sandbox_mode: str | None = None,
        env_root: str | Path | None = None,
    ) -> None:
        self._workspace = Path(workspace).resolve()
        # Where ensure_environment puts its environments; None disables the
        # env argument (a bare tool in a test keeps the base environment only).
        self._env_root = Path(env_root).expanduser() if env_root is not None else None
        self._policy = policy
        self._sandbox_mode = resolve_sandbox_mode(sandbox_mode)
        self._session_id = session_id
        self._jobs = jobs if jobs is not None else JobRegistry()

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="bash",
                description=(
                    "Run one bash command inside the session workspace (bash -c). Output is "
                    "bounded by the tool budget and a timeout kills the command's process "
                    "group. Every command is recorded in the run journal. Set background=true "
                    "to start a long command as a job instead (returns job_id; poll it with "
                    "read_job). Pass env=<name> (from ensure_environment) to run the command "
                    "with that environment's bin/ first on PATH, e.g. its python or samtools."
                ),
                effect=ToolEffect.SHELL,
                args_model=BashArgs,
                run=self.run,
                parallel_safe=False,
            )
        )

    def run(self, args: Mapping[str, Any]) -> ToolResult:
        command = str(args.get("command") or "").strip()
        if not command:
            return ToolResult(ok=False, error="bash: command is required")
        timeout_s = max(1, min(int(args.get("timeout") or DEFAULT_TIMEOUT_S), MAX_TIMEOUT_S))
        try:
            cwd = self._cwd(args.get("cwd"))
        except ValueError as exc:
            return ToolResult(ok=False, error=f"bash: {exc}")
        env_dir, env_error = resolve_env_argument(self._env_root, args.get("env"))
        if env_error is not None:
            return ToolResult(
                ok=False,
                error=f"bash: {env_error}",
                data={
                    "command": command,
                    "env": str(args.get("env") or ""),
                    "exit_code": None,
                },
            )
        policy = self._policy or SandboxPolicy(workspace=self._workspace)
        if bool(args.get("background")):
            if policy.backend == "container":
                # ponytail: the container executor is synchronous; a background
                # container job needs its own handle tracking (Task 10).
                return ToolResult(
                    ok=False,
                    error="bash: background=true is not supported with the container backend yet",
                    data={"command": command, "cwd": str(cwd), "exit_code": None},
                )
            return self._run_background(command, timeout_s, cwd, policy, env_dir)
        if policy.backend == "container":
            if env_dir is not None:
                # The host environment prefix is not mounted into the image: an
                # env=... command would silently use the image's binaries.
                return ToolResult(
                    ok=False,
                    error=(
                        f"bash: env={env_dir.name!r} is not available in the container "
                        "sandbox; create the environment inside the image or run without env"
                    ),
                    data={"command": command, "env": env_dir.name, "exit_code": None},
                )
            return self._run_container(command, timeout_s, cwd, policy)
        argv, env, sandboxed, refusal = self._launch(command, env_dir)
        if refusal is not None:
            return ToolResult(
                ok=False,
                error=refusal,
                data={
                    "command": command,
                    "cwd": str(cwd),
                    "exit_code": None,
                    "timed_out": False,
                    "sandboxed": False,
                },
            )
        started = time.monotonic()
        timed_out = False
        # The streams land in files, never in pipes the parent buffers whole:
        # one huge dump must not be able to exhaust memory (the jobs pattern).
        with (
            tempfile.TemporaryFile() as stdout_file,
            tempfile.TemporaryFile() as stderr_file,
        ):
            try:
                process = subprocess.Popen(
                    argv,
                    cwd=str(cwd),
                    stdout=stdout_file,
                    stderr=stderr_file,
                    env=env,
                    start_new_session=True,
                )
            except OSError as exc:
                return ToolResult(ok=False, error=f"bash: cannot start the command: {exc}")
            try:
                process.communicate(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                timed_out = True
                self._kill(process)
                process.communicate()
            stdout = _tail(stdout_file)
            stderr = _tail(stderr_file)
        elapsed = time.monotonic() - started
        code = process.returncode
        text = (stdout or "").strip()
        if (stderr or "").strip():
            text = f"{text}\n[stderr]\n{stderr.strip()}".strip()
        data = {
            "command": command,
            "cwd": str(cwd),
            "exit_code": code,
            "timed_out": timed_out,
            "sandboxed": sandboxed,
        }
        if timed_out:
            return ToolResult(
                ok=False,
                summary=f"bash: {command} (timed out after {timeout_s}s)",
                error=f"bash: timed out after {timeout_s}s; the process group was killed\n{text}".rstrip(),
                data=data,
            )
        if code != 0:
            return ToolResult(
                ok=False,
                output=text,
                summary=f"bash: {command} (exit {code}, {elapsed:.1f}s)",
                error=f"bash: exit code {code}\n{text}".rstrip(),
                data=data,
            )
        return ToolResult(
            ok=True,
            output=text,
            summary=f"bash: {command} (exit 0, {elapsed:.1f}s)",
            data=data,
        )

    def _run_background(
        self,
        command: str,
        timeout_s: int,
        cwd: Path,
        policy: SandboxPolicy,
        env_dir: Path | None = None,
    ) -> ToolResult:
        """Start the command as a job; the result carries its job_id (Task 6a)."""
        argv, env, sandboxed, refusal = self._launch(command, env_dir)
        if refusal is not None:
            return ToolResult(
                ok=False,
                error=refusal,
                data={"command": command, "cwd": str(cwd), "exit_code": None, "sandboxed": False},
            )
        try:
            job = self._jobs.start(
                session_id=self._session_id,
                command=command,
                cwd=cwd,
                timeout_s=timeout_s,
                argv=argv,
                env=env,
            )
        except JobLimitError as exc:
            return ToolResult(
                ok=False,
                error=f"bash: {exc}",
                data={
                    "command": command,
                    "cwd": str(cwd),
                    "exit_code": None,
                    "sandboxed": sandboxed,
                },
            )
        except OSError as exc:
            return ToolResult(
                ok=False,
                error=f"bash: cannot start the command: {exc}",
                data={
                    "command": command,
                    "cwd": str(cwd),
                    "exit_code": None,
                    "sandboxed": sandboxed,
                },
            )
        return ToolResult(
            ok=True,
            output=f"job {job.job_id} started in the background; poll it with read_job",
            summary=f"bash: {command} (background job {job.job_id})",
            data={
                "job_id": job.job_id,
                "command": command,
                "background": True,
                "sandboxed": sandboxed,
            },
        )

    def _launch(
        self, command: str, env_dir: Path | None = None
    ) -> tuple[list[str], dict[str, str] | None, bool, str | None]:
        """The argv/env of one command, wrapped when the platform sandbox works.

        A bare ShellTools (no SandboxPolicy) keeps the legacy unwrapped
        behaviour so direct callers and tests are unchanged; the server always
        passes a policy. See :func:`sandbox_launch`. When env_dir is given its
        bin/ is put first on PATH (the sandbox env, when one was built, is
        merged rather than replaced).
        """
        argv, env, sandboxed, refusal = sandbox_launch(
            ["bash", "-c", command],
            self._policy,
            sandbox_mode=self._sandbox_mode,
            workspace=self._workspace,
        )
        if refusal is None and env_dir is not None:
            env = environment_process_env(env_dir, env)
        return argv, env, sandboxed, refusal

    def _run_container(
        self, command: str, timeout_s: int, cwd: Path, policy: SandboxPolicy
    ) -> ToolResult:
        """Run the command in the docker sandbox; fail closed without docker."""
        started = time.monotonic()
        try:
            response = DockerExecutor(policy).run_command(command, timeout_s=timeout_s, cwd=cwd)
        except SandboxStartError as exc:
            return ToolResult(
                ok=False,
                error=f"bash: {exc}",
                data={"command": command, "cwd": str(cwd), "exit_code": None, "timed_out": False},
            )
        elapsed = time.monotonic() - started
        text = response.output
        data = {
            "command": command,
            "cwd": str(cwd),
            "exit_code": response.exit_code,
            "timed_out": response.timed_out,
        }
        if response.timed_out:
            return ToolResult(
                ok=False,
                summary=f"bash: {command} (timed out after {timeout_s}s)",
                error=f"bash: timed out after {timeout_s}s; the container was killed\n{text}".rstrip(),
                data=data,
            )
        if response.exit_code != 0:
            return ToolResult(
                ok=False,
                output=text,
                summary=f"bash: {command} (exit {response.exit_code}, {elapsed:.1f}s)",
                error=f"bash: exit code {response.exit_code}\n{text}".rstrip(),
                data=data,
            )
        return ToolResult(
            ok=True,
            output=text,
            summary=f"bash: {command} (exit 0, {elapsed:.1f}s)",
            data=data,
        )

    def _cwd(self, raw: Any) -> Path:
        """Resolve a requested cwd, refusing anything outside the workspace."""
        if raw is None or not str(raw).strip():
            return self._workspace
        candidate = Path(str(raw))
        target = (
            (self._workspace / candidate).resolve()
            if not candidate.is_absolute()
            else candidate.resolve()
        )
        if target != self._workspace and self._workspace not in target.parents:
            raise ValueError(f"cwd must stay inside the session workspace: {raw}")
        if not target.is_dir():
            raise ValueError(f"cwd does not exist: {raw}")
        return target

    @staticmethod
    def _kill(process: subprocess.Popen[bytes]) -> None:
        """SIGKILL the command's process group (falls back to the process)."""
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            process.kill()
