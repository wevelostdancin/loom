"""The run_pipeline tool: launch a registered pipeline (spec §6).

The launcher is injected, so tests use a fake and the real wiring stays in
the runner service; inputs are confined to the session workspace.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from loom.agent.tools.base import ToolEffect, ToolRegistry, ToolResult, ToolSpec

__all__ = ["PipelineTools"]

#: (pipeline name, params, resolved inputs) -> run id
Launch = Callable[[str, Mapping[str, Any], Mapping[str, str]], str]


class PipelineTools:
    """run_pipeline bound to one set of known pipelines and one workspace."""

    def __init__(
        self,
        *,
        known_pipelines: set[str] | frozenset[str],
        workspace: str | Path,
        launch: Launch,
    ) -> None:
        self.pipelines = frozenset(known_pipelines)
        self.workspace = Path(workspace).resolve()
        self.launch = launch

    def _inputs(self, raw: Any) -> dict[str, str]:
        if raw is None:
            return {}
        if not isinstance(raw, Mapping):
            raise ValueError("inputs must be a mapping of name -> path")
        checked: dict[str, str] = {}
        for key, value in raw.items():
            if not isinstance(value, str) or not value:
                raise ValueError(f"input {key!r} must be a path string")
            candidate = Path(value)
            if not candidate.is_absolute():
                candidate = self.workspace / candidate
            resolved = candidate.resolve()
            if resolved != self.workspace and self.workspace not in resolved.parents:
                raise ValueError(f"input {key!r} is outside the workspace: {value!r}")
            if not resolved.exists():
                raise ValueError(f"input {key!r} does not exist: {value!r}")
            checked[str(key)] = str(resolved)
        return checked

    def run_pipeline(self, args: Mapping[str, Any]) -> ToolResult:
        name = args.get("pipeline")
        if not isinstance(name, str) or not name:
            return ToolResult(ok=False, error="pipeline is required")
        if name not in self.pipelines:
            return ToolResult(
                ok=False, error=f"unknown pipeline {name!r}: known {sorted(self.pipelines)}"
            )
        params = args.get("params") or {}
        if not isinstance(params, Mapping):
            return ToolResult(ok=False, error="params must be an object")
        try:
            inputs = self._inputs(args.get("inputs"))
        except ValueError as exc:
            return ToolResult(ok=False, error=str(exc))
        try:
            run_id = self.launch(name, dict(params), inputs)
        except Exception as exc:  # a queue/runner error is a result, not a crash
            return ToolResult(ok=False, error=f"launch failed: {exc}")
        return ToolResult(ok=True, output=f"запущен {name}, run_id={run_id}")

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="run_pipeline",
                description="Launch a registered pipeline on workspace inputs; returns a run id.",
                effect=ToolEffect.COMPUTE,
                run=self.run_pipeline,
                schema={
                    "pipeline": {"type": "string", "required": True},
                    "params": {"type": "object"},
                    "inputs": {"type": "object"},
                },
            )
        )
