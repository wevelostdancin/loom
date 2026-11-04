"""The run_pipeline tool: launch a registered pipeline (spec §6).

The launcher is injected, so tests use a fake and the real wiring stays in
the runner service; inputs are confined to the session workspace.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from loom.agent.tools.base import ToolEffect, ToolRegistry, ToolResult, ToolSpec

__all__ = ["PipelineTools"]

#: (pipeline name, params, resolved inputs) -> run id
Launch = Callable[[str, Mapping[str, Any], Mapping[str, str]], str]
#: run id -> object with status/exit_code/error (or None when unknown)
StatusOf = Callable[[str], Any]
LogsOf = Callable[[str], str]

_TERMINAL = frozenset({"done", "failed", "cancelled"})
_MAX_LOG_CHARS = 20_000


class PipelineTools:
    """run_pipeline bound to one set of known pipelines and one workspace."""

    def __init__(
        self,
        *,
        known_pipelines: set[str] | frozenset[str],
        workspace: str | Path,
        launch: Launch,
        status_of: StatusOf | None = None,
        logs_of: LogsOf | None = None,
    ) -> None:
        self.pipelines = frozenset(known_pipelines)
        self.workspace = Path(workspace).resolve()
        self.launch = launch
        self.status_of = status_of
        self.logs_of = logs_of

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

    def wait_run(self, args: Mapping[str, Any]) -> ToolResult:
        run_id = args.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            return ToolResult(ok=False, error="run_id is required")
        if self.status_of is None:
            return ToolResult(ok=False, error="run tracking is not configured")
        raw_timeout = args.get("timeout_s", 30)
        timeout = min(float(raw_timeout), 120.0) if isinstance(raw_timeout, int | float) else 30.0
        deadline = time.monotonic() + max(timeout, 0.0)
        while True:
            state = self.status_of(run_id)
            if state is None:
                return ToolResult(ok=False, error=f"unknown run id {run_id!r}")
            status = getattr(state, "status", "running")
            if status in _TERMINAL:
                error = getattr(state, "error", None)
                if status != "done" and error:
                    return ToolResult(ok=False, error=f"run {run_id} {status}: {error}")
                return ToolResult(ok=True, output=f"run {run_id}: {status}")
            if time.monotonic() >= deadline:
                return ToolResult(ok=False, error=f"timeout: run {run_id} is still {status}")
            time.sleep(0.05)

    def read_logs(self, args: Mapping[str, Any]) -> ToolResult:
        run_id = args.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            return ToolResult(ok=False, error="run_id is required")
        if self.logs_of is None:
            return ToolResult(ok=False, error="run logs are not configured")
        text = self.logs_of(run_id)
        if len(text) > _MAX_LOG_CHARS:
            text = text[-_MAX_LOG_CHARS:]
        return ToolResult(ok=True, output=text)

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
        if self.status_of is not None:
            registry.register(
                ToolSpec(
                    name="wait_run",
                    description="Wait until a launched run is done or failed (bounded timeout).",
                    effect=ToolEffect.READ,
                    run=self.wait_run,
                    schema={
                        "run_id": {"type": "string", "required": True},
                        "timeout_s": {"type": "number"},
                    },
                )
            )
        if self.logs_of is not None:
            registry.register(
                ToolSpec(
                    name="read_logs",
                    description="Read the tail of a run's log.",
                    effect=ToolEffect.READ,
                    run=self.read_logs,
                    schema={"run_id": {"type": "string", "required": True}},
                )
            )
