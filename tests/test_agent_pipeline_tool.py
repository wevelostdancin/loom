"""run_pipeline tool over an injected runner (docs/agent-auto.md §6)."""

from __future__ import annotations

from pathlib import Path

from loom.agent.tools.base import ToolRegistry
from loom.agent.tools.pipeline import PipelineTools


def make(tmp_path: Path, launches: list[dict]) -> ToolRegistry:
    registry = ToolRegistry()
    tools = PipelineTools(
        known_pipelines={"qc-fastq", "bacass"},
        workspace=tmp_path,
        launch=lambda name, params, inputs: (
            launches.append({"pipeline": name, "params": params, "inputs": inputs}) or "run-42"
        ),
    )
    tools.register(registry)
    return registry


def test_run_pipeline_forwards_the_manifest_and_returns_the_run_id(tmp_path: Path) -> None:
    launches: list[dict] = []
    registry = make(tmp_path, launches)

    result = registry.get("run_pipeline").run(
        {"pipeline": "bacass", "params": {"assembler": "unicycler"}}
    )

    assert result.ok
    assert "run-42" in result.output
    assert launches == [{"pipeline": "bacass", "params": {"assembler": "unicycler"}, "inputs": {}}]


def test_unknown_pipeline_is_refused_and_nothing_launches(tmp_path: Path) -> None:
    launches: list[dict] = []
    registry = make(tmp_path, launches)

    result = registry.get("run_pipeline").run({"pipeline": "ghost"})

    assert result.ok is False
    assert "ghost" in (result.error or "")
    assert launches == []


def test_inputs_outside_the_workspace_are_refused(tmp_path: Path) -> None:
    launches: list[dict] = []
    registry = make(tmp_path, launches)

    result = registry.get("run_pipeline").run(
        {"pipeline": "bacass", "inputs": {"input": "/etc/passwd"}}
    )

    assert result.ok is False
    assert launches == []


def test_launch_failure_is_reported_not_raised(tmp_path: Path) -> None:
    registry = ToolRegistry()
    PipelineTools(
        known_pipelines={"bacass"},
        workspace=tmp_path,
        launch=lambda name, params, inputs: (_ for _ in ()).throw(RuntimeError("queue full")),
    ).register(registry)

    result = registry.get("run_pipeline").run({"pipeline": "bacass"})

    assert result.ok is False
    assert "queue full" in (result.error or "")
