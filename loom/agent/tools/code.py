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
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from loom.agent.policy import EffectPolicy, PolicyDecision
from loom.agent.tools.base import (
    ToolArgs,
    ToolDispatcher,
    ToolEffect,
    ToolRegistry,
    ToolResult,
    ToolSpec,
)
from loom.core.execution import ExecutionContext, run_python_repl
from loom.core.sandbox import SandboxPolicy
from loom.execution.ptc_bridge import ToolBridge

__all__ = ["CodeTools", "RunPythonArgs"]

_MAX_CODE_CHARS = 200_000


class RunPythonArgs(ToolArgs):
    code: str
    timeout_s: int = 120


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
    ) -> None:
        self._policy = policy
        self._workspace = Path(workspace).resolve()
        # A shared context is the session kernel: run_python and the notebook
        # cells then see one namespace, and the notebook can call tools.<name>()
        # installed by the bridge. Without one, this tool owns its REPL.
        self._context: ExecutionContext | None = context
        self._owns_context = context is None
        self._bridge: ToolBridge | None = None
        # Monotonic across run_python calls: a saved plot is a frozen artifact.
        self._plot_index = 0
        if registry is not None:
            # PTC: tools.<name>(...) inside the code goes through the same
            # registry, dispatcher and effect policy as a direct tool call.
            channel_root = self._policy.workspace or self._workspace
            if self._policy.workspace is None:
                # The bridge channel must live inside the sandbox write root.
                self._policy = replace(self._policy, workspace=channel_root)
            self._bridge = ToolBridge(
                directory=channel_root,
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
                    "this REPL runs on the base environment - to use a package set from "
                    "ensure_environment, run its python through bash with env=<name>). "
                    "Read the selected data and mounted roots; write only inside the session "
                    "workspace; no network, no subprocesses. Variables persist between calls."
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

    def execution_context(self) -> ExecutionContext:
        """The namespace this tool runs in (shared with the notebook kernel)."""
        return self._repl()

    def prepare(self) -> str | None:
        """Start the tool bridge and install tools.* into the namespace.

        Returns the sandbox error, or None when the namespace is ready. The
        notebook kernel calls this before its first cell: a cell must be able
        to call tools.<name>() even when no run_python happened before it.
        """
        if self._bridge is None:
            return None
        self._bridge.start()
        self._bridge.begin_run()
        # The PTC bootstrap runs as its own execution so user code keeps exact
        # traceback line numbers; it is idempotent per worker.
        output = run_python_repl(self._bridge.preamble(), context=self._repl(), timeout_s=30)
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
        context = self._repl()
        bridge_error = self.prepare()
        if bridge_error is not None:
            return ToolResult(ok=False, error=f"tool bridge unavailable: {bridge_error}")
        output = run_python_repl(code, context=context, timeout_s=timeout_s)
        artifacts = self._save_plots(context)
        failed = output.startswith(("Error:", "ERROR:"))
        return ToolResult(
            ok=not failed,
            output=output,
            summary=(
                f"run_python: {len(output)} characters"
                + (f", {len(artifacts)} plot(s)" if artifacts else "")
            ),
            artifacts=tuple(artifacts),
            error=output if failed else None,
        )

    def _save_plots(self, context: ExecutionContext) -> list[str]:
        """Write captured base64 PNGs into the workspace and clear the buffer."""
        saved: list[str] = []
        directory = self._workspace / "plots"
        for data in context.plots:
            prefix = "data:image/png;base64,"
            if not data.startswith(prefix):
                continue
            try:
                payload = base64.b64decode(data[len(prefix) :], validate=True)
            except (binascii.Error, ValueError):
                continue
            directory.mkdir(parents=True, exist_ok=True)
            # The index never resets and never reuses a name: an earlier
            # ToolResult's reference must keep pointing at its own file.
            self._plot_index += 1
            path = directory / f"plot-{self._plot_index}.png"
            while path.exists():
                self._plot_index += 1
                path = directory / f"plot-{self._plot_index}.png"
            path.write_bytes(payload)
            saved.append(path.relative_to(self._workspace).as_posix())
        context.plots.clear()
        return saved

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
