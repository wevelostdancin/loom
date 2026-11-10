"""Run Python in the session sandbox: the general-purpose analysis escape hatch.

Registered pipelines cover known assays; real biomedical data often needs a
five-line pandas/statistics script. This tool gives the agent that capability
without giving it the host: the existing SandboxedPython worker runs the code
with read-only data roots, a private writable workspace, no network and no
process creation, and a timeout that kills the process group.

The REPL is persistent per session, so a follow-up call can use the variables
of the previous one (the BioMedAgent coder/executor loop, bounded by our
sandbox). Plots are written into the workspace as artifacts.

With a registry attached the code may also call the agent's other tools as
`tools.<name>(**kwargs)` — programmatic tool calling (spec §3.3), dispatched
on the host through the same dispatcher and effect policy (see
loom.execution.ptc_bridge).
"""

from __future__ import annotations

import base64
import binascii
import shutil
import struct
import uuid
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from pydantic import Field

from loom.agent.policy import EffectPolicy, PolicyDecision
from loom.agent.tools.base import (
    ImageRef,
    ToolArgs,
    ToolDispatcher,
    ToolEffect,
    ToolRegistry,
    ToolResult,
    ToolSpec,
)
from loom.agent.tools.environments import (
    ENVIRONMENT_NOT_FOUND,
    environment_prefix,
    resolve_env_argument,
)
from loom.core.execution import ExecutionContext, run_python_repl
from loom.core.sandbox import SandboxPolicy
from loom.execution.ptc_bridge import ToolBridge

__all__ = [
    "ENVIRONMENT_HAS_NO_PYTHON",
    "ENVIRONMENT_KERNEL_CONFLICT",
    "CodeTools",
    "RunPythonArgs",
    "png_dimensions",
    "resolve_kernel_environment",
    "write_plot",
]

_MAX_CODE_CHARS = 200_000

#: The environment exists, but its prefix holds no python to run a kernel on.
ENVIRONMENT_HAS_NO_PYTHON = "environment_has_no_python"
#: The session kernel is already up on another interpreter (never restarted).
ENVIRONMENT_KERNEL_CONFLICT = "environment_kernel_conflict"

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def resolve_kernel_environment(
    env_root: str | Path | None, raw: object
) -> tuple[str | None, str | None, str | None]:
    """The (python, error_code, error) of a kernel env=<name> argument.

    Shared by run_python and notebook_run so both accept and refuse the same
    names: an empty argument means the base interpreter, an unknown name is
    the refusal bash and run_tool already give, and an environment without a
    python is its own error. A kernel never falls back to the base
    interpreter behind the agent's back: the packages it asked for would
    silently not be there.
    """
    name = str(raw or "").strip()
    if not name:
        return None, None, None
    env_dir, error = resolve_env_argument(env_root, name)
    if error is not None:
        return None, ENVIRONMENT_NOT_FOUND, error
    if env_dir is None:
        return None, None, None
    try:
        prefix = environment_prefix(env_dir)
    except ValueError as exc:
        return None, ENVIRONMENT_HAS_NO_PYTHON, f"environment {env_dir.name!r}: {exc}"
    for candidate in ("python", "python3"):
        binary = prefix / "bin" / candidate
        if binary.is_file():
            return str(binary), None, None
    return (
        None,
        ENVIRONMENT_HAS_NO_PYTHON,
        f"environment {env_dir.name!r} has no python in {prefix / 'bin'}: add python to "
        "its package set with ensure_environment, or run it through bash with env=<name>",
    )


def png_dimensions(payload: bytes) -> tuple[int, int] | None:
    """The (width, height) an IHDR chunk declares, or None for other bytes."""
    if len(payload) < 24 or not payload.startswith(_PNG_SIGNATURE) or payload[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", payload[16:24])
    return width, height


def write_plot(workspace: Path, stem: str, index: int, payload: bytes) -> tuple[ImageRef, int]:
    """Write one PNG into <workspace>/plots and describe it for the model.

    The index never resets and never reuses a name (an earlier ToolResult's
    reference must keep pointing at its own file), so a name a previous
    session left in the workspace is skipped. Returns the image and the
    index actually used.
    """
    directory = workspace / "plots"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{stem}-{index}.png"
    while path.exists():
        index += 1
        path = directory / f"{stem}-{index}.png"
    path.write_bytes(payload)
    size = png_dimensions(payload)
    return (
        ImageRef(
            path=path.relative_to(workspace).as_posix(),
            media_type="image/png",
            width=size[0] if size else None,
            height=size[1] if size else None,
        ),
        index,
    )


class RunPythonArgs(ToolArgs):
    code: str
    timeout_s: int = 120
    env: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description=(
            "Optional ensure_environment name: run this code on that environment's python "
            "instead of the base interpreter. The session kernel starts on it and keeps it; "
            "a kernel already up on another interpreter is an error, not a silent restart."
        ),
    )


class CodeTools:
    """The persistent sandboxed REPL bound to one session workspace."""

    def __init__(
        self,
        *,
        policy: SandboxPolicy,
        workspace: str | Path,
        registry: ToolRegistry | None = None,
        dispatcher: ToolDispatcher | None = None,
        effect_policy: EffectPolicy | None = None,
        on_tool_call: Callable[[str, Mapping[str, Any], str, bool], None] | None = None,
        on_approval: (
            Callable[[str, Mapping[str, Any], str | None, PolicyDecision], bool] | None
        ) = None,
        context: ExecutionContext | None = None,
        env_root: str | Path | None = None,
    ) -> None:
        self._policy = policy
        self._workspace = Path(workspace).resolve()
        # Where ensure_environment puts its prefixes; without it env=<name>
        # has nothing to resolve and says so instead of using the base python.
        self._env_root = Path(env_root).expanduser() if env_root is not None else None
        # A shared context is the session kernel: run_python and the notebook
        # cells then see one namespace, and the notebook can call tools.<name>()
        # installed by the bridge. Without one, this tool owns its REPL.
        self._context: ExecutionContext | None = context
        self._owns_context = context is None
        self._bridge: ToolBridge | None = None
        # The per-tool directory the PTC channel lives in (created by the
        # bridge's start, removed by close).
        self._channel_root: Path | None = None
        # Monotonic across run_python calls: a saved plot is a frozen artifact.
        self._plot_index = 0
        if registry is not None:
            # PTC: tools.<name>(...) inside the code goes through the same
            # registry, dispatcher and effect policy as a direct tool call.
            sandbox_root = self._policy.workspace or self._workspace
            if self._policy.workspace is None:
                # The bridge channel must live inside the sandbox write root.
                self._policy = replace(self._policy, workspace=sandbox_root)
            # One channel per tool: two kernels in one workspace (a session REPL
            # and its notebook kernels, or two sessions) would otherwise share
            # the request/reply FIFOs and answer each other's calls. The bridge
            # appends its own ".loom-ptc" name, so the FIFOs sit one level below
            # this per-tool directory.
            self._channel_root = Path(sandbox_root) / ".loom-ptc" / uuid.uuid4().hex
            self._bridge = ToolBridge(
                directory=self._channel_root,
                registry=registry,
                dispatcher=dispatcher,
                effect_policy=effect_policy,
                on_tool_call=on_tool_call,
                # The HITL seam: the host may block this call until a human
                # answers, and the sandbox keeps its namespace while it waits.
                on_approval=on_approval,
                exclude=frozenset({"run_python"}),
            )

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="run_python",
                description=(
                    "Run Python in the session sandbox (pandas/numpy/matplotlib available; "
                    "the kernel runs on the base environment, or on the python of an "
                    "ensure_environment prefix when env=<name> names one). "
                    "Read the selected data and mounted roots; write only inside the session "
                    "workspace; no network, no subprocesses. Variables persist between calls, "
                    "and the figures the code draws come back as images."
                    + (
                        " Other agent tools are callable from inside the code as "
                        "tools.<name>(**kwargs), each returning the tool's observation."
                        if self._bridge is not None
                        else ""
                    )
                ),
                effect=ToolEffect.COMPUTE,
                args_model=RunPythonArgs,
                run=self.run,
            )
        )

    def _repl(self) -> ExecutionContext:
        if self._context is None:
            self._context = ExecutionContext(self._policy)
        return self._context

    def _bind_env(self, raw: object) -> ToolResult | None:
        """Run the session kernel on env=<name>, or answer the refusal.

        The kernel is chosen once per session: a second, different env is an
        error rather than a restart that would drop the variables the agent
        already holds (see ExecutionContext.bind_interpreter).
        """
        python, error_code, error = resolve_kernel_environment(self._env_root, raw)
        if error is not None:
            return ToolResult(ok=False, error_code=error_code, error=f"run_python: {error}")
        if python is None:
            return None
        conflict = self._repl().bind_interpreter(python, label=str(raw or "").strip())
        if conflict is not None:
            return ToolResult(
                ok=False, error_code=ENVIRONMENT_KERNEL_CONFLICT, error=f"run_python: {conflict}"
            )
        return None

    def execution_context(self) -> ExecutionContext:
        """The namespace this tool runs in (shared with the notebook kernel)."""
        return self._repl()

    def prepare(self, context: ExecutionContext | None = None) -> str | None:
        """Start the tool bridge and install tools.* into one kernel.

        Args:
            context: The kernel to install into: the session REPL by default,
                or a notebook's own kernel. Notebooks no longer share the REPL
                (one notebook's variables must not leak into another's), so the
                bootstrap is installed once per kernel. The bridge itself is
                shared: Python executions are serialized by the global exec
                lock, so two kernels are never inside a tools.* call at once.

        Returns:
            The sandbox error, or None when the namespace is ready.
        """
        if self._bridge is None:
            return None
        self._bridge.start()
        self._bridge.begin_run()
        # The PTC bootstrap runs as its own execution so user code keeps exact
        # traceback line numbers; it is idempotent per worker.
        target = context if context is not None else self._repl()
        output = run_python_repl(self._bridge.preamble(), context=target, timeout_s=30)
        if output.startswith(("Error:", "ERROR:")):
            return output
        return None

    def run(self, args: Mapping[str, Any]) -> ToolResult:
        code = str(args.get("code") or "")
        if not code.strip():
            return ToolResult(ok=False, error="code is required")
        if len(code) > _MAX_CODE_CHARS:
            return ToolResult(ok=False, error=f"code is longer than {_MAX_CODE_CHARS} characters")
        timeout_s = max(5, min(int(args.get("timeout_s") or 120), 600))
        env_error = self._bind_env(args.get("env"))
        if env_error is not None:
            return env_error
        context = self._repl()
        bridge_error = self.prepare()
        if bridge_error is not None:
            return ToolResult(ok=False, error=f"tool bridge unavailable: {bridge_error}")
        output = run_python_repl(code, context=context, timeout_s=timeout_s)
        images = self._save_plots(context)
        failed = output.startswith(("Error:", "ERROR:"))
        return ToolResult(
            ok=not failed,
            output=output,
            summary=(
                f"run_python: {len(output)} characters"
                + (f", {len(images)} plot(s)" if images else "")
            ),
            artifacts=tuple(image.path for image in images),
            images=tuple(images),
            error=output if failed else None,
        )

    def _save_plots(self, context: ExecutionContext) -> list[ImageRef]:
        """Write captured base64 PNGs into the workspace and clear the buffer.

        A saved plot is both an artifact and an image: the model gets the file
        it can be shown, not just the sentence "1 plot(s)".
        """
        images: list[ImageRef] = []
        for data in context.plots:
            prefix = "data:image/png;base64,"
            if not data.startswith(prefix):
                continue
            try:
                payload = base64.b64decode(data[len(prefix) :], validate=True)
            except (binascii.Error, ValueError):
                continue
            image, self._plot_index = write_plot(
                self._workspace, "plot", self._plot_index + 1, payload
            )
            images.append(image)
        context.plots.clear()
        return images

    def close(self) -> None:
        """Stop the sandbox worker at the end of the drive.

        A shared context belongs to the session, not to this tool: the caller
        that created it closes it after every consumer is done.
        """
        if self._context is not None and self._owns_context:
            self._context.close()
            self._context = None
        if self._bridge is not None:
            self._bridge.close()
            # The bridge removes its own channel directory; the per-tool parent
            # goes too, so a closed tool leaves no empty tree behind.
            if self._channel_root is not None:
                shutil.rmtree(self._channel_root, ignore_errors=True)
