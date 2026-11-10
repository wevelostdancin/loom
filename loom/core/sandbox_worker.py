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

MAX_OUTPUT_CHARS = 10_000
_STDOUT_CAP_CHARS = MAX_OUTPUT_CHARS * 4

_BLOCKED_EVENTS = frozenset(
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
        "ctypes.dlopen",
        "ctypes.dlsym",
        "ctypes.call_function",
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

_SECRET_NAMES = frozenset({".env", ".env.local", ".env.production", "id_rsa", "id_ed25519"})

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


def _install_module_recorder() -> None:
    """Record the (module, code) pairs the import system executes.

    The import system runs a module body through ``exec`` after putting the
    module in ``sys.modules``; that call, made from import machinery while the
    import system's own load path is active, is the only place where the pair is
    known to be the import system's own. Trust is then object identity: a module
    planted in ``sys.modules`` and a code object user code compiled are different
    objects, whatever strings they carry.
    """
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
            if module is not None:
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


def _purge_blocked_modules() -> None:
    """Drop blocked modules the preload pulled in transitively.

    The audit hook only fires on imports that miss the cache, so a cached
    ``multiprocessing``/``urllib`` would make ``import multiprocessing`` succeed
    for user code. Installed library code may re-import them lazily
    (:func:`_importer_is_library`); user code cannot (:func:`_install_import_gate`).
    """
    for name in [name for name in sys.modules if name.split(".")[0] in _BLOCKED_MODULES]:
        del sys.modules[name]


def _install_import_gate() -> None:
    """Keep the module block honest when a library re-imports a blocked module.

    After a preloaded package lazily imports ``multiprocessing``, the module is
    cached again and ``import multiprocessing`` would be a cache hit that never
    reaches the audit hook. Every ``import`` statement goes through
    ``builtins.__import__``, so the same rule is applied there as well.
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
        if level == 0 and top in _BLOCKED_MODULES and not _importer_is_library():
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
        return any(part in _SECRET_NAMES for part in path.parts) or path.name.startswith(".env.")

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


def _make_audit_hook(policy: _Policy) -> Callable[[str, tuple[Any, ...]], None]:
    def hook(event: str, args: tuple[Any, ...]) -> None:
        if event in _BLOCKED_EVENTS:
            raise PermissionError(f"sandbox: operation is blocked: {event}")
        if event == "import":
            name = str(args[0]).split(".", 1)[0]
            if name in _BLOCKED_MODULES and not _importer_is_library():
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


def _preload_scientific_stack(packages: tuple[str, ...]) -> None:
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
    _purge_blocked_modules()


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("sandbox worker: missing config path")
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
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
    _install_module_recorder()
    _preload_scientific_stack(tuple(config.get("packages") or ()))
    _install_import_gate()
    sys.addaudithook(_make_audit_hook(policy))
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
        _purge_blocked_modules()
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
        _respond(
            responses,
            {
                "output": output[: _STDOUT_CAP_CHARS + 500],
                "plots": plots,
                "exit_code": 1 if error is not None else 0,
            },
        )


if __name__ == "__main__":
    main()
