"""The native-extension mode of the sandbox (LOOM_SANDBOX_NATIVE).

Three layers are pinned here: what the policy decides (and that the common
path never pays for a subprocess probe), what the audit hook does with that
decision (process and native blocks go away; the network and the file rules
stay), and what the worker really does once the flag or the environment
reaches it. The hook tests run in-process; only the last group starts the real
script, because that is the only way to see the interpreter relax.
"""

from __future__ import annotations

import base64
import io
import json
import os
import select
import subprocess
import sys
import time
import types
from collections.abc import Callable
from pathlib import Path
from types import CodeType, FrameType
from typing import Any

import pytest

import loom.core.sandbox as sandbox
from loom.core import sandbox_worker
from loom.core.sandbox import SandboxPolicy, sandbox_policy_for, worker_command
from tests.support import worker_coverage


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


def _raw_worker(tmp_path: Path, *extra: str) -> tuple[subprocess.Popen[bytes], int, _Channel, Path]:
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
        worker_coverage.worker_command(config, *extra),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(workspace),
        env={**os.environ, **worker_coverage.coverage_env(workspace)},
        pass_fds=(command_r, response_w),
        start_new_session=True,
    )
    os.close(command_r)
    os.close(response_w)
    return process, command_w, _Channel(response_r), workspace


def _run_code(tmp_path: Path, code: str, *extra: str) -> tuple[int, str]:
    process, command_w, channel, workspace = _raw_worker(tmp_path, *extra)
    try:
        assert channel.next()["ready"] is True
        assert channel.next()["preloaded"] is True
        os.write(command_w, json.dumps({"code": code}).encode() + b"\n")
        response = channel.next()
        os.write(command_w, b'{"shutdown": true}\n')
        assert process.wait(timeout=30) == 0
        return int(response["exit_code"]), str(response["output"])
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=30)
        worker_coverage.collect(workspace)
        channel.close()
        os.close(command_w)


def test_a_fork_is_refused_without_the_native_flag(tmp_path: Path) -> None:
    exit_code, output = _run_code(
        tmp_path, "import subprocess\nsubprocess.run(['/bin/echo', 'escaped'])"
    )

    assert exit_code == 1
    assert "subprocess.Popen" in output
    assert "escaped" not in output


@pytest.mark.slow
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


# -- in-process unit tests for the worker's helpers --------------------------
# The raw-worker tests above exercise the whole script under coverage; these
# reach the defensive branches (bad paths, missing packages, trust identity)
# that cannot be forced through the JSON protocol without weakening it.


def _workspace_policy(tmp_path: Path, **extra: Any) -> sandbox_worker._Policy:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    config: dict[str, Any] = {
        "workspace": str(workspace),
        "read_roots": [str(tmp_path / "readonly")],
        "write_roots": [str(workspace)],
    }
    config.update(extra)
    return sandbox_worker._Policy(config)


def test_check_path_covers_every_boundary(tmp_path: Path) -> None:
    policy = _workspace_policy(tmp_path)
    workspace = Path(policy.workspace)
    readonly = tmp_path / "readonly"
    readonly.mkdir()

    # File descriptors are opaque integers; the hook cannot inspect them.
    policy.check_path(7, write=True)

    with pytest.raises(PermissionError, match="invalid path"):
        policy.check_path(b"bad\x00path", write=False)

    secret = workspace / ".env.local"
    secret.write_text("SECRET=1", encoding="utf-8")
    with pytest.raises(PermissionError, match="secret path"):
        policy.check_path(secret, write=False)
    with pytest.raises(PermissionError, match="secret path"):
        policy.check_path(workspace / "id_rsa", write=True)
    with pytest.raises(PermissionError, match="secret path"):
        policy.check_path(workspace / ".env.staging", write=False)

    for dev in ("/dev/null", "/dev/zero", "/dev/urandom"):
        policy.check_path(dev, write=True)
        policy.check_path(dev, write=False)

    with pytest.raises(PermissionError, match="write outside the session workspace"):
        policy.check_path(readonly / "escape.txt", write=True)
    with pytest.raises(PermissionError, match="read outside the allowed roots"):
        policy.check_path(tmp_path / "outside.txt", write=False)
    assert not policy._within(tmp_path / "outside.txt", (workspace,))

    allowed = workspace / "ok.txt"
    allowed.write_text("ok", encoding="utf-8")
    policy.check_path(allowed, write=True)
    policy.check_path(allowed, write=False)
    library = readonly / "lib.txt"
    library.write_text("lib", encoding="utf-8")
    policy.check_path(library, write=False)


def test_hook_checks_every_file_event(tmp_path: Path) -> None:
    hook = _hook(tmp_path, native=True)
    outside = str(tmp_path / "outside.txt")
    target = str(tmp_path / "target")

    for mode in ("r", "rb", "w", "a", "x", "r+", "w+"):
        expected = "write outside" if any(flag in mode for flag in "wax+") else "read outside"
        with pytest.raises(PermissionError, match=expected):
            hook("open", (outside, mode, 0))
    # Without a mode string the flags decide; without flags it is a read.
    with pytest.raises(PermissionError, match="write outside"):
        hook("open", (outside, None, os.O_WRONLY | os.O_CREAT))
    with pytest.raises(PermissionError, match="read outside"):
        hook("open", (outside, None, os.O_RDONLY))
    with pytest.raises(PermissionError, match="read outside"):
        hook("open", (outside,))

    for event in ("os.listdir", "os.scandir", "os.stat", "os.lstat", "os.chdir"):
        with pytest.raises(PermissionError, match="outside"):
            hook(event, (outside,))
    for event in ("os.symlink", "os.link"):
        with pytest.raises(PermissionError, match="write outside"):
            hook(event, (outside, target))
    for event in sandbox_worker._WRITE_EVENTS:
        with pytest.raises(PermissionError, match="write outside"):
            hook(event, (outside,))

    # The allowed side of every branch: the hook is a check, not a rewrite.
    workspace = tmp_path / "workspace"
    inside = str(workspace / "ok.txt")
    Path(inside).write_text("ok", encoding="utf-8")
    hook("open", (inside, "r", 0))
    hook("open", (inside, None, None))  # neither mode nor flags: a read
    hook("os.listdir", (workspace,))
    hook("os.scandir", (workspace,))
    hook("os.stat", (inside,))
    hook("os.lstat", (inside,))
    hook("os.chdir", (workspace,))
    for event in sandbox_worker._WRITE_EVENTS:
        # symlink/link are also write events, but the hook checks two paths.
        args = (
            (inside, str(workspace / "target"))
            if event in {"os.symlink", "os.link"}
            else (workspace,)
        )
        hook(event, args)


def test_import_gate_only_blocks_user_imports(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real_import = builtins.__import__
    # Register the original so monkeypatch restores it even if an assert fails.
    monkeypatch.setattr(builtins, "__import__", real_import)
    monkeypatch.setattr(sandbox_worker, "_importer_is_library", lambda: False)
    try:
        sandbox_worker._install_import_gate(frozenset({"socket"}))
        with pytest.raises(PermissionError, match="module is blocked: socket"):
            builtins.__import__("socket")
        with pytest.raises(PermissionError, match="module is blocked: socket"):
            builtins.__import__("socket.socket")
        # Relative imports are never gated by absolute module roots.
        module = builtins.__import__("sandbox_worker", {"__package__": "loom.core"}, None, (), 1)
        assert module.__name__ == "loom.core.sandbox_worker"
        # Installed library code may re-import a cached blocked module.
        monkeypatch.setattr(sandbox_worker, "_importer_is_library", lambda: True)
        assert builtins.__import__("socket") is real_import("socket")
    finally:
        builtins.__import__ = real_import


def test_trust_helpers_use_identity_not_strings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trusted_modules: dict[int, Any] = {}
    trusted_code: dict[int, frozenset[CodeType]] = {}
    monkeypatch.setattr(sandbox_worker, "_TRUSTED_MODULES", trusted_modules)
    monkeypatch.setattr(sandbox_worker, "_TRUSTED_CODE", trusted_code)

    source = "def outer():\n    def inner(): pass\n    return inner\n"
    code = compile(source, "<unit-trust>", "exec")
    nested = sandbox_worker._nested_code(code)
    assert code in nested
    assert {item.co_name for item in nested} >= {"outer", "inner"}
    # A repeated nested code object is visited once, not once per constant.
    outer = next(item for item in nested if item.co_name == "outer")
    repeated = code.replace(co_consts=(*code.co_consts, outer, outer))
    assert outer in sandbox_worker._nested_code(repeated)

    class _NoDict:
        __slots__ = ()

    sandbox_worker._remember_module_code(_NoDict(), code)
    assert not trusted_modules

    module = types.ModuleType("unit_installed")
    sandbox_worker._remember_module_code(module, code)
    assert trusted_modules[id(module.__dict__)] is module
    assert trusted_code[id(module.__dict__)] == nested

    monkeypatch.setitem(sys.modules, "unit_installed", module)
    assert sandbox_worker._module_owning(module.__dict__) is module
    assert sandbox_worker._module_owning({}) is None

    def installed_frame() -> FrameType:
        return sys._getframe()

    class _Owner:
        pass

    def owner_for(namespace: dict[str, Any]) -> _Owner:
        owner = _Owner()
        owner.__dict__ = namespace
        return owner

    frame = installed_frame()
    assert not sandbox_worker._frame_is_installed(frame)
    trusted_modules[id(installed_frame.__globals__)] = owner_for(installed_frame.__globals__)
    assert not sandbox_worker._frame_is_installed(frame)  # code set is missing
    trusted_code[id(installed_frame.__globals__)] = frozenset({installed_frame.__code__})
    assert sandbox_worker._frame_is_installed(frame)

    trusted_modules.pop(id(installed_frame.__globals__))
    trusted_code.pop(id(installed_frame.__globals__))
    assert not sandbox_worker._importer_is_library()  # called from ordinary test code

    def library_import() -> bool:
        return sandbox_worker._importer_is_library()

    trusted_modules[id(library_import.__globals__)] = owner_for(library_import.__globals__)
    trusted_code[id(library_import.__globals__)] = frozenset({library_import.__code__})
    assert library_import() is True
    trusted_modules.pop(id(library_import.__globals__))
    trusted_code.pop(id(library_import.__globals__))

    # All frames transparent: the walk falls through to the permissive default.
    class _WorkerFrame:
        f_globals = sandbox_worker._WORKER_GLOBALS
        f_back = None

    original_getframe = sys._getframe
    sys._getframe = lambda depth=0: _WorkerFrame()  # type: ignore[assignment]
    try:
        transparent = sandbox_worker._importer_is_library()
    finally:
        sys._getframe = original_getframe
    assert transparent is True

    # No machinery frame with a trusted function: the caller is user code.
    monkeypatch.setattr(sandbox_worker, "_WRITABLE_ROOTS", (tmp_path,))

    def module_with(origin: Any) -> types.ModuleType:
        result = types.ModuleType("unit_origin")
        result.__spec__ = types.SimpleNamespace(origin=origin)
        return result

    assert sandbox_worker._module_is_installed(module_with(None))
    assert sandbox_worker._module_is_installed(module_with("built-in"))
    assert sandbox_worker._module_is_installed(module_with("frozen"))
    assert not sandbox_worker._module_is_installed(module_with("relative/mod.py"))
    assert sandbox_worker._module_is_installed(module_with("/usr/lib/python3/mod.py"))
    assert not sandbox_worker._module_is_installed(module_with(str(tmp_path / "user.py")))

    real_resolve = Path.resolve

    def broken_resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        raise OSError("unresolvable")

    monkeypatch.setattr(Path, "resolve", broken_resolve)
    assert not sandbox_worker._module_is_installed(module_with("/usr/lib/python3/mod.py"))
    monkeypatch.setattr(Path, "resolve", real_resolve)


def test_module_recorder_only_trusts_installed_import_exec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins
    import importlib._bootstrap as bootstrap

    real_exec = builtins.exec
    real_find = bootstrap._find_and_load
    monkeypatch.setattr(builtins, "exec", real_exec)
    monkeypatch.setattr(bootstrap, "_find_and_load", real_find)
    monkeypatch.setattr(sandbox_worker, "_TRUSTED_MODULES", {})
    monkeypatch.setattr(sandbox_worker, "_TRUSTED_CODE", {})
    monkeypatch.setattr(sandbox_worker, "_WRITABLE_ROOTS", ())
    monkeypatch.setattr(sandbox_worker, "_LOADING_DEPTH", 0)
    try:
        seen: list[tuple[str, int]] = []

        def fake_find(name: str, import_: Any) -> str:
            seen.append((name, sandbox_worker._LOADING_DEPTH))
            return "loaded"

        # The recorder captures the current find_and_load, so plant the probe
        # before installing it.
        bootstrap._find_and_load = fake_find  # type: ignore[assignment]
        sandbox_worker._install_module_recorder((tmp_path,))
        # exec without globals uses the caller's namespace.
        builtins.exec("1 + 1")
        local: dict[str, Any] = {}
        builtins.exec("unit_local = 2", None, local)
        assert local["unit_local"] == 2

        assert bootstrap._find_and_load("unit_probe", None) == "loaded"
        assert seen == [("unit_probe", 1)]
        assert sandbox_worker._LOADING_DEPTH == 0

        monkeypatch.setattr(sandbox_worker, "_is_machinery_frame", lambda frame: True)
        monkeypatch.setattr(sandbox_worker, "_LOADING_DEPTH", 1)
        code = compile("pass", "<unit-installed>", "exec")
        builtins.exec(code, {"__name__": "unowned"})  # no owning module
        module = types.ModuleType("unit_recorder_installed")
        module.__spec__ = types.SimpleNamespace(origin="/usr/lib/python3/mod.py")
        monkeypatch.setitem(sys.modules, "unit_recorder_installed", module)
        builtins.exec(code, module.__dict__)
        assert code in sandbox_worker._TRUSTED_CODE[id(module.__dict__)]
    finally:
        builtins.exec = real_exec
        bootstrap._find_and_load = real_find  # type: ignore[assignment]
        sandbox_worker._LOADING_DEPTH = 0


def test_capped_buffer_drops_output_past_the_cap() -> None:
    buffer = sandbox_worker._CappedBuffer()
    assert buffer.write("hello") == 5
    assert buffer.getvalue() == "hello"
    assert not buffer.truncated

    oversized = "x" * (sandbox_worker._STDOUT_CAP_CHARS + 10)
    # StringIO reports what was actually stored, not the rejected tail.
    assert buffer.write(oversized) == sandbox_worker._STDOUT_CAP_CHARS - 5
    assert len(buffer.getvalue()) == sandbox_worker._STDOUT_CAP_CHARS
    assert buffer.truncated
    assert buffer.write("more") == 4
    assert len(buffer.getvalue()) == sandbox_worker._STDOUT_CAP_CHARS


def test_capture_plots_handles_missing_and_broken_matplotlib(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "matplotlib", None)
    monkeypatch.setitem(sys.modules, "matplotlib.pyplot", None)
    assert sandbox_worker._capture_plots() == []

    closed: list[Any] = []

    class _Figure:
        def savefig(self, buffer: Any, **kwargs: Any) -> None:
            buffer.write(b"PNG")

    class _Pyplot(types.ModuleType):
        def get_fignums(self) -> list[int]:
            return [1, 2]

        def figure(self, number: int) -> _Figure:
            return _Figure()

        def close(self, figure: Any) -> None:
            closed.append(figure)

    package = types.ModuleType("matplotlib")
    package.__path__ = []  # type: ignore[attr-defined]
    pyplot = _Pyplot("matplotlib.pyplot")
    package.pyplot = pyplot  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "matplotlib", package)
    monkeypatch.setitem(sys.modules, "matplotlib.pyplot", pyplot)

    plots = sandbox_worker._capture_plots()
    assert plots == ["data:image/png;base64," + base64.b64encode(b"PNG").decode()] * 2
    assert len(closed) == 2

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("no display")

    pyplot.get_fignums = broken  # type: ignore[assignment]
    assert sandbox_worker._capture_plots() == []


def test_respond_writes_a_single_flushed_json_line() -> None:
    class _Stream(io.StringIO):
        def __init__(self) -> None:
            super().__init__()
            self.flushes = 0

        def flush(self) -> None:
            self.flushes += 1
            super().flush()

    stream = _Stream()
    payload = {"output": "Привет", "plots": [], "exit_code": 0}
    sandbox_worker._respond(stream, payload)

    assert stream.getvalue().endswith("\n")
    assert json.loads(stream.getvalue()) == payload
    assert stream.flushes == 1


def test_preload_skips_missing_packages_and_purges_the_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    planted = "socket.loom_unit_probe"
    monkeypatch.setitem(sys.modules, planted, types.ModuleType(planted))

    sandbox_worker._preload_scientific_stack(
        ("loom_no_such_package_xyz", "loom_another_missing_xyz"), frozenset({"socket"})
    )

    assert planted not in sys.modules


def test_limit_resources_clamps_to_hard_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = types.ModuleType("resource")
    fake.RLIMIT_CPU, fake.RLIMIT_AS, fake.RLIMIT_FSIZE, fake.RLIMIT_NOFILE = range(4)  # type: ignore[attr-defined]
    applied: list[tuple[int, tuple[int, int]]] = []

    def getrlimit(kind: int) -> tuple[int, int]:
        return (0, 100 if kind == fake.RLIMIT_CPU else 10_000)  # type: ignore[attr-defined]

    def setrlimit(kind: int, limits: tuple[int, int]) -> None:
        if kind == fake.RLIMIT_AS:  # type: ignore[attr-defined]
            raise OSError("denied")
        applied.append((kind, limits))

    fake.getrlimit = getrlimit  # type: ignore[attr-defined]
    fake.setrlimit = setrlimit  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "resource", fake)

    sandbox_worker._limit_resources({"cpu_seconds": 999, "memory_mb": 8, "file_size_mb": 1})

    assert applied == [
        (fake.RLIMIT_CPU, (100, 100)),  # type: ignore[attr-defined]
        (fake.RLIMIT_FSIZE, (10_000, 10_000)),  # type: ignore[attr-defined]
        (fake.RLIMIT_NOFILE, (512, 10_000)),  # type: ignore[attr-defined]
    ]


def test_system_read_roots_skips_broken_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    real_resolve = Path.resolve

    def flaky_resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        if str(self) == "/System":
            raise OSError("gone")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", flaky_resolve)
    fake_site = types.ModuleType("site")
    fake_site.getsitepackages = lambda: ["/loom/definitely/missing"]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "site", fake_site)

    roots = sandbox_worker._system_read_roots()
    assert all(str(root) != "/System" for root in roots)
    assert Path(sys.prefix).resolve() in roots

    def broken_site() -> None:
        raise RuntimeError("no site")

    fake_site.getsitepackages = broken_site  # type: ignore[attr-defined]
    assert sandbox_worker._system_read_roots() == roots


def test_worker_survives_bad_protocol_and_reports_stderr_and_truncation(
    tmp_path: Path,
) -> None:
    """The loop is a server: one bad line cannot end the session."""
    process, command_w, channel, workspace = _raw_worker(tmp_path)
    try:
        assert channel.next()["ready"] is True
        assert channel.next()["preloaded"] is True

        os.write(command_w, b"not-json\n")
        invalid = channel.next()
        assert invalid["exit_code"] == 1
        assert "invalid sandbox protocol message" in invalid["output"]

        os.write(command_w, b'{"code": "import sys\\nprint(\'err\', file=sys.stderr)"}\n')
        stderr = channel.next()
        assert stderr["exit_code"] == 0
        assert stderr["output"].strip() == "err"

        os.write(command_w, json.dumps({"code": "print('x' * 1_200_000)"}).encode() + b"\n")
        huge = channel.next()
        assert huge["exit_code"] == 0
        # The cap marker is appended after the stdout marker and can itself be
        # cut by the final bound; the final bound always survives.
        assert "output truncated at 1,001,000 characters" in huge["output"]

        os.write(command_w, b'{"shutdown": true}\n')
        assert process.wait(timeout=30) == 0
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=30)
        worker_coverage.collect(workspace)
        channel.close()
        os.close(command_w)
