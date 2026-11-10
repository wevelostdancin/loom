"""The native-extension mode of the sandbox (LOOM_SANDBOX_NATIVE).

Three layers are pinned here: what the policy decides (and that the common
path never pays for a subprocess probe), what the audit hook does with that
decision (process and native blocks go away; the network and the file rules
stay), and what the worker really does once the flag or the environment
reaches it. The hook tests run in-process; only the last group starts the real
script, because that is the only way to see the interpreter relax.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import time
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import loom.core.sandbox as sandbox
from loom.core import sandbox_worker
from loom.core.sandbox import SandboxPolicy, sandbox_policy_for, worker_command

WORKER = Path(__file__).resolve().parents[1] / "loom" / "core" / "sandbox_worker.py"


def _policy(tmp_path: Path, **kwargs: Any) -> SandboxPolicy:
    return SandboxPolicy(workspace=tmp_path / "workspace", **kwargs)


def _no_probe(policy: SandboxPolicy) -> bool:
    raise AssertionError("this policy must not probe the OS wrapper")


# -- what the policy decides ------------------------------------------------


def test_auto_without_the_wrapper_stays_undecided_and_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default host: no OS wrapper, so the audit hook is the only boundary.

    "auto" must not decide at construction (that would cost a subprocess probe
    on every policy a request builds) and must not probe without the wrapper
    even when the answer is asked for.
    """
    monkeypatch.delenv("LOOM_SANDBOX_NATIVE", raising=False)
    monkeypatch.delenv("LOOM_SANDBOX_OS_WRAPPER", raising=False)
    monkeypatch.delenv("LOOM_SANDBOX_BACKEND", raising=False)
    monkeypatch.setattr(sandbox, "sandbox_available", _no_probe)

    policy = _policy(tmp_path)

    assert policy.native_extensions is None
    assert policy.native_isolated is False


def test_auto_with_a_live_wrapper_is_native(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wrapper contains the child, so the Python-level blocks may go.

    The probe is paid when the answer is asked for, not at construction: the
    property is the only caller that needs it.
    """
    monkeypatch.delenv("LOOM_SANDBOX_NATIVE", raising=False)
    monkeypatch.setenv("LOOM_SANDBOX_OS_WRAPPER", "1")
    monkeypatch.setattr(sandbox, "sandbox_available", lambda policy: True)

    policy = _policy(tmp_path)

    assert policy.native_extensions is None
    assert policy.native_isolated is True


def test_auto_with_a_wrapper_that_cannot_run_stays_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nested sandboxes and bwrap without namespaces: the probe is the verdict."""
    monkeypatch.delenv("LOOM_SANDBOX_NATIVE", raising=False)
    monkeypatch.setenv("LOOM_SANDBOX_OS_WRAPPER", "1")
    monkeypatch.setattr(sandbox, "sandbox_available", lambda policy: False)

    policy = _policy(tmp_path)

    assert policy.native_isolated is False


def test_the_container_backend_decides_without_a_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A container is the boundary; a host probe cannot answer for the image.

    The probe is a subprocess, and the container path must not pay for one:
    the assertion fires if __post_init__ ever calls it here.
    """
    monkeypatch.delenv("LOOM_SANDBOX_NATIVE", raising=False)
    monkeypatch.setattr(sandbox, "sandbox_available", _no_probe)

    policy = SandboxPolicy(backend="container", workspace=tmp_path / "workspace")

    assert policy.native_extensions is True
    assert policy.native_isolated is True


def test_on_pins_native_even_without_a_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit opt-in is the operator's decision, not a host fact."""
    monkeypatch.setenv("LOOM_SANDBOX_NATIVE", "on")
    monkeypatch.delenv("LOOM_SANDBOX_OS_WRAPPER", raising=False)
    monkeypatch.setattr(sandbox, "sandbox_available", _no_probe)

    policy = _policy(tmp_path)

    assert policy.native_extensions is True
    assert policy.native_isolated is True


def test_off_pins_the_python_blocks_even_inside_a_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOOM_SANDBOX_NATIVE", "off")

    policy = SandboxPolicy(backend="container", workspace=tmp_path / "workspace")

    assert policy.native_extensions is False
    assert policy.native_isolated is False


def test_an_explicit_policy_answer_wins_over_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOOM_SANDBOX_NATIVE", "off")

    assert _policy(tmp_path, native_extensions=True).native_isolated is True


def test_an_unknown_mode_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A typo would silently pick an isolation mode; refuse it loudly."""
    monkeypatch.setenv("LOOM_SANDBOX_NATIVE", "maybe")

    with pytest.raises(ValueError, match="LOOM_SANDBOX_NATIVE"):
        _policy(tmp_path)


def test_sandbox_policy_for_translates_the_config_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LOOM_SANDBOX_NATIVE", raising=False)

    assert sandbox_policy_for(native="on").native_extensions is True
    assert sandbox_policy_for(native="off").native_extensions is False
    assert sandbox_policy_for(native="auto").native_extensions is None
    assert sandbox_policy_for(native=None).native_extensions is None
    with pytest.raises(ValueError, match="LOOM_SANDBOX_NATIVE"):
        sandbox_policy_for(native="yes")


# -- what the worker command carries ----------------------------------------


def test_worker_command_carries_an_explicit_native_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOOM_SANDBOX_OS_WRAPPER", raising=False)
    argv = ["python", "-I", "worker.py", "config.json"]

    explicit = worker_command(argv, _policy(tmp_path, native_extensions=True))
    plain = worker_command(argv, _policy(tmp_path, native_extensions=False))

    assert explicit == [*argv, "--native"]
    assert plain == argv


def test_worker_command_keeps_auto_out_of_the_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wrapper probe answers "auto"; the resolved bit travels in the env.

    The wrapper keeps its old contract (auto still wraps when the probe
    passes); what auto must not do is add the flag, because the decision is
    not made until the probe runs and the resolved answer is passed through
    LOOM_SANDBOX_NATIVE_EXTENSIONS by the process backend.
    """
    monkeypatch.delenv("LOOM_SANDBOX_NATIVE", raising=False)
    monkeypatch.setenv("LOOM_SANDBOX_OS_WRAPPER", "1")
    monkeypatch.setattr(sandbox, "sandbox_available", lambda policy: True)
    monkeypatch.setattr(sandbox, "sandboxed_command", lambda argv, policy: argv)

    command = worker_command(["python"], _policy(tmp_path))

    assert command == ["python"]
    assert "--native" not in command


# -- the blocked sets -------------------------------------------------------


def test_the_default_blocks_are_unchanged() -> None:
    """Without native mode the worker behaves exactly as before."""
    events, modules = sandbox_worker._blocked_sets(False)

    assert events == sandbox_worker._BLOCKED_EVENTS
    assert modules == frozenset(
        {
            "multiprocessing",
            "socket",
            "urllib",
            "http",
            "requests",
            "ftplib",
            "smtplib",
            "telnetlib",
            "asyncio",
        }
    )
    assert {"subprocess.Popen", "os.fork", "os.kill", "ctypes.dlopen"} <= events
    assert {"socket.connect", "urllib.Request", "http.client.connect"} <= events


def test_native_releases_process_and_native_blocks_but_not_the_network() -> None:
    events, modules = sandbox_worker._blocked_sets(True)

    assert "subprocess.Popen" not in events
    assert "os.fork" not in events
    assert "os.kill" not in events
    assert "ctypes.dlopen" not in events
    assert "ctypes.call_function" not in events
    # The network is never relaxed: the OS wrapper denies it too, but a second
    # layer is cheap and a forgotten one is a silent hole.
    assert {"socket.connect", "urllib.Request", "http.client.connect"} <= events
    assert "multiprocessing" not in modules
    assert "asyncio" not in modules
    assert {"socket", "urllib", "http", "requests"} <= modules


def test_the_cache_purge_follows_the_mode() -> None:
    """A cached module is a cache hit; the purge is what makes the block real.

    Submodules of the real packages stand in for them, so the test process
    keeps its own ``socket``/``multiprocessing``/``asyncio``.
    """
    names = (
        "multiprocessing.loom_test_probe",
        "asyncio.loom_test_probe",
        "socket.loom_test_probe",
    )
    try:
        for name in names:
            sys.modules[name] = types.ModuleType(name)

        sandbox_worker._purge_blocked_modules(sandbox_worker._blocked_sets(True)[1])

        assert "socket.loom_test_probe" not in sys.modules
        assert "multiprocessing.loom_test_probe" in sys.modules
        assert "asyncio.loom_test_probe" in sys.modules

        sandbox_worker._purge_blocked_modules(sandbox_worker._blocked_sets(False)[1])

        assert "multiprocessing.loom_test_probe" not in sys.modules
        assert "asyncio.loom_test_probe" not in sys.modules
    finally:
        for name in names:
            sys.modules.pop(name, None)


# -- the hook the worker installs -------------------------------------------


def _hook(tmp_path: Path, *, native: bool) -> Callable[[str, tuple[Any, ...]], None]:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    policy = sandbox_worker._Policy(
        {"workspace": str(workspace), "read_roots": [], "write_roots": [str(workspace)]}
    )
    events, modules = sandbox_worker._blocked_sets(native)
    return sandbox_worker._make_audit_hook(policy, events, modules)


def test_the_hook_refuses_processes_and_native_code_without_native(tmp_path: Path) -> None:
    hook = _hook(tmp_path, native=False)

    with pytest.raises(PermissionError, match=r"subprocess\.Popen"):
        hook("subprocess.Popen", ())
    with pytest.raises(PermissionError, match=r"os\.fork"):
        hook("os.fork", ())
    with pytest.raises(PermissionError, match=r"ctypes\.dlopen"):
        hook("ctypes.dlopen", (None,))


def test_the_hook_allows_processes_and_native_code_with_native(tmp_path: Path) -> None:
    hook = _hook(tmp_path, native=True)

    hook("subprocess.Popen", ())
    hook("os.fork", ())
    hook("ctypes.dlopen", (None,))


def test_the_hook_keeps_the_network_blocked_in_both_modes(tmp_path: Path) -> None:
    for native in (False, True):
        hook = _hook(tmp_path, native=native)
        with pytest.raises(PermissionError, match=r"socket\.connect"):
            hook("socket.connect", (None,))
        with pytest.raises(PermissionError, match=r"urllib\.Request"):
            hook("urllib.Request", (None,))


def test_the_hook_follows_the_mode_for_blocked_modules(tmp_path: Path) -> None:
    strict = _hook(tmp_path, native=False)
    relaxed = _hook(tmp_path, native=True)

    with pytest.raises(PermissionError, match="module is blocked: asyncio"):
        strict("import", ("asyncio",))
    relaxed("import", ("asyncio",))
    with pytest.raises(PermissionError, match="module is blocked: socket"):
        relaxed("import", ("socket",))


def test_the_hook_keeps_the_workspace_boundary_in_native_mode(tmp_path: Path) -> None:
    hook = _hook(tmp_path, native=True)
    outside = tmp_path / "escape.txt"

    with pytest.raises(PermissionError, match="write outside the session workspace"):
        hook("open", (str(outside), "w", 0))
    assert not outside.exists()


def test_native_requested_reads_the_flag_and_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LOOM_SANDBOX_NATIVE_EXTENSIONS", raising=False)
    monkeypatch.setattr(sys, "argv", ["worker.py", "config.json"])
    assert sandbox_worker._native_requested() is False

    monkeypatch.setattr(sys, "argv", ["worker.py", "config.json", "--native"])
    assert sandbox_worker._native_requested() is True

    monkeypatch.setattr(sys, "argv", ["worker.py", "config.json"])
    monkeypatch.setenv("LOOM_SANDBOX_NATIVE_EXTENSIONS", "1")
    assert sandbox_worker._native_requested() is True


# -- the worker itself ------------------------------------------------------


class _Channel:
    """Newline-delimited JSON from the worker's response pipe, with a deadline."""

    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._buffer = b""

    def next(self, timeout_s: float = 60.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        while b"\n" not in self._buffer:
            remaining = deadline - time.monotonic()
            assert remaining > 0, "the sandbox worker did not answer in time"
            # poll, not select: the full suite can hand this helper an fd above
            # FD_SETSIZE (1024), and select() refuses those with a ValueError.
            poller = select.poll()
            poller.register(self._fd, select.POLLIN)
            events = poller.poll(max(1, int(remaining * 1000)))
            assert events, "the sandbox worker did not answer in time"
            chunk = os.read(self._fd, 4096)
            assert chunk, "the sandbox worker closed the protocol channel"
            self._buffer += chunk
        line, self._buffer = self._buffer.split(b"\n", 1)
        message = json.loads(line)
        assert isinstance(message, dict)
        return message

    def close(self) -> None:
        os.close(self._fd)


def _raw_worker(tmp_path: Path, *extra: str) -> tuple[subprocess.Popen[bytes], int, _Channel]:
    """Start sandbox_worker.py directly, without SandboxedPython's handshake."""
    workspace = tmp_path / "worker"
    workspace.mkdir()
    command_r, command_w = os.pipe()
    response_r, response_w = os.pipe()
    config = workspace / ".loom-sandbox.json"
    config.write_text(
        json.dumps(
            {
                "command_fd": command_r,
                "response_fd": response_w,
                "workspace": str(workspace),
                "read_roots": [],
                "write_roots": [str(workspace)],
                "memory_mb": 2048,
                "file_size_mb": 64,
                "packages": [],
            }
        ),
        encoding="utf-8",
    )
    process = subprocess.Popen(
        [sys.executable, "-I", str(WORKER), str(config), *extra],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(workspace),
        pass_fds=(command_r, response_w),
        start_new_session=True,
    )
    os.close(command_r)
    os.close(response_w)
    return process, command_w, _Channel(response_r)


def _run_code(tmp_path: Path, code: str, *extra: str) -> tuple[int, str]:
    process, command_w, channel = _raw_worker(tmp_path, *extra)
    try:
        assert channel.next()["ready"] is True
        assert channel.next()["preloaded"] is True
        os.write(command_w, json.dumps({"code": code}).encode() + b"\n")
        response = channel.next()
        os.write(command_w, b'{"shutdown": true}\n')
        assert process.wait(timeout=30) == 0
        return int(response["exit_code"]), str(response["output"])
    finally:
        channel.close()
        os.close(command_w)
        if process.poll() is None:
            process.kill()


def test_a_fork_is_refused_without_the_native_flag(tmp_path: Path) -> None:
    exit_code, output = _run_code(
        tmp_path, "import subprocess\nsubprocess.run(['/bin/echo', 'escaped'])"
    )

    assert exit_code == 1
    assert "subprocess.Popen" in output
    assert "escaped" not in output


def test_the_native_flag_lets_the_worker_fork(tmp_path: Path) -> None:
    code = (
        "import subprocess\n"
        "out = subprocess.run(['/bin/echo', 'native-ok'], capture_output=True, text=True)\n"
        "print(out.stdout.strip())"
    )

    exit_code, output = _run_code(tmp_path, code, "--native")

    assert exit_code == 0, output
    assert "native-ok" in output


def test_ctypes_is_refused_without_the_native_flag(tmp_path: Path) -> None:
    exit_code, output = _run_code(tmp_path, "import ctypes\nctypes.CDLL(None)")

    assert exit_code == 1
    assert "ctypes.dlopen" in output


def test_asyncio_is_blocked_without_native(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOM_SANDBOX_NATIVE_EXTENSIONS", raising=False)

    exit_code, output = _run_code(tmp_path, "import asyncio")

    assert exit_code == 1
    assert "module is blocked: asyncio" in output
