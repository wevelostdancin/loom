"""Container sandbox backend (Task 10): the docker run contract, timeout kill
and fail-closed unavailability.

No test talks to a real docker daemon: the executor's subprocess calls are
faked or the client is made to disappear, so the suite pins the docker argv and
the failure contract (SANDBOX_UNAVAILABLE, never a silent process fallback).
"""

from __future__ import annotations

import io
import json
import os
import queue
import subprocess
from pathlib import Path

import pytest

from loom.core.sandbox import SandboxPolicy, SandboxStartError
from loom.core.sandbox_container import DEFAULT_IMAGE, DockerExecutor


def _policy(tmp_path: Path) -> SandboxPolicy:
    return SandboxPolicy(workspace=tmp_path / "workspace")


def _flag(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


# (a) the docker run command is locked down -----------------------------------


def test_docker_run_command_is_locked_down(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    policy = SandboxPolicy(read_roots=(data,), workspace=tmp_path / "workspace", memory_mb=2048)
    executor = DockerExecutor(policy, image="img:1")

    argv = executor.docker_run(["python3", "-c", "print(1)"], name="loom-sbx-test")

    assert argv[:3] == ["docker", "run", "--rm"]
    assert _flag(argv, "--network") == "none"
    assert _flag(argv, "--memory") == "2048m"
    assert _flag(argv, "--cpus")
    assert _flag(argv, "--user") == f"{os.getuid()}:{os.getgid()}"
    assert _flag(argv, "--name") == "loom-sbx-test"
    assert _flag(argv, "-w") == "/workspace"
    workspace = str((tmp_path / "workspace").resolve())
    mounts = [argv[i + 1] for i, flag in enumerate(argv) if flag == "-v"]
    assert f"{workspace}:/workspace" in mounts
    assert f"{workspace}:{workspace}" in mounts
    assert f"{data.resolve()}:{data.resolve()}:ro" in mounts
    assert argv[-4:] == ["img:1", "python3", "-c", "print(1)"]


def test_image_comes_from_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOM_SANDBOX_IMAGE", raising=False)
    assert DEFAULT_IMAGE == "python:3.12-slim"
    assert DockerExecutor(_policy(tmp_path)).image == DEFAULT_IMAGE

    monkeypatch.setenv("LOOM_SANDBOX_IMAGE", "custom:1")
    assert DockerExecutor(_policy(tmp_path)).image == "custom:1"


# (b) a timeout kills the container ------------------------------------------


class _WedgedStream:
    """Line iterator that yields the given lines and then blocks forever."""

    def __init__(self, lines: list[str]) -> None:
        self._lines: queue.Queue[str] = queue.Queue()
        for line in lines:
            self._lines.put(line)

    def __iter__(self) -> _WedgedStream:
        return self

    def __next__(self) -> str:
        return self._lines.get()

    def close(self) -> None:
        pass


class _FakeProcess:
    def __init__(self, argv: list[str], stdout: _WedgedStream) -> None:
        self.argv = argv
        self.stdin: io.StringIO = io.StringIO()
        self.stdout: _WedgedStream = stdout
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.returncode = self.returncode if self.returncode is not None else 0
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9


@pytest.mark.slow
def test_run_timeout_kills_the_container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started: dict[str, _FakeProcess] = {}
    runs: list[list[str]] = []

    def fake_popen(argv: list[str], **kwargs: object) -> _FakeProcess:
        ready = json.dumps({"ready": True, "pid": 1}) + "\n"
        preloaded = json.dumps({"preloaded": True}) + "\n"
        process = _FakeProcess(argv, _WedgedStream([ready, preloaded]))
        started["process"] = process
        return process

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        runs.append(list(argv))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(subprocess, "run", fake_run)
    executor = DockerExecutor(_policy(tmp_path))

    response = executor.run("while True: pass", timeout_s=0.2)

    assert response.timed_out
    assert "timed out" in response.output
    argv = started["process"].argv
    name = _flag(argv, "--name")
    assert ["docker", "kill", name] in runs
    assert ["docker", "rm", "-f", name] in runs


class _HungProcess:
    """A container that never finishes until it is killed."""

    def __init__(self, argv: list[str]) -> None:
        self.argv = argv
        self.returncode: int | None = None
        self._hung = True

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        if self._hung:
            self._hung = False
            raise subprocess.TimeoutExpired(self.argv, timeout)
        return "", ""


def test_run_command_timeout_kills_the_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: dict[str, _HungProcess] = {}
    runs: list[list[str]] = []

    def fake_popen(argv: list[str], **kwargs: object) -> _HungProcess:
        process = _HungProcess(argv)
        started["process"] = process
        return process

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        runs.append(list(argv))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(subprocess, "run", fake_run)
    executor = DockerExecutor(_policy(tmp_path))

    response = executor.run_command("sleep 30", timeout_s=0.2)

    assert response.timed_out
    name = _flag(started["process"].argv, "--name")
    assert ["docker", "kill", name] in runs
    assert ["docker", "rm", "-f", name] in runs


# (c) an unavailable docker fails closed --------------------------------------


def test_unavailable_docker_is_a_hard_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("loom.core.sandbox_container.shutil.which", lambda *_: None)
    executor = DockerExecutor(_policy(tmp_path))

    with pytest.raises(SandboxStartError, match="SANDBOX_UNAVAILABLE"):
        executor.run("print(1)", timeout_s=5)
    with pytest.raises(SandboxStartError, match="SANDBOX_UNAVAILABLE"):
        executor.run_command("echo hi", timeout_s=5)


def test_a_native_policy_passes_the_mode_into_the_container(tmp_path: Path) -> None:
    """The container is the OS boundary: the worker may load native libraries."""
    policy = SandboxPolicy(workspace=tmp_path / "workspace", native_extensions=True)
    executor = DockerExecutor(policy, image="img:1")

    argv = executor.docker_run(["python3"], name="loom-sbx-native")

    assert "LOOM_SANDBOX_NATIVE_EXTENSIONS=1" in argv
    assert _flag(argv, "--network") == "none"  # the network rule stays


def test_a_plain_policy_keeps_the_container_blocks(tmp_path: Path) -> None:
    executor = DockerExecutor(_policy(tmp_path), image="img:1")

    argv = executor.docker_run(["python3"], name="loom-sbx-plain")

    assert "LOOM_SANDBOX_NATIVE_EXTENSIONS=1" not in argv
