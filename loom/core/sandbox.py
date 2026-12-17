"""Process-level sandbox for agent-generated code.

This is the safety boundary around the generate/execute loop:

- Python runs in a separate interpreter with a persistent namespace, resource
  limits, a private workspace and an audit hook that denies network access,
  process creation and file access outside the configured read roots;
- the audit-hook blocks on process creation and native code (ctypes) are
  relaxed only when an OS boundary — the container backend or a live platform
  wrapper — contains them instead (LOOM_SANDBOX_NATIVE); network and file rules
  stay in the hook either way;
- shell and R are disabled by default; when explicitly enabled they run through
  the platform sandbox if one is available (macOS sandbox-exec / Linux bwrap),
  otherwise they fail closed;
- a timeout kills the whole process group, so a runaway execution cannot keep
  burning CPU or mutate the next request.

It is not a hypervisor: the worker still shares the kernel and the Python
runtime. It is, however, a real boundary around the common agent failure modes
and is the intended pilot contract until a container-per-run executor exists.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import warnings
from dataclasses import dataclass, field, replace
from pathlib import Path

from loom.core.config import DEFAULT_SANDBOX_PACKAGES

__all__ = [
    "SandboxPolicy",
    "SandboxedPython",
    "sandbox_available",
    "sandbox_env",
    "sandbox_policy_for",
]

#: Env switch for the executor backend (Task 10): the isolated process worker
#: (default) or the docker container sandbox (loom.core.sandbox_container).
BACKEND_ENV = "LOOM_SANDBOX_BACKEND"
BACKENDS = ("process", "container")

#: Env switch for native extensions: may the worker call ctypes and start
#: processes? "auto" (default) says yes only where an OS boundary already
#: contains them; "on"/"off" pin the answer for an operator who knows the host.
#: "on" with the process backend is an unsafe escape hatch (it removes the
#: process/ctypes audit blocks with only the Python hook left) and warns.
NATIVE_ENV = "LOOM_SANDBOX_NATIVE"
NATIVE_MODES = ("auto", "on", "off")

#: Env switch for the platform wrapper around the worker (opt-in, probed).
OS_WRAPPER_ENV = "LOOM_SANDBOX_OS_WRAPPER"

#: Worker argv flag mirroring an explicit native decision (see worker_command).
NATIVE_FLAG = "--native"

#: The unsafe escape hatch is warned about from the resolved policy, so the
#: config spelling (`sandbox_native: on`) and the env spelling behave the same.
_NATIVE_UNSAFE_WARNING = (
    "LOOM_SANDBOX_NATIVE=on with the process backend skips the OS-wrapper "
    "probe and removes the subprocess/ctypes audit blocks: generated code "
    "can reach the host shell. Prefer LOOM_SANDBOX_BACKEND=container or a "
    "working LOOM_SANDBOX_OS_WRAPPER=1."
)

#: The worker script this executor starts (a test seam: a fake worker pins the
#: handshake without paying for the real research stack).
_WORKER_PATH = Path(__file__).with_name("sandbox_worker.py")

#: How long the interpreter may take to answer the ready handshake. It is cheap
#: on purpose: the research stack is imported *after* it (see _await_preload).
READY_TIMEOUT_S = 10.0

#: How long the worker may spend preloading the research stack. Its own budget:
#: a cold install verifies freshly written extension modules for much longer
#: than it takes to start the interpreter, and that must not be mistaken for a
#: hung run (nor be charged to the first code execution's timeout).
PRELOAD_TIMEOUT_S = 300.0


#: Safe variables an agent-started process may inherit from the server. Values
#: are preserved (the agent's PATH still finds the CLI tools it had before),
#: while everything not named here is dropped (S1).
_AGENT_ENV_PASSTHROUGH = ("PATH", "LANG", "LC_ALL", "TERM")

#: Explicit secret-name denylist, applied on top of the allowlist so a future
#: addition to _AGENT_ENV_PASSTHROUGH cannot silently reintroduce credentials.
_SECRET_ENV_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD")
_DENIED_AGENT_ENV_NAMES = frozenset(
    {
        "LOOM_AUTH_FILE",
        "LOOM_UPDATER_TOKEN",
        "LOOM_API_TOKEN",
        "LOOM_CUSTOM_API_KEY",
    }
)


def _is_secret_env_name(name: str) -> bool:
    upper = name.upper()
    return upper in _DENIED_AGENT_ENV_NAMES or any(
        marker in upper for marker in _SECRET_ENV_MARKERS
    )


def sandbox_env(workspace: str | Path) -> dict[str, str]:
    """Secret-free environment for an agent-started host process (S1).

    The agent can copy ``env`` into the session transcript, SSE and RO-Crate,
    so this is an allowlist, not ``dict(os.environ)``. Provider keys, API
    tokens, ``*_SECRET``/``*_PASSWORD`` names and ``LOOM_AUTH_FILE`` never
    reach it. Bash and run_tool share this helper through
    :func:`loom.agent.tools.shell.sandbox_launch`; :meth:`SandboxedPython._start`
    mirrors the same allowlist for the Python worker.
    """
    ws = Path(workspace)
    env: dict[str, str] = {
        name: os.environ[name]
        for name in _AGENT_ENV_PASSTHROUGH
        if name in os.environ and not _is_secret_env_name(name)
    }
    env.setdefault("PATH", "/usr/bin:/bin")
    env.update(
        {
            "HOME": str(ws),
            "TMPDIR": str(ws / "tmp"),
            "MPLCONFIGDIR": str(ws / ".mpl"),
            "MPLBACKEND": "Agg",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "LANG": env.get("LANG") or "C.UTF-8",
        }
    )
    return env


def _system_read_roots() -> tuple[Path, ...]:
    roots: set[Path] = set()
    for raw in (sys.prefix, sys.base_prefix, "/usr", "/System", "/Library", "/opt/homebrew"):
        try:
            path = Path(raw).resolve(strict=False)
        except OSError:
            continue
        if path.exists():
            roots.add(path)
    try:
        import site

        for item in site.getsitepackages():
            path = Path(item).resolve(strict=False)
            if path.exists():
                roots.add(path)
    except Exception:
        pass
    return tuple(sorted(roots, key=str))


@dataclass(frozen=True)
class SandboxPolicy:
    """What the child process may read, write and run.

    Args:
        read_roots: Additional read-only roots (mounted data, references,
            registry, artifacts). Python runtime paths are always added.
        workspace: Private writable directory for this session; None creates a
            per-execution temp directory.
        allow_shell: Run bash/R through the platform sandbox when available.
            Disabled by default; there is no safe shell on a platform without
            sandbox-exec/bwrap.
        memory_mb: Address-space limit for the child.
        file_size_mb: Maximum file size a child may create.
        packages: Modules the worker imports before the audit hook is installed
            (spec §7.2). The scientific stack is configuration, so an
            experiment names its real environment instead of guessing.
        backend: Which executor runs the code: "process" (the isolated worker
            process, the default) or "container" (docker; fails closed with
            SANDBOX_UNAVAILABLE when docker is unavailable — never a silent
            fallback). None reads LOOM_SANDBOX_BACKEND at construction time;
            an unset variable counts as "process".
        native_extensions: Allow the worker to call ctypes and to create
            processes. None reads LOOM_SANDBOX_NATIVE ("auto" when unset): "on"
            is True, "off" is False, and "auto" is True for the container
            backend (the container is the boundary) while the process backend
            stays undecided until :attr:`native_isolated` asks the wrapper.
            An explicit value wins over the environment. "on" on the process
            backend is a deliberately unsafe operator escape hatch, not a host
            fact: it warns at construction and leaves only the Python hook.
    """

    read_roots: tuple[Path, ...] = ()
    workspace: Path | None = None
    allow_shell: bool = False
    memory_mb: int = 4096
    file_size_mb: int = 256
    packages: tuple[str, ...] = DEFAULT_SANDBOX_PACKAGES
    backend: str | None = None
    native_extensions: bool | None = None

    def __post_init__(self) -> None:
        backend = self.backend or (os.environ.get(BACKEND_ENV, "") or "process").strip().lower()
        if backend not in BACKENDS:
            raise ValueError(f"{BACKEND_ENV} must be one of {'/'.join(BACKENDS)}, got {backend!r}")
        # frozen dataclass: resolve the env default once, at construction.
        object.__setattr__(self, "backend", backend)
        if self.native_extensions is not None:
            # An explicit decision is the operator's: the environment only
            # fills in the default, it does not override a policy that was
            # built with an answer already.
            self._warn_unsafe_native(backend)
            return
        mode = (os.environ.get(NATIVE_ENV, "") or "auto").strip().lower()
        if mode not in NATIVE_MODES:
            raise ValueError(f"{NATIVE_ENV} must be one of {'/'.join(NATIVE_MODES)}, got {mode!r}")
        if mode == "on":
            object.__setattr__(self, "native_extensions", True)
        elif mode == "off":
            object.__setattr__(self, "native_extensions", False)
        elif backend == "container":
            # The container already is the OS boundary: the worker inside it
            # may call ctypes and fork without asking the audit hook, and no
            # host probe can answer for the image. Deciding here (not in the
            # property) keeps the container path free of subprocess probes.
            object.__setattr__(self, "native_extensions", True)
        # "auto" on the process backend stays undecided: see native_isolated.
        self._warn_unsafe_native(backend)

    def _warn_unsafe_native(self, backend: str) -> None:
        """Surface the operator escape hatch without changing its decision (S17)."""
        if self.native_extensions is True and backend == "process":
            warnings.warn(_NATIVE_UNSAFE_WARNING, UserWarning, stacklevel=2)

    @property
    def native_isolated(self) -> bool:
        """Whether an OS boundary contains native code for this policy.

        "auto" cannot be answered at construction for the process backend: it
        depends on whether the platform wrapper actually runs on this host, and
        answering that costs a subprocess probe. Policies are built per request
        and per tool call, so the probe is deferred to the one caller that needs
        the answer — the worker start — and sandbox_available caches the verdict
        per workspace. An explicit True (env "on") deliberately skips the probe:
        it is the operator's documented escape hatch, not a host fact. On the
        process backend that leaves only the Python audit hook (the constructor
        warns), so it is not an OS boundary.
        """
        if self.native_extensions is not None:
            return self.native_extensions
        if os.environ.get(OS_WRAPPER_ENV, "0") != "1":
            # No wrapper requested: the audit hook is the only boundary left.
            return False
        return sandbox_available(self)

    def resolved_read_roots(self) -> tuple[Path, ...]:
        # $HOME itself is never a data root: the `~` shorthand in LOOM_DATA_ROOTS
        # would otherwise hand the agent the whole home directory, including
        # secrets a deny-list cannot enumerate exhaustively (audit S15).
        home = Path.home().resolve(strict=False)
        roots = {Path(item).resolve(strict=False) for item in self.read_roots}
        roots.discard(home)
        roots.update(_system_read_roots())
        if self.workspace is not None:
            roots.add(self.workspace.resolve(strict=False))
        return tuple(sorted(roots, key=str))


@dataclass
class SandboxResponse:
    output: str
    plots: list[str] = field(default_factory=list)
    exit_code: int = 0
    timed_out: bool = False


class SandboxStartError(RuntimeError):
    """The child process could not be started (fail closed)."""


class SandboxedPython:
    """A long-lived, isolated Python REPL process.

    Args:
        policy: What the child may read, write and run.
        interpreter: Python that runs the worker; None is this process's own
            (``sys.executable``). A conda/pixi prefix has its own python, and
            the packages the agent asked for live there, so the worker is
            started on that binary instead of the base interpreter.
    """

    def __init__(self, policy: SandboxPolicy, interpreter: str | Path | None = None) -> None:
        self.policy = policy
        self.interpreter = Path(interpreter).expanduser() if interpreter else None
        self.workspace = Path(
            policy.workspace
            if policy.workspace is not None
            else tempfile.mkdtemp(prefix="loom-sandbox-")
        ).resolve(strict=False)
        self.workspace.mkdir(parents=True, exist_ok=True)
        self._process: subprocess.Popen[bytes] | None = None
        self._command_fd: int | None = None
        self._response_fd: int | None = None
        self._reader: threading.Thread | None = None
        self._lines: queue.Queue[bytes | None] = queue.Queue()
        self._buffer = b""

    # -- lifecycle ------------------------------------------------------------

    def _start(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return
        self.close()
        command_r, command_w = os.pipe()
        response_r, response_w = os.pipe()
        config_path = self.workspace / ".loom-sandbox.json"
        config = {
            "command_fd": command_r,
            "response_fd": response_w,
            "workspace": str(self.workspace),
            "read_roots": [str(item) for item in self.policy.resolved_read_roots()],
            "write_roots": [str(self.workspace)],
            "memory_mb": self.policy.memory_mb,
            "file_size_mb": self.policy.file_size_mb,
            "packages": list(self.policy.packages),
        }
        config_path.write_text(json.dumps(config), encoding="utf-8")
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.workspace),
            "TMPDIR": str(self.workspace / "tmp"),
            "MPLCONFIGDIR": str(self.workspace / ".mpl"),
            "MPLBACKEND": "Agg",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "LANG": "C.UTF-8",
        }
        if self.policy.native_isolated:
            # The environment carries the *resolved* answer, the argv flag only
            # mirrors an explicit decision (worker_command): "auto" is decided
            # by the wrapper probe, which a test can pin without a probe only
            # through this variable.
            env["LOOM_SANDBOX_NATIVE_EXTENSIONS"] = "1"
        (self.workspace / "tmp").mkdir(parents=True, exist_ok=True)
        worker = _WORKER_PATH
        # An environment kernel runs on the prefix's own python: that is where
        # the packages ensure_environment installed are importable.
        executable = str(self.interpreter) if self.interpreter is not None else sys.executable
        argv = [executable, "-I", str(worker), str(config_path)]
        try:
            self._process = subprocess.Popen(
                worker_command(
                    argv,
                    # The wrapper builds its profile from the policy workspace,
                    # and a policy without one falls back to cwd — which is not
                    # this worker's workspace. Point it at the real one, or the
                    # profile would deny the worker its own config file.
                    self.policy
                    if self.policy.workspace is not None
                    else replace(self.policy, workspace=self.workspace),
                ),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=str(self.workspace),
                env=env,
                pass_fds=(command_r, response_w),
                start_new_session=True,
            )
        except OSError as exc:
            os.close(command_r)
            os.close(command_w)
            os.close(response_r)
            os.close(response_w)
            raise SandboxStartError(f"cannot start sandbox worker: {exc}") from exc
        os.close(command_r)
        os.close(response_w)
        self._command_fd = command_w
        self._response_fd = response_r
        self._lines = queue.Queue()
        self._buffer = b""
        self._reader = threading.Thread(
            target=self._read_loop, args=(response_r, self._lines), daemon=True
        )
        self._reader.start()
        try:
            ready = self._read_line(timeout_s=READY_TIMEOUT_S)
        except TimeoutError as exc:
            self.close()
            raise SandboxStartError("sandbox worker did not become ready") from exc
        if ready is None:
            self.close()
            raise SandboxStartError("sandbox worker exited before becoming ready")
        self._await_preload()
        # The worker has consumed its config; do not leave the fd numbers in a
        # file the user code can read.
        with contextlib.suppress(OSError):
            config_path.unlink(missing_ok=True)

    def _await_preload(self) -> None:
        """Wait for the research stack the worker imports after the handshake.

        The worker answers ready before the preload because a cold install can
        spend longer verifying freshly written extension modules than starting
        the interpreter; charging that to the ready window made every cold start
        a SandboxStartError. The preload has its own budget here, and the worker
        reads no command before it finishes, so the first execution's timeout
        measures user code only and user code cannot run ahead of the
        environment it was promised.
        """
        try:
            raw = self._read_line(timeout_s=PRELOAD_TIMEOUT_S)
        except TimeoutError as exc:
            self.close()
            raise SandboxStartError(
                f"sandbox worker did not finish preloading in {PRELOAD_TIMEOUT_S:.0f}s"
            ) from exc
        if raw is None:
            self.close()
            raise SandboxStartError("sandbox worker exited before finishing the preload")
        try:
            message = json.loads(raw)
        except json.JSONDecodeError:
            message = None
        if not isinstance(message, dict) or not message.get("preloaded"):
            self.close()
            raise SandboxStartError("sandbox worker sent an unexpected message before the preload")

    def _read_loop(self, fd: int, lines: queue.Queue[bytes | None]) -> None:
        """Read newline-delimited responses from one worker's pipe.

        The descriptor and the queue are arguments rather than attributes on
        purpose: close() installs a fresh queue for the next worker while this
        thread may still be blocked in read(), and a stale thread must never be
        able to hand a false EOF to the worker that replaced it.
        """
        buffer = b""
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                lines.put(None)
                return
            if not chunk:
                lines.put(None)
                return
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                lines.put(line)

    def _read_line(self, timeout_s: float) -> bytes | None:
        try:
            return self._lines.get(timeout=timeout_s)
        except queue.Empty as exc:
            raise TimeoutError("sandbox response timed out") from exc

    # -- execution ------------------------------------------------------------

    def run(self, code: str, timeout_s: float = 600) -> SandboxResponse:
        self._start()
        assert self._command_fd is not None
        payload = json.dumps({"code": code}).encode() + b"\n"
        try:
            os.write(self._command_fd, payload)
        except OSError as exc:
            self.close()
            return SandboxResponse(
                output=f"Error: sandbox worker is unavailable: {exc}", exit_code=1
            )
        try:
            raw = self._read_line(timeout_s=timeout_s)
        except TimeoutError:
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

    def close(self) -> None:
        process = self._process
        self._process = None
        if self._command_fd is not None:
            with contextlib.suppress(OSError):
                os.write(self._command_fd, b'{"shutdown": true}\n')
            with contextlib.suppress(OSError):
                os.close(self._command_fd)
            self._command_fd = None
        # Let the worker exit (or kill it) before closing the pipe it writes to.
        # Closing a descriptor another thread is blocked in read() on is
        # undefined on Linux: the thread can wake with EBADF and report a false
        # EOF to the worker that replaces this one.
        if process is not None:
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._kill(process)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=2.0)
        if self._reader is not None:
            self._reader.join(timeout=2.0)
            self._reader = None
        if self._response_fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._response_fd)
            self._response_fd = None
        self._lines = queue.Queue()
        self._buffer = b""
        config = self.workspace / ".loom-sandbox.json"
        with contextlib.suppress(OSError):
            config.unlink(missing_ok=True)

    def __del__(self) -> None:  # pragma: no cover - defensive finalizer
        with contextlib.suppress(Exception):
            self.close()

    @staticmethod
    def _kill(process: subprocess.Popen[bytes]) -> None:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            process.kill()


# -- shell / R -----------------------------------------------------------------


#: Probe results per workspace: the wrapper is a property of the host, and
#: starting a worker must not pay for a probe every time.
_PLATFORM_PROBE: dict[str, bool] = {}


def _sandbox_profile(policy: SandboxPolicy) -> str | None:
    if sys.platform != "darwin" or shutil.which("sandbox-exec") is None:
        return None
    read_rules = " ".join(f'(subpath "{root!s}")' for root in policy.resolved_read_roots())
    workspace = str(policy.workspace or Path.cwd().resolve())
    return (
        "(version 1)\n"
        "(deny default)\n"
        "(allow process*)\n"
        "(allow signal)\n"
        "(allow sysctl-read)\n"
        "(allow mach-lookup)\n"
        # /dev/null and /dev/urandom are read by ordinary Python code; under
        # (deny default) they would be refused.
        '(allow file-read* (subpath "/dev"))\n'
        f"(allow file-read* {read_rules})\n"
        f'(allow file-write* (subpath "{workspace}"))\n'
        "(deny network*)\n"
    )


def sandboxed_command(argv: list[str], policy: SandboxPolicy) -> list[str] | None:
    """Wrap argv in the platform sandbox, or return None (fail closed)."""
    profile = _sandbox_profile(policy)
    if profile is not None:
        return ["sandbox-exec", "-p", profile, *argv]
    if shutil.which("bwrap") is not None:
        workspace = str(policy.workspace or Path.cwd().resolve())
        command = [
            "bwrap",
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--chdir",
            workspace,
            "--bind",
            workspace,
            workspace,
        ]
        for root in policy.resolved_read_roots():
            command.extend(["--ro-bind", str(root), str(root)])
        return [*command, *argv]
    return None


def worker_command(argv: list[str], policy: SandboxPolicy) -> list[str]:
    """The Python worker argv, wrapped in the platform sandbox when it works.

    The worker enforces policy with CPython audit hooks and rlimits, which a
    C extension (numpy, pandas, pyarrow, h5py) walks straight past: it calls
    libc directly. The OS wrapper (seatbelt on macOS, bubblewrap on Linux) is
    the only layer that closes that hole, so the worker gets the same wrapper
    the shell backend already had.

    Opt-in (LOOM_SANDBOX_OS_WRAPPER=1), not default, and probed before use:
    the profile allows reads only under the policy roots, while a Python
    interpreter needs its own installation (stdlib, libpython, dyld cache).
    The probe runs /usr/bin/true, which does not touch those, so a host can
    pass the probe and still fail to start the worker. Until the profile is
    validated on a host where the wrapper actually runs, the default stays
    the audit-hook-only worker: a silent, unstartable sandbox would be worse
    than a documented gap.

    An explicit native decision (env "on", or the container backend) appends
    "--native" so the worker drops its process/native blocks. "auto" is not
    mirrored here: it depends on the wrapper probe, and the resolved answer
    travels through LOOM_SANDBOX_NATIVE_EXTENSIONS in the worker's environment
    (see SandboxedPython._start), which keeps this argv contract stable for the
    hosts that never opt in.
    """
    command = [*argv, NATIVE_FLAG] if policy.native_extensions is True else argv
    if os.environ.get(OS_WRAPPER_ENV, "0") != "1":
        return command
    wrapped = sandboxed_command(command, policy)
    if wrapped is None or not sandbox_available(policy):
        return command
    return wrapped


def sandbox_available(policy: SandboxPolicy) -> bool:
    """Whether the platform wrapper can actually run a trivial command."""
    key = str(policy.workspace)
    cached = _PLATFORM_PROBE.get(key)
    if cached is not None:
        return cached
    verdict = _probe_platform_wrapper(policy)
    _PLATFORM_PROBE[key] = verdict
    return verdict


def _probe_platform_wrapper(policy: SandboxPolicy) -> bool:
    argv = sandboxed_command(["/usr/bin/true"], policy)
    if argv is None:
        return False
    try:
        completed = subprocess.run(
            argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
            start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _native_flag(native: str | None) -> bool | None:
    """Translate the config spelling into the policy field.

    None (and "auto") means "let the policy resolve it": the environment or the
    backend answers, never this function. An unknown spelling is a config error,
    not a silent default — the two mistakes cost very different amounts.
    """
    if native is None:
        return None
    value = native.strip().lower()
    if value == "auto":
        return None
    if value == "on":
        return True
    if value == "off":
        return False
    raise ValueError(f"{NATIVE_ENV} must be one of {'/'.join(NATIVE_MODES)}, got {native!r}")


def sandbox_policy_for(
    *,
    read_roots: tuple[str | Path, ...] = (),
    workspace: str | Path | None = None,
    allow_shell: bool = False,
    memory_mb: int = 4096,
    packages: tuple[str, ...] = DEFAULT_SANDBOX_PACKAGES,
    native: str | None = None,
) -> SandboxPolicy:
    """Build a policy from app config without importing the server layer.

    ``native`` is the LoomConfig.sandbox_native spelling; None leaves the
    decision to the policy (env LOOM_SANDBOX_NATIVE, then the backend).
    """
    return SandboxPolicy(
        read_roots=tuple(Path(item) for item in read_roots),
        workspace=Path(workspace) if workspace is not None else None,
        allow_shell=allow_shell,
        memory_mb=memory_mb,
        packages=packages,
        native_extensions=_native_flag(native),
    )
