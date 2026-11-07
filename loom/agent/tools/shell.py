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
"""

from __future__ import annotations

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
from loom.core.sandbox import SandboxPolicy, SandboxStartError
from loom.core.sandbox_container import DockerExecutor

__all__ = ["BashArgs", "ShellTools"]

DEFAULT_TIMEOUT_S = 120
MAX_TIMEOUT_S = 600


def _tail(handle: IO[bytes], limit: int = DEFAULT_TOOL_OUTPUT_CHARS) -> str:
    """Last bytes of one captured stream (the jobs._tail pattern)."""
    handle.seek(0, os.SEEK_END)
    size = handle.tell()
    handle.seek(max(0, size - limit))
    return handle.read().decode("utf-8", "replace").strip()


class BashArgs(ToolArgs):
    command: str
    cwd: str | None = None
    timeout: int = 120
    #: Start the command as a background job (returns job_id; poll read_job).
    background: bool = False


class ShellTools:
    """The bash tool bound to one session workspace."""

    def __init__(
        self,
        *,
        workspace: str | Path,
        policy: SandboxPolicy | None = None,
        session_id: str | None = None,
        jobs: JobRegistry | None = None,
    ) -> None:
        self._workspace = Path(workspace).resolve()
        self._policy = policy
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
                    "read_job)."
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
            return self._run_background(command, timeout_s, cwd)
        if policy.backend == "container":
            return self._run_container(command, timeout_s, cwd, policy)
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
                    ["bash", "-c", command],
                    cwd=str(cwd),
                    stdout=stdout_file,
                    stderr=stderr_file,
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

    def _run_background(self, command: str, timeout_s: int, cwd: Path) -> ToolResult:
        """Start the command as a job; the result carries its job_id (Task 6a)."""
        try:
            job = self._jobs.start(
                session_id=self._session_id,
                command=command,
                cwd=cwd,
                timeout_s=timeout_s,
            )
        except JobLimitError as exc:
            return ToolResult(
                ok=False,
                error=f"bash: {exc}",
                data={"command": command, "cwd": str(cwd), "exit_code": None},
            )
        except OSError as exc:
            return ToolResult(
                ok=False,
                error=f"bash: cannot start the command: {exc}",
                data={"command": command, "cwd": str(cwd), "exit_code": None},
            )
        return ToolResult(
            ok=True,
            output=f"job {job.job_id} started in the background; poll it with read_job",
            summary=f"bash: {command} (background job {job.job_id})",
            data={"job_id": job.job_id, "command": command, "background": True},
        )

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
