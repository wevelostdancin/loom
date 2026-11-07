"""Run Python in the session sandbox: the general-purpose analysis escape hatch.

Registered pipelines cover known assays; real biomedical data often needs a
five-line pandas/statistics script. This tool gives the agent that capability
without giving it the host: the existing SandboxedPython worker runs the code
with read-only data roots, a private writable workspace, no network and no
process creation, and a timeout that kills the process group.

The REPL is persistent per session, so a follow-up call can use the variables
of the previous one (the BioMedAgent coder/executor loop, bounded by our
sandbox). Plots are written into the workspace as artifacts.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.core.execution import ExecutionContext, run_python_repl
from loom.core.sandbox import SandboxPolicy

__all__ = ["CodeTools", "RunPythonArgs"]

_MAX_CODE_CHARS = 200_000


class RunPythonArgs(ToolArgs):
    code: str
    timeout_s: int = 120


class CodeTools:
    """The persistent sandboxed REPL bound to one session workspace."""

    def __init__(self, *, policy: SandboxPolicy, workspace: str | Path) -> None:
        self._policy = policy
        self._workspace = Path(workspace).resolve()
        self._context: ExecutionContext | None = None

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="run_python",
                description=(
                    "Run Python in an isolated sandbox (pandas/numpy/matplotlib available). "
                    "Read the selected data and mounted roots; write only inside the session "
                    "workspace; no network, no subprocesses. Variables persist between calls."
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

    def run(self, args: Mapping[str, Any]) -> ToolResult:
        code = str(args.get("code") or "")
        if not code.strip():
            return ToolResult(ok=False, error="code is required")
        if len(code) > _MAX_CODE_CHARS:
            return ToolResult(ok=False, error=f"code is longer than {_MAX_CODE_CHARS} characters")
        timeout_s = max(5, min(int(args.get("timeout_s") or 120), 600))
        context = self._repl()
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
        for index, data in enumerate(context.plots, start=1):
            prefix = "data:image/png;base64,"
            if not data.startswith(prefix):
                continue
            try:
                payload = base64.b64decode(data[len(prefix) :], validate=True)
            except (binascii.Error, ValueError):
                continue
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"plot-{index}.png"
            path.write_bytes(payload)
            saved.append(path.relative_to(self._workspace).as_posix())
        context.plots.clear()
        return saved

    def close(self) -> None:
        """Stop the sandbox worker at the end of the drive."""
        if self._context is not None:
            self._context.close()
            self._context = None
