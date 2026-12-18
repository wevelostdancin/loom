"""Sandboxed Python worker (child process).

This file is executed by :mod:`loom.core.sandbox` as an isolated child:
- it keeps the REPL namespace across requests;
- it applies resource limits and an audit hook that confines file access to the
  session workspace and configured read-only roots, and denies network and
  process creation;
- it reports stdout, errors and matplotlib plots back over dedicated pipes.

The parent owns the protocol. User stdout is redirected to a buffer, so print
output cannot corrupt the JSON channel.
"""

from __future__ import annotations

import base64
import io
import json
import os
import sys
import traceback
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import CodeType, FrameType
from typing import Any

#: Hard bound on one execution's output. The tool returns everything up to this
#: bound; a longer one is cut here AND by the parent, and both cuts are named.
#: 1 MB must survive the response pipe and the JSON line intact.
MAX_OUTPUT_CHARS = 1_000_000
_STDOUT_CAP_CHARS = MAX_OUTPUT_CHARS + 1_000

#: Audit events that start a process or signal one. This is the Python-level
#: process block: without an OS boundary it is the only thing between
#: model-written code and the host, so it is relaxed only in native mode.
_PROCESS_EVENTS = frozenset(
    {
        "subprocess.Popen",
        "os.system",
        "os.exec",
        "os.execv",
        "os.execve",
        "os.execl",
        "os.execle",
        "os.execlp",
        "os.execlpe",
        "os.execvp",
        "os.execvpe",
        "os.spawn",
        "os.spawnv",
        "os.spawnve",
        "os.posix_spawn",
        "os.posix_spawnp",
        "os.fork",
        "os.forkpty",
        "os.kill",
        "os.killpg",
    }
)

#: Audit events that load or call native code. A C extension walks straight
#: past every Python-level check, so blocking it here only works while the
#: interpreter itself is the boundary (no wrapper, no container).
_NATIVE_EVENTS = frozenset({"ctypes.dlopen", "ctypes.dlsym", "ctypes.call_function"})

#: Network audit events. Never relaxed: an OS wrapper denies the network as
#: well, but two independent layers cost nothing and a forgotten rule is a
#: silent hole (the wrapper profile is configuration, not a proof).
_NET_EVENTS = frozenset(
    {
        "socket.__new__",
        "socket.connect",
        "socket.bind",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "urllib.Request",
        "http.client.connect",
        "ftplib.connect",
        "smtplib.connect",
        "telnetlib.Telnet.open",
    }
)

_BLOCKED_EVENTS = _PROCESS_EVENTS | _NATIVE_EVENTS | _NET_EVENTS

_BLOCKED_MODULES = frozenset(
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

#: Module roots native mode releases: the OS boundary already contains the
#: processes they spawn. concurrent.futures is absent on purpose — it is not
#: blocked in the first place, and a thread pool needs no relaxation.
_NATIVE_MODULES = frozenset({"multiprocessing", "asyncio"})


def _blocked_sets(native: bool) -> tuple[frozenset[str], frozenset[str]]:
    """The audit events and module roots this worker refuses.

    The split is the whole point of the native mode. Without an OS boundary
    the audit hook is the only layer between model-written code and the host,
    so process creation, native calls and the network stack are refused. With
    one (a container, or sandbox-exec/bwrap around the worker) the kernel
    contains the child, and the Python-level block would only break the
    scientific stack: joblib, asyncio-based clients and R bindings fork on
    their own. The network and the file rules are never relaxed.

    Pure and total, so the mode can be tested without starting a worker.
    """
    if not native:
        return _BLOCKED_EVENTS, _BLOCKED_MODULES
    return (
        _BLOCKED_EVENTS - _PROCESS_EVENTS - _NATIVE_EVENTS,
        _BLOCKED_MODULES - _NATIVE_MODULES,
    )


_SECRET_NAMES = frozenset(
    {
        ".env",
        ".env.local",
        ".env.production",
        "id_rsa",
        "id_ed25519",
        "auth.json",
        ".ssh",
        ".gnupg",
        ".aws",
    }
)

_WRITE_EVENTS = frozenset(
    {
        "os.remove",
        "os.rename",
        "os.replace",
        "os.mkdir",
        "os.rmdir",
        "os.symlink",
        "os.link",
        "os.truncate",
        "os.chmod",
        "os.chown",
        "os.utime",
    }
)


def _system_read_roots() -> tuple[Path, ...]:
    """The worker's own runtime roots; imports must stay readable.

    Mirrors loom.core.sandbox._system_read_roots but is computed on this side:
    in a container backend the parent's host paths do not exist, so the worker
    derives its own (the same set for the process backend — same interpreter).
    """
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


#: Frame namespaces that say nothing about the importer: this worker's own
#: code (the hook, the gate) and the import machinery. Identity, not names —
#: user code can rebind ``__name__``, it cannot become another module's dict.
_WORKER_GLOBALS = globals()
_MACHINERY_GLOBALS = tuple(
    module.__dict__
    for name in ("importlib._bootstrap", "importlib._bootstrap_external")
    if (module := sys.modules.get(name)) is not None
)

#: Module objects the import system executed, keyed by ``id(module.__dict__)``.
#: Trust is object identity, never a string: a module user code plants in
#: ``sys.modules`` — with a copied ``__spec__.origin`` or ``__file__`` — is not
#: one of these.
_TRUSTED_MODULES: dict[int, Any] = {}

#: Code objects the import system compiled for those modules, keyed the same.
#: A frame is installed code only when its code object is one of these: code a
#: user compiles, even with an installed filename, is a different object.
_TRUSTED_CODE: dict[int, frozenset[CodeType]] = {}

#: Non-zero while the import system's own load path (``_find_and_load``) is
#: executing. Machinery frames alone prove nothing: ``loader.exec_module(module)``
#: called by user code puts the same frames on the stack without any import
#: happening, so only this counter says a module body is being loaded.
_LOADING_DEPTH = 0

#: Roots user code may write to (the sandbox workspace, enforced by the audit
#: hook). A module whose origin lies there was authored inside the sandbox, so
#: it is user code even when the import system executed it like installed code.
_WRITABLE_ROOTS: tuple[Path, ...] = ()

#: ``ModuleSpec.origin`` values that name no file and cannot be authored here.
_NON_FILE_ORIGINS = frozenset({"built-in", "frozen"})


def _is_machinery_frame(frame: FrameType | None) -> bool:
    return frame is not None and any(
        frame.f_globals is machinery for machinery in _MACHINERY_GLOBALS
    )


def _module_owning(namespace: dict[str, Any]) -> Any | None:
    for module in tuple(sys.modules.values()):
        if module is not None and getattr(module, "__dict__", None) is namespace:
            return module
    return None


def _nested_code(code: CodeType) -> frozenset[CodeType]:
    """The code object and every code object nested in it.

    A module's top-level code object holds the code objects of the functions,
    classes and comprehensions it defines, so recording it covers the module
    body frame and the function frames the module later runs.
    """
    found: set[CodeType] = set()
    pending = [code]
    while pending:
        current = pending.pop()
        if current in found:
            continue
        found.add(current)
        pending.extend(const for const in current.co_consts if isinstance(const, CodeType))
    return frozenset(found)


def _remember_module_code(module: Any, code: CodeType) -> None:
    namespace = getattr(module, "__dict__", None)
    if not isinstance(namespace, dict):
        return
    _TRUSTED_MODULES[id(namespace)] = module
    _TRUSTED_CODE[id(namespace)] = _nested_code(code)


def _module_is_installed(module: Any) -> bool:
    """Whether the module was loaded from outside the sandbox's writable roots.

    The import system executes a module the user wrote into the workspace the
    same way it executes an installed one, so the origin is what separates them.
    It is the origin the loader reported for this module, compared against the
    roots the audit hook already enforces: user code cannot create a file
    outside them, so code from outside them was not authored here.
    """
    spec = getattr(module, "__spec__", None)
    origin = getattr(spec, "origin", None)
    if not isinstance(origin, str) or origin in _NON_FILE_ORIGINS:
        return True
    path = Path(origin)
    if not path.is_absolute():
        # A relative loader path resolves against the workspace, where user
        # code writes; it can never name installed code.
        return False
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        return False
    return not any(resolved == root or root in resolved.parents for root in _WRITABLE_ROOTS)


def _install_module_recorder(writable_roots: tuple[Path, ...]) -> None:
    """Record the (module, code) pairs the import system executes.

    The import system runs a module body through ``exec`` after putting the
    module in ``sys.modules``; that call, made from import machinery while the
    import system's own load path is active, is the only place where the pair is
    known to be the import system's own. Trust is then object identity: a module
    planted in ``sys.modules`` and a code object user code compiled are different
    objects, whatever strings they carry. ``writable_roots`` keeps code the
    sandbox user authored from being trusted as installed code.
    """
    global _WRITABLE_ROOTS
    _WRITABLE_ROOTS = tuple(Path(root).resolve(strict=False) for root in writable_roots)
    import builtins
    import importlib._bootstrap as bootstrap

    real_exec = builtins.exec
    real_find_and_load = bootstrap._find_and_load  # type: ignore[attr-defined]

    def guarded_find_and_load(name: str, import_: Any) -> Any:
        global _LOADING_DEPTH
        _LOADING_DEPTH += 1
        try:
            return real_find_and_load(name, import_)
        finally:
            _LOADING_DEPTH -= 1

    def recording_exec(
        source: Any,
        globals: dict[str, Any] | None = None,
        locals: dict[str, Any] | None = None,
        /,
    ) -> Any:
        caller = sys._getframe(1)
        if globals is None:
            # ``exec(code)`` runs in the caller's namespace; this wrapper's own
            # frame must not become that caller (scipy's module-level
            # ``exec('del ...')`` relies on it).
            globals = caller.f_globals
            if locals is None:
                locals = caller.f_locals
        elif (
            _LOADING_DEPTH
            and isinstance(source, CodeType)
            and isinstance(globals, dict)
            and _is_machinery_frame(caller)
            and _is_machinery_frame(caller.f_back)
        ):
            module = _module_owning(globals)
            if module is not None and _module_is_installed(module):
                _remember_module_code(module, source)
        return real_exec(source, globals, locals)

    bootstrap._find_and_load = guarded_find_and_load  # type: ignore[attr-defined]
    builtins.exec = recording_exec  # type: ignore[assignment]


def _frame_is_installed(frame: FrameType) -> bool:
    """Whether a frame runs installed code, not user code.

    Two identity checks: the frame's globals are the ``__dict__`` of a module
    the import system executed, and the frame's code object is one it compiled
    for that module. A module dict borrowed by ``exec(code, numpy.__dict__)``
    fails the second check for any code user code compiles (``compile``,
    ``code.replace``, ``exec`` of a string), and a module planted in
    ``sys.modules`` fails the first.
    """
    namespace = frame.f_globals
    module = _TRUSTED_MODULES.get(id(namespace))
    if module is None or getattr(module, "__dict__", None) is not namespace:
        return False
    codes = _TRUSTED_CODE.get(id(namespace))
    return codes is not None and frame.f_code in codes


def _importer_is_library() -> bool:
    """Whether the current import was issued by installed code, not user code.

    The audit hook and the import gate both need this: a blocked module may be
    imported again by a preloaded package (whose cache entry the preload drops),
    while user code must keep getting the module block. Frames of this worker
    and of the import machinery are transparent; the first other frame is the
    importer, and it is trusted only if it belongs to installed code. User code
    runs from ``<loom-sandbox>`` (or a workspace file), so it is not.
    """
    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        if frame.f_globals is _WORKER_GLOBALS or any(
            frame.f_globals is machinery for machinery in _MACHINERY_GLOBALS
        ):
            frame = frame.f_back
            continue
        return _frame_is_installed(frame)
    return True


def _purge_blocked_modules(blocked: frozenset[str] = _BLOCKED_MODULES) -> None:
    """Drop blocked modules the preload pulled in transitively.

    The audit hook only fires on imports that miss the cache, so a cached
    ``multiprocessing``/``urllib`` would make ``import multiprocessing`` succeed
    for user code. Installed library code may re-import them lazily
    (:func:`_importer_is_library`); user code cannot (:func:`_install_import_gate`).
    ``blocked`` is the mode's set (:func:`_blocked_sets`): in native mode
    ``multiprocessing``/``asyncio`` are allowed and must stay cached.
    """
    for name in [name for name in sys.modules if name.split(".")[0] in blocked]:
        del sys.modules[name]


def _install_import_gate(blocked: frozenset[str] = _BLOCKED_MODULES) -> None:
    """Keep the module block honest when a library re-imports a blocked module.

    After a preloaded package lazily imports ``multiprocessing``, the module is
    cached again and ``import multiprocessing`` would be a cache hit that never
    reaches the audit hook. Every ``import`` statement goes through
    ``builtins.__import__``, so the same rule is applied there as well.
    ``blocked`` is the mode's set, so the gate and the hook never disagree.
    """
    import builtins

    real_import = builtins.__import__

    def gated_import(
        name: str,
        globals: dict[str, Any] | None = None,
        locals: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        top = str(name).split(".", 1)[0]
        if level == 0 and top in blocked and not _importer_is_library():
            raise PermissionError(f"sandbox: module is blocked: {top}")
        return real_import(name, globals, locals, fromlist, level)

    builtins.__import__ = gated_import  # type: ignore[assignment]


class _Policy:
    def __init__(self, config: dict[str, Any]) -> None:
        self.read_roots = (
            tuple(Path(item).resolve(strict=False) for item in config.get("read_roots", []) if item)
            + _system_read_roots()
        )
        self.write_roots = tuple(
            Path(item).resolve(strict=False) for item in config.get("write_roots", []) if item
        )
        self.workspace = Path(config["workspace"]).resolve(strict=False)

    def _within(self, path: Path, roots: tuple[Path, ...]) -> bool:
        for root in roots:
            try:
                path.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    def _secret(self, path: Path) -> bool:
        return (
            any(part in _SECRET_NAMES for part in path.parts)
            or any(part.endswith(".db") for part in path.parts)
            or path.name.startswith(".env.")
        )

    def check_path(self, raw: Any, *, write: bool) -> None:
        if isinstance(raw, int):
            return
        try:
            path = Path(os.fsdecode(raw)).expanduser().resolve(strict=False)
        except (OSError, TypeError, ValueError):
            raise PermissionError(f"sandbox: invalid path {raw!r}") from None
        if self._secret(path):
            raise PermissionError(f"sandbox: secret path is not readable: {path}")
        if str(path) in {"/dev/null", "/dev/zero", "/dev/urandom"}:
            return
        if write:
            if not self._within(path, self.write_roots):
                raise PermissionError(f"sandbox: write outside the session workspace: {path}")
            return
        if not self._within(path, self.read_roots + self.write_roots):
            raise PermissionError(f"sandbox: read outside the allowed roots: {path}")


def _make_audit_hook(
    policy: _Policy,
    blocked_events: frozenset[str] = _BLOCKED_EVENTS,
    blocked_modules: frozenset[str] = _BLOCKED_MODULES,
) -> Callable[[str, tuple[Any, ...]], None]:
    """The hook that enforces the mode's blocks for user code.

    The sets are arguments rather than globals so the native decision is made
    once, in :func:`main`, and every layer of the worker (hook, import gate,
    cache purge) is guaranteed to use the same answer.
    """

    def hook(event: str, args: tuple[Any, ...]) -> None:
        if event in blocked_events:
            raise PermissionError(f"sandbox: operation is blocked: {event}")
        if event == "import":
            name = str(args[0]).split(".", 1)[0]
            if name in blocked_modules and not _importer_is_library():
                raise PermissionError(f"sandbox: module is blocked: {name}")
            return
        if event == "open":
            path = args[0] if args else None
            mode = args[1] if len(args) > 1 else None
            flags = args[2] if len(args) > 2 else 0
            write = False
            if isinstance(mode, str):
                write = any(flag in mode for flag in ("w", "a", "x", "+"))
            elif isinstance(flags, int):
                write = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND))
            policy.check_path(path, write=write)
            return
        if event in {"os.listdir", "os.scandir", "os.stat", "os.lstat"}:
            policy.check_path(args[0] if args else None, write=False)
            return
        if event == "os.chdir":
            policy.check_path(args[0] if args else None, write=False)
            return
        if event in {"os.symlink", "os.link"}:
            policy.check_path(args[0] if args else None, write=True)
            policy.check_path(args[1] if len(args) > 1 else None, write=True)
            return
        if event in _WRITE_EVENTS:
            for arg in args:
                policy.check_path(arg, write=True)
            return

    return hook


def _limit_resources(config: dict[str, Any]) -> None:
    try:
        import resource
    except ImportError:  # pragma: no cover - Windows
        return
    limits = (
        (resource.RLIMIT_CPU, int(config.get("cpu_seconds", 3600))),
        (resource.RLIMIT_AS, int(config.get("memory_mb", 4096)) * 1024 * 1024),
        (resource.RLIMIT_FSIZE, int(config.get("file_size_mb", 256)) * 1024 * 1024),
        (resource.RLIMIT_NOFILE, 512),
    )
    for kind, value in limits:
        try:
            _soft, hard = resource.getrlimit(kind)
            resource.setrlimit(kind, (min(value, hard), hard))
        except (ValueError, OSError):
            continue


class _CappedBuffer(io.StringIO):
    truncated = False

    def write(self, text: str) -> int:
        remaining = _STDOUT_CAP_CHARS - self.tell()
        if remaining <= 0:
            self.truncated = True
            return len(text)
        if len(text) > remaining:
            self.truncated = True
            text = text[:remaining]
        return super().write(text)


def _capture_plots() -> list[str]:
    try:
        import matplotlib.pyplot as plt
    except Exception:
        return []
    plots: list[str] = []
    try:
        for number in plt.get_fignums():
            figure = plt.figure(number)
            buffer = io.BytesIO()
            figure.savefig(buffer, format="png", dpi=150, bbox_inches="tight")
            plots.append("data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode())
            plt.close(figure)
    except Exception:
        pass
    return plots


def _respond(stream: Any, payload: dict[str, Any]) -> None:
    stream.write(json.dumps(payload, ensure_ascii=True) + "\n")
    stream.flush()


def _preload_scientific_stack(
    packages: tuple[str, ...], blocked: frozenset[str] = _BLOCKED_MODULES
) -> None:
    """Import C-extension libraries before the audit hook is installed.

    Their extension modules legitimately call ctypes.dlopen; importing them
    inside the sandbox would be indistinguishable from an escape. The set comes
    from config (spec §7.2). The worker is per-session, so the cost is paid once.
    """
    import importlib

    for name in packages:
        try:
            importlib.import_module(name)
        except Exception:
            continue
    # Some preloaded packages pull blocked modules in transitively
    # (scikit-learn → multiprocessing/asyncio, seaborn → urllib). Dropping the
    # cache entries keeps the module block honest for user code; installed
    # library code may import them again lazily, user code may not.
    _purge_blocked_modules(blocked)


#: Environment mirror of the --native flag: the process backend sets it from
#: the resolved policy, so a policy that answers "auto" through the wrapper
#: probe needs no argv change.
_NATIVE_ENV = "LOOM_SANDBOX_NATIVE_EXTENSIONS"

#: Argv flag for an explicit native decision (see loom.core.sandbox).
_NATIVE_FLAG = "--native"


def _native_requested() -> bool:
    """Whether the parent asked for native extensions.

    Two spellings because the flag belongs to the command line and the
    variable to the process environment: the process backend can use either
    (it sets both), while a launcher that builds its own argv (the container
    backend) can pass one without touching the other.
    """
    if _NATIVE_FLAG in sys.argv:
        return True
    return os.environ.get(_NATIVE_ENV, "") == "1"


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("sandbox worker: missing config path")
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    native = _native_requested()
    blocked_events, blocked_modules = _blocked_sets(native)
    _limit_resources(config)
    policy = _Policy(config)

    command_fd = int(config["command_fd"])
    response_fd = int(config["response_fd"])
    commands = os.fdopen(command_fd, "r", encoding="utf-8")
    responses = os.fdopen(response_fd, "w", encoding="utf-8")
    namespace: dict[str, Any] = {"__name__": "__loom_sandbox__", "__builtins__": __builtins__}
    # Ready is the cheap handshake, so the parent's short ready window cannot
    # expire while a cold install verifies the extension modules below. No
    # command is read before the preload returns (the loop starts after it), so
    # user code cannot run ahead of the environment it was promised.
    _respond(responses, {"ready": True, "pid": os.getpid()})
    # The recorder is told which roots user code can write to: a module the
    # sandbox user authored there must not be trusted as installed code.
    _install_module_recorder(policy.write_roots)
    _preload_scientific_stack(tuple(config.get("packages") or ()), blocked_modules)
    _install_import_gate(blocked_modules)
    sys.addaudithook(_make_audit_hook(policy, blocked_events, blocked_modules))
    os.chdir(policy.workspace)
    _respond(responses, {"preloaded": True})

    for line in commands:
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            _respond(
                responses, {"output": "Error: invalid sandbox protocol message", "exit_code": 1}
            )
            continue
        if message.get("shutdown"):
            break
        code = str(message.get("code") or "")
        # Each execution starts without blocked modules in the cache, so user
        # code never gets a cache hit for one a previous execution left behind.
        _purge_blocked_modules(blocked_modules)
        stdout = _CappedBuffer()
        stderr = _CappedBuffer()
        error: str | None = None
        try:
            with redirect_stdout(stdout), redirect_stderr(stderr):
                exec(compile(code, "<loom-sandbox>", "exec"), namespace)
        except BaseException as exc:
            error = f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=5)}"
            if isinstance(exc, PermissionError):
                error = str(exc)
        plots = _capture_plots()
        output = stdout.getvalue()
        if stderr.getvalue():
            output += ("\n" if output else "") + stderr.getvalue()
        if error is not None:
            output = f"Error: {error}\n{output}".rstrip()
        if stdout.truncated:
            output += "\n[stdout truncated: the execution produced too much output]"
        if len(output) > _STDOUT_CAP_CHARS:
            output = (
                output[:_STDOUT_CAP_CHARS]
                + f"\n[output truncated at {_STDOUT_CAP_CHARS:,} characters: the execution "
                "produced too much output]"
            )
        _respond(
            responses,
            {
                "output": output,
                "plots": plots,
                "exit_code": 1 if error is not None else 0,
            },
        )


if __name__ == "__main__":
    main()
