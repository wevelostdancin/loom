"""Code execution for the Loom agent (tech-spec §2.3 step 4, §3).

Ported from Biomni's agent/a1.py execute node and tool/support_tools.py
(run_python_repl and its private matplotlib helpers — stdlib + matplotlib only).

Markers: ``#!R`` → Rscript, ``#!BASH``/``#!CLI`` → bash, otherwise Python REPL.

Execution state (REPL namespace, captured plots) lives in per-session
:class:`ExecutionContext` instances (audit №2) instead of module globals.
"""

from __future__ import annotations

import base64
import io
import threading
import traceback
from collections.abc import Callable
from contextlib import redirect_stdout, suppress
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any

from loom.core.sandbox import (
    SandboxedPython,
    SandboxPolicy,
    SandboxStartError,
)
from loom.core.sandbox_container import DockerExecutor
from loom.core.utils import (
    clean_code_content,
    detect_code_language_and_tool,
    run_bash_script,
    run_r_code,
)

#: Hard bound on one execution's output: the tool returns everything up to this
#: bound, and only a pathological producer is cut. The cut is named in the text
#: (never silent); the provider budget still decides what the model sees.
MAX_OUTPUT_CHARS = 1_000_000

#: Buffer slightly above the bound so the truncation note is never itself cut.
#: An endless print loop must not grow the process until the OOM killer fires.
_STDOUT_CAP_CHARS = MAX_OUTPUT_CHARS + 1_000

_TOO_LONG_PREFIX = (
    f"The output is too long to be added to context. Here are the first "
    f"{MAX_OUTPUT_CHARS:,} characters; the source wrote more...\n"
)

#: Global lock serializing Python REPL executions (audit №2).
#:
#: stdout capture via ``redirect_stdout`` is process-global, so concurrent
#: Python executions must be serialized. MVP compromise: Python executions
#: from all sessions run one at a time; full stdout isolation requires a
#: process-based executor (v1.0). The lock is acquired with a timeout so a
#: hung timed-out execution never blocks the caller forever.
_EXEC_LOCK = threading.Lock()

#: Max seconds to wait for :data:`_EXEC_LOCK` before failing fast.
_EXEC_LOCK_TIMEOUT_S = 30.0

#: Context of the currently running Python execution. Safe as a module
#: global because Python executions are serialized by :data:`_EXEC_LOCK`
#: (matplotlib capture helpers route plots through it).
_current_context: ExecutionContext | None = None


class ExecutionContext:
    """Per-session execution state: REPL namespace + captured plots.

    Contexts are fully isolated: variables and plots from one context are
    invisible to another (audit №2). ``execute()`` without a ``context``
    creates a one-shot context (backward compatibility for tests/CLI).

    A context may run on another interpreter than this process — the python of
    a conda/pixi prefix built by ``ensure_environment``. ``bind_interpreter``
    sets it before the worker starts; a kernel that is already up keeps the
    interpreter it started with (see the method).
    """

    def __init__(
        self,
        sandbox_policy: SandboxPolicy | None = None,
        *,
        interpreter: str | Path | None = None,
    ) -> None:
        self.namespace: dict = {}
        self.plots: list[str] = []
        #: Set when an execution in this context timed out: its worker thread
        #: may still be running and mutating the namespace, so the context is
        #: "poisoned" and reset before the next execution.
        self.poisoned: bool = False
        self.sandbox_policy = sandbox_policy or SandboxPolicy()
        #: Interpreter the kernel runs on; None is this process's own python.
        self.interpreter: Path | None = (
            Path(interpreter).expanduser().resolve(strict=False) if interpreter else None
        )
        #: The environment name the interpreter came from (messages only).
        self.env_label: str | None = None
        self._sandbox: SandboxedPython | DockerExecutor | None = None

    def sandbox(self) -> SandboxedPython | DockerExecutor:
        """Lazily start the isolated worker for this context.

        The policy's backend picks the executor (Task 10): the process worker
        or the docker container sandbox. Both speak the same run() contract.
        """
        if self._sandbox is None:
            if self.sandbox_policy.backend == "container":
                self._sandbox = DockerExecutor(self.sandbox_policy)
            else:
                self._sandbox = SandboxedPython(self.sandbox_policy, interpreter=self.interpreter)
        return self._sandbox

    def bind_interpreter(
        self, interpreter: str | Path | None, *, label: str | None = None
    ) -> str | None:
        """Point the kernel at an interpreter before its first execution.

        One kernel serves the whole session (run_python and the notebook cells
        share it), so switching interpreters after it started would silently
        throw away every variable the agent already defined. This refuses that
        and says why; the interpreter is only chosen while no worker is up
        (a worker killed by a timeout counts as gone — its namespace went with
        it).

        Args:
            interpreter: Path of the interpreter to run the kernel on; None is
                this process's own python.
            label: Environment name for the error message and the summary.

        Returns:
            None when the kernel now runs on ``interpreter``, else the error
            to hand back to the model (nothing was restarted).
        """
        target = Path(interpreter).expanduser().resolve(strict=False) if interpreter else None
        if target == self.interpreter:
            if label is not None:
                self.env_label = label
            return None
        current = self.env_label or (
            "the base interpreter" if self.interpreter is None else str(self.interpreter)
        )
        requested = label or str(target)
        if self._sandbox is not None:
            return (
                f"this session kernel already runs on {current}: switching it to {requested} "
                "would lose every variable it holds, so nothing was restarted. Start a new "
                "session for that environment, or run its python through bash with env=<name>"
            )
        if not self.sandbox_policy.enabled:
            return (
                "the sandbox is disabled (LOOM_SANDBOX=0), so code runs in this process and "
                f"cannot use the interpreter of {requested}; enable the sandbox, or run that "
                "environment through bash with env=<name>"
            )
        if target is not None and self.sandbox_policy.backend != "process":
            return (
                f"the {self.sandbox_policy.backend} sandbox backend runs code in its own image, "
                f"so the interpreter of {requested} is not reachable there; use the process "
                "backend, or run that environment through bash with env=<name>"
            )
        self.interpreter = target
        self.env_label = label
        return None

    def set_sandbox_policy(self, policy: SandboxPolicy) -> None:
        """Attach a policy before the first execution starts a worker."""
        if self._sandbox is not None:
            self._sandbox.close()
            self._sandbox = None
        self.sandbox_policy = policy

    def reset(self) -> None:
        """Drop all state (recreates a poisoned context in place)."""
        if self._sandbox is not None:
            self._sandbox.close()
            self._sandbox = None
        self.namespace = {}
        self.plots = []
        self.poisoned = False

    def close(self) -> None:
        """Stop the worker process and release its pipes."""
        self.reset()

    def __del__(self) -> None:  # pragma: no cover - defensive finalizer
        with suppress(Exception):
            self.close()


@dataclass
class ExecutionResult:
    """Result of a single code execution.

    Attributes:
        output: Captured stdout (full up to :data:`MAX_OUTPUT_CHARS`; a cut is named).
        plots: Base64-encoded PNG plots (``data:image/png;base64,...``).
        exit_code: 0 on success, 1 on error/timeout.
        error: Error message if the execution failed, else None.

    """

    output: str
    plots: list[str] = field(default_factory=list)
    exit_code: int = 0
    error: str | None = None


class _CappedStdout(StringIO):
    """StringIO that silently drops output past a hard cap (OOM guard)."""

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


def run_python_repl(
    command: str, context: ExecutionContext | None = None, timeout_s: int = 600
) -> str:
    """Execute Python code in a persistent environment and return the output.

    Variables defined in one execution remain available in subsequent
    executions within the same :class:`ExecutionContext`. Without a
    ``context`` a fresh one-shot context is used.

    With the sandbox enabled (the default) the namespace lives in an isolated
    child process; a timeout kills the worker and its process group. The legacy
    in-process path is used only when ``LOOM_SANDBOX=0`` (explicit local
    escape hatch); that path is serialized by a module-level lock.

    Args:
        command: Python source code to execute.
        context: Execution context providing the namespace and plot buffer;
            ``None`` → a new one-shot context.
        timeout_s: Wall-clock cap for this execution.

    Returns:
        Captured stdout, or an ``Error: ...`` message on failure.

    """
    if context is None:
        context = ExecutionContext()
    command = command.strip("`").strip()

    if context.sandbox_policy.enabled:
        try:
            response = context.sandbox().run(command, timeout_s=timeout_s)
        except SandboxStartError as exc:
            return f"Error: sandbox unavailable: {exc}"
        if response.timed_out:
            context.poisoned = True
        if response.plots:
            for plot in response.plots:
                if plot not in context.plots:
                    context.plots.append(plot)
        return response.output

    if not _EXEC_LOCK.acquire(timeout=_EXEC_LOCK_TIMEOUT_S):
        return (
            "Error: another Python execution is still running "
            "(a previous execution timed out or is in progress)"
        )
    try:
        mystdout = _CappedStdout()
        global _current_context
        _current_context = context
        try:
            with redirect_stdout(mystdout):
                # Apply matplotlib monkey patches before execution
                _apply_matplotlib_patches()
                exec(command, context.namespace)
            output = mystdout.getvalue()
        except Exception as e:
            # Keep what was printed before the failure and add a traceback:
            # the self-correction loop is the product, and a bare error string
            # leaves the model guessing.
            output = f"Error: {e!r}\n{traceback.format_exc(limit=5)}\n{mystdout.getvalue()}"
        finally:
            _current_context = None
    finally:
        _EXEC_LOCK.release()
    if mystdout.truncated:
        output += "\n[stdout truncated: the execution produced too much output]"
    return output


def _capture_matplotlib_plots() -> None:
    """Capture any matplotlib plots generated during execution as base64 PNG.

    Plots land in the context of the running execution
    (:data:`_current_context` — valid because Python executions are
    serialized by :data:`_EXEC_LOCK`).
    """
    context = _current_context
    if context is None:
        return
    try:
        import matplotlib.pyplot as plt

        if plt.get_fignums():
            for fig_num in plt.get_fignums():
                fig = plt.figure(fig_num)

                buffer = io.BytesIO()
                fig.savefig(buffer, format="png", dpi=150, bbox_inches="tight")
                buffer.seek(0)

                image_data = base64.b64encode(buffer.getvalue()).decode("utf-8")
                plot_data = f"data:image/png;base64,{image_data}"

                if plot_data not in context.plots:
                    context.plots.append(plot_data)

                plt.close(fig)
    except ImportError:
        # matplotlib not available
        pass
    except Exception as e:
        print(f"Warning: Could not capture matplotlib plots: {e}")


def _apply_matplotlib_patches() -> None:
    """Monkey-patch matplotlib show/savefig to automatically capture plots."""
    try:
        import matplotlib.pyplot as plt

        if hasattr(plt, "_loom_patched"):
            return

        original_show = plt.show
        original_savefig = plt.savefig

        def show_with_capture(*args: Any, **kwargs: Any) -> Any:
            _capture_matplotlib_plots()
            print("Plot generated and displayed")
            return original_show(*args, **kwargs)

        def savefig_with_capture(*args: Any, **kwargs: Any) -> Any:
            filename = args[0] if args else kwargs.get("fname", "unknown")
            result = original_savefig(*args, **kwargs)
            _capture_matplotlib_plots()
            print(f"Plot saved to: {filename}")
            return result

        plt.show = show_with_capture
        plt.savefig = savefig_with_capture
        plt._loom_patched = True
    except ImportError:
        pass
    except Exception as e:
        print(f"Warning: Could not apply matplotlib patches: {e}")


def _is_error(result: str) -> bool:
    """Heuristic: runner helpers report failures as Error/ERROR strings."""
    return result.startswith(("Error", "ERROR")) or "timed out" in result


def execute(
    code: str, timeout_s: int = 600, context: ExecutionContext | None = None
) -> ExecutionResult:
    """Execute a code block, dispatching by language marker.

    Markers: ``#!R`` → Rscript, ``#!BASH``/``#!CLI`` → bash, otherwise Python
    (persistent REPL with matplotlib plot capture).

    Args:
        code: Source code, optionally prefixed with a language marker.
        timeout_s: Execution timeout in seconds. For bash/R this is a real
            subprocess timeout (the process is killed); for Python it bounds
            the wait, while the timed-out thread keeps running in the
            background (see :func:`run_with_timeout`).
        context: Python execution context (namespace + plots); ``None`` → a
            new one-shot context. Bash/R executions are subprocess-based and
            ignore the context.

    Returns:
        ExecutionResult with the full output up to :data:`MAX_OUTPUT_CHARS`
        (a longer one is cut and the cut is named), captured plots (Python
        only), exit code and error message.

    """
    language, _tool_name = detect_code_language_and_tool(code)
    own_context = context is None
    if context is None:
        context = ExecutionContext()

    if language == "r":
        r_code = clean_code_content(code.strip(), "r")
        # subprocess timeout is real (kills the process group).
        result = run_r_code(
            r_code,
            timeout_s=timeout_s,
            policy=context.sandbox_policy if context is not None else None,
        )
        plots: list[str] = []
    elif language == "bash":
        bash_code = clean_code_content(code.strip(), "bash")
        result = run_bash_script(
            bash_code,
            timeout_s=timeout_s,
            policy=context.sandbox_policy if context is not None else None,
        )
        plots = []
    else:
        if context is None:
            context = ExecutionContext()
        elif context.poisoned:
            # A previous execution in this context timed out; its thread may
            # still be mutating the namespace — start clean (audit №2).
            context.reset()
        result = run_python_repl(code, context, timeout_s=timeout_s)
        if isinstance(result, str) and "timed out" in result:
            context.poisoned = True
        plots = list(context.plots)

    output = result if isinstance(result, str) else str(result)

    error: str | None = None
    exit_code = 0
    if _is_error(output):
        error = output
        exit_code = 1

    if len(output) > MAX_OUTPUT_CHARS:
        output = _TOO_LONG_PREFIX + output[:MAX_OUTPUT_CHARS]

    if own_context:
        # A one-shot execution must not leave a sandbox process behind; a
        # persistent context is owned by the caller and closed explicitly.
        context.close()
    return ExecutionResult(output=output, plots=plots, exit_code=exit_code, error=error)


def make_execute_fn(
    session_id: str,
    contexts: dict[str, ExecutionContext] | None = None,
    *,
    sandbox_policy: SandboxPolicy | None = None,
) -> Callable[[str, int], ExecutionResult]:
    """Build a per-session ``execute_fn`` with an isolated execution context.

    The returned callable keeps the graph signature ``(code, timeout_s) ->
    ExecutionResult`` while every session gets its own
    :class:`ExecutionContext` (namespace + plots), stored in ``contexts``
    under ``session_id`` when provided (audit №2: no cross-session leaks).

    Args:
        session_id: Session identifier (key in ``contexts``).
        contexts: Optional shared ``session_id → ExecutionContext`` registry
            owned by the caller (e.g. ``SessionRunnerService``), which can
            drop entries on terminal session status.

    Returns:
        An ``(code, timeout_s) -> ExecutionResult`` callable.

    """

    def _execute(code: str, timeout_s: int = 600) -> ExecutionResult:
        if contexts is None:
            context = ExecutionContext(sandbox_policy=sandbox_policy)
        else:
            context = contexts.setdefault(
                session_id, ExecutionContext(sandbox_policy=sandbox_policy)
            )
            if sandbox_policy is not None:
                context.set_sandbox_policy(sandbox_policy)
        return execute(code, timeout_s=timeout_s, context=context)

    return _execute
