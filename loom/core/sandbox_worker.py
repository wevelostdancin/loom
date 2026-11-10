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
            if name in _BLOCKED_MODULES:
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
    # cache entries keeps the module block honest for user code; the objects
    # stay alive for the packages that already reference them.
    for name in [name for name in sys.modules if name.split(".")[0] in _BLOCKED_MODULES]:
        del sys.modules[name]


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
    _preload_scientific_stack(tuple(config.get("packages") or ()))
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
