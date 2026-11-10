"""Container sandbox backend: agent code inside a locked-down docker run.

Switched on by SandboxPolicy.backend == "container" (env LOOM_SANDBOX_BACKEND,
default "process" — the existing sandbox.py worker); the image comes from
LOOM_SANDBOX_IMAGE (default "python:3.12-slim").

One container hosts the same sandbox_worker.py protocol as the process backend
(persistent REPL namespace, plot capture, the in-container audit hook), so the
run_python contract is identical. The docker run is locked down: --rm,
--network none, memory/CPU caps, the session workspace mounted at /workspace
(and at its host path so absolute paths and the tool-bridge channel resolve to
the same files on both sides), configured read roots mounted read-only, and the
host uid/gid so artifacts are not root-owned. A timeout kills the container
(docker kill + docker rm -f) and the next call starts a fresh one.

Docker being unavailable is SANDBOX_UNAVAILABLE — a hard error. There is no
silent fallback to the process backend: that would be an isolation hole.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import IO

from loom.core.sandbox import SandboxPolicy, SandboxResponse, SandboxStartError

__all__ = ["DEFAULT_IMAGE", "DockerExecutor"]

DEFAULT_IMAGE = "python:3.12-slim"

#: CPU quota for the container (docker run --cpus).
# ponytail: fixed 1.0; a LOOM_SANDBOX_CPUS knob if a workload ever needs more.
DEFAULT_CPUS = "1.0"

_DOCKER = "docker"
_IMAGE_ENV = "LOOM_SANDBOX_IMAGE"
_CONFIG_NAME = ".loom-sandbox.json"
_WORKER_NAME = ".loom-sandbox-worker.py"
#: The first start may have to pull the image before the worker answers.
_START_TIMEOUT_S = 300.0


def _unavailable(detail: str) -> SandboxStartError:
    """Fail-closed error for an unusable container backend."""
    return SandboxStartError(
        f"SANDBOX_UNAVAILABLE: {detail} — the container sandbox fails closed; "
        "install docker or set LOOM_SANDBOX_BACKEND=process explicitly"
    )


def _combined(stdout: str | None, stderr: str | None) -> str:
    """Merge a command's streams the way the bash tool formats them."""
    text = (stdout or "").strip()
    if (stderr or "").strip():
        text = f"{text}\n[stderr]\n{(stderr or '').strip()}".strip()
    return text


#: Bounded tail of one captured stream; matches the bash tool's output budget.
_OUTPUT_TAIL_CHARS = 12_000


def _tail(handle: IO[bytes], limit: int = _OUTPUT_TAIL_CHARS) -> str:
    """Last bytes of one captured stream (the jobs._tail pattern)."""
    handle.seek(0, os.SEEK_END)
    size = handle.tell()
    handle.seek(max(0, size - limit))
    return handle.read().decode("utf-8", "replace").strip()


class DockerExecutor:
    """Run agent code/commands in a locked-down docker container."""

    def __init__(self, policy: SandboxPolicy, *, image: str | None = None) -> None:
        self.policy = policy
        self.image = image or os.environ.get(_IMAGE_ENV) or DEFAULT_IMAGE
        self.workspace = Path(
            policy.workspace
            if policy.workspace is not None
            else tempfile.mkdtemp(prefix="loom-sandbox-")
        ).resolve(strict=False)
        self.workspace.mkdir(parents=True, exist_ok=True)
        self._name = ""
        self._process: subprocess.Popen[str] | None = None
        self._reader: threading.Thread | None = None
        self._stderr: IO[bytes] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()

    # -- docker command -------------------------------------------------------

    def docker_run(
        self, inner: Sequence[str], *, name: str, workdir: str = "/workspace"
    ) -> list[str]:
        """Build the locked-down docker run command for one container."""
        workspace = str(self.workspace)
        argv = [
            _DOCKER,
            "run",
            "--rm",
            "-i",
            "--name",
            name,
            "--network",
            "none",
            "--memory",
            f"{self.policy.memory_mb}m",
            "--cpus",
            DEFAULT_CPUS,
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--env",
            "HOME=/workspace",
            "--env",
            "TMPDIR=/workspace/tmp",
            "--env",
            "MPLCONFIGDIR=/workspace/.mpl",
            "--env",
            "MPLBACKEND=Agg",
            "--env",
            "LANG=C.UTF-8",
            # The container IS the OS boundary, so the worker may load native
            # libraries and start processes (scanpy/pydeseq2/umap need ctypes
            # and multiprocessing). The file and network rules stay: the run is
            # --network none and only the workspace is writable.
            *(["--env", "LOOM_SANDBOX_NATIVE_EXTENSIONS=1"] if self.policy.native_isolated else []),
            "-v",
            f"{workspace}:/workspace",
            # The host path too: in-code absolute paths (data references, the
            # tool-bridge channel) must resolve to the same files on both sides.
            "-v",
            f"{workspace}:{workspace}",
            "-w",
            workdir,
        ]
        for root in self.policy.read_roots:
            resolved = Path(root).resolve(strict=False)
            if resolved == Path("/") or not resolved.exists():
                # Never shadow the image root; docker creates missing sources.
                continue
            argv += ["-v", f"{resolved}:{resolved}:ro"]
        return [*argv, self.image, *inner]

    # -- lifecycle ------------------------------------------------------------

    def _ensure_docker(self) -> None:
        if shutil.which(_DOCKER) is None:
            raise _unavailable(f"{_DOCKER!r} is not on PATH")

    def _start(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return
        self.close()
        self._ensure_docker()
        (self.workspace / "tmp").mkdir(parents=True, exist_ok=True)
        (self.workspace / ".mpl").mkdir(parents=True, exist_ok=True)
        config_path = self.workspace / _CONFIG_NAME
        worker_path = self.workspace / _WORKER_NAME
        config_path.write_text(
            json.dumps(
                {
                    # stdin/stdout of docker run -i are the protocol channel.
                    "command_fd": 0,
                    "response_fd": 1,
                    "workspace": str(self.workspace),
                    "read_roots": [
                        str(Path(item).resolve(strict=False)) for item in self.policy.read_roots
                    ]
                    + [str(self.workspace)],
                    "write_roots": [str(self.workspace)],
                    "memory_mb": self.policy.memory_mb,
                    "file_size_mb": self.policy.file_size_mb,
                    "packages": list(self.policy.packages),
                }
            ),
            encoding="utf-8",
        )
        # The image carries no loom: the worker ships through the mounted
        # workspace, which is the one path this command already needs visible.
        worker_path.write_text(
            Path(__file__).with_name("sandbox_worker.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        self._name = f"loom-sbx-{uuid.uuid4().hex[:12]}"
        argv = self.docker_run(
            ["python3", "-I", f"/workspace/{_WORKER_NAME}", f"/workspace/{_CONFIG_NAME}"],
            name=self._name,
        )
        # Managed explicitly: closed in close(), its lifetime spans calls.
        self._stderr = tempfile.TemporaryFile()  # noqa: SIM115
        try:
            self._process = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self._stderr,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            self.close()
            raise _unavailable(f"cannot start docker: {exc}") from exc
        stream = self._process.stdout
        assert stream is not None
        self._reader = threading.Thread(target=self._read_loop, args=(stream,), daemon=True)
        self._reader.start()
        try:
            ready = self._read_line(timeout_s=_START_TIMEOUT_S)
        except TimeoutError:
            self._kill(self._name)
            self.close()
            raise _unavailable("the container did not become ready in time") from None
        if ready is None:
            code = self._process.poll()
            detail = self._stderr_text()
            self.close()
            raise _unavailable(f"docker run failed (exit {code}): {detail}".rstrip())
        self._await_preload()
        # The worker has consumed its config; do not leave it behind.
        with contextlib.suppress(OSError):
            config_path.unlink(missing_ok=True)
            worker_path.unlink(missing_ok=True)

    def _await_preload(self) -> None:
        """Wait for the research stack the worker imports after the handshake.

        Same contract as the process backend: the worker answers ready before
        the preload, and the preload gets its own budget so a cold image (or a
        slow import) is not mistaken for an unstartable container. No command is
        read before it finishes, so user code cannot run ahead of it.
        """
        try:
            raw = self._read_line(timeout_s=_START_TIMEOUT_S)
        except TimeoutError:
            self._kill(self._name)
            self.close()
            raise _unavailable("the container worker did not finish preloading in time") from None
        if raw is None:
            detail = self._stderr_text()
            self.close()
            raise _unavailable(f"the container worker exited during the preload: {detail}".rstrip())
        try:
            message = json.loads(raw)
        except json.JSONDecodeError:
            message = None
        if not isinstance(message, dict) or not message.get("preloaded"):
            self.close()
            raise _unavailable("the container worker sent an unexpected message before the preload")

    def _read_loop(self, stream: IO[str]) -> None:
        try:
            for line in stream:
                self._lines.put(line.rstrip("\n"))
        except (OSError, ValueError):
            pass
        finally:
            self._lines.put(None)

    def _read_line(self, timeout_s: float) -> str | None:
        try:
            return self._lines.get(timeout=timeout_s)
        except queue.Empty as exc:
            raise TimeoutError("sandbox response timed out") from exc

    def _stderr_text(self) -> str:
        if self._stderr is None:
            return ""
        with contextlib.suppress(OSError, ValueError):
            self._stderr.seek(0)
            return self._stderr.read(2000).decode("utf-8", "replace").strip()
        return ""

    def _kill(self, name: str) -> None:
        """Kill and remove a container (timeout path: docker kill + rm -f)."""
        for argv in ([_DOCKER, "kill", name], [_DOCKER, "rm", "-f", name]):
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    argv,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )

    def close(self) -> None:
        process = self._process
        self._process = None
        if process is not None:
            with contextlib.suppress(OSError, ValueError):
                stdin = process.stdin
                if stdin is not None:
                    stdin.write('{"shutdown": true}\n')
                    stdin.flush()
                    stdin.close()
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._kill(self._name)
                with contextlib.suppress(subprocess.SubprocessError):
                    process.wait(timeout=5.0)
            with contextlib.suppress(OSError, ValueError):
                if process.stdout is not None:
                    process.stdout.close()
        if self._reader is not None:
            self._reader.join(timeout=1.0)
            self._reader = None
        if self._stderr is not None:
            self._stderr.close()
            self._stderr = None
        self._lines = queue.Queue()
        for name in (_CONFIG_NAME, _WORKER_NAME):
            with contextlib.suppress(OSError):
                (self.workspace / name).unlink(missing_ok=True)

    def __del__(self) -> None:  # pragma: no cover - defensive finalizer
        with contextlib.suppress(Exception):
            self.close()

    # -- execution ------------------------------------------------------------

    def run(self, code: str, timeout_s: float = 600) -> SandboxResponse:
        """Execute Python in the persistent container worker.

        Same contract as SandboxedPython.run.
        """
        if not self.policy.enabled:
            raise SandboxStartError("sandbox is disabled")
        self._start()
        assert self._process is not None
        stdin = self._process.stdin
        assert stdin is not None
        try:
            stdin.write(json.dumps({"code": code}) + "\n")
            stdin.flush()
        except (OSError, ValueError) as exc:
            self.close()
            return SandboxResponse(
                output=f"Error: sandbox worker is unavailable: {exc}", exit_code=1
            )
        try:
            raw = self._read_line(timeout_s)
        except TimeoutError:
            self._kill(self._name)
            self.close()
            return SandboxResponse(
                output=(
                    f"ERROR: Code execution timed out after {timeout_s} seconds. "
                    "Please try with simpler inputs or break your task into smaller steps."
                ),
                exit_code=1,
                timed_out=True,
            )
        if raw is None:
            self.close()
            return SandboxResponse(
                output="Error: sandbox worker exited unexpectedly (the code may have called os._exit)",
                exit_code=1,
            )
        try:
            message = json.loads(raw)
        except json.JSONDecodeError:
            return SandboxResponse(
                output=f"Error: invalid sandbox response: {raw[:500]!r}", exit_code=1
            )
        return SandboxResponse(
            output=str(message.get("output") or ""),
            plots=[str(item) for item in message.get("plots") or []],
            exit_code=int(message.get("exit_code") or 0),
        )

    def run_command(
        self, command: str, timeout_s: float = 120, *, cwd: Path | None = None
    ) -> SandboxResponse:
        """Run one bash command in a fresh container (the bash tool's executor)."""
        if not self.policy.enabled:
            raise SandboxStartError("sandbox is disabled")
        self._ensure_docker()
        name = f"loom-sbx-{uuid.uuid4().hex[:12]}"
        argv = self.docker_run(
            ["bash", "-c", command],
            name=name,
            workdir=str(cwd) if cwd is not None else "/workspace",
        )
        # The streams land in files, never in pipes the parent buffers whole:
        # one huge dump must not be able to exhaust memory (the jobs pattern).
        with (
            tempfile.TemporaryFile() as stdout_file,
            tempfile.TemporaryFile() as stderr_file,
        ):
            try:
                process = subprocess.Popen(
                    argv,
                    stdout=stdout_file,
                    stderr=stderr_file,
                    start_new_session=True,
                )
            except OSError as exc:
                raise _unavailable(f"cannot start docker: {exc}") from exc
            try:
                process.communicate(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                self._kill(name)
                process.communicate()
                return SandboxResponse(
                    output=_combined(_tail(stdout_file), _tail(stderr_file)),
                    exit_code=1,
                    timed_out=True,
                )
            stdout = _tail(stdout_file)
            stderr = _tail(stderr_file)
        if process.returncode == 125:
            # docker itself failed (daemon down, image unavailable): fail closed.
            raise _unavailable(f"docker run failed (exit 125): {(stderr or '').strip()[:500]}")
        return SandboxResponse(output=_combined(stdout, stderr), exit_code=process.returncode or 0)
