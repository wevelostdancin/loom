"""run_pipeline tool over an injected runner (docs/agent-auto.md §6)."""

from __future__ import annotations

from pathlib import Path

from loom.agent.tools.base import ToolDispatcher, ToolRegistry, ToolResult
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


def call(registry: ToolRegistry, name: str, arguments: dict) -> ToolResult:
    """Every tool call here goes through the real dispatcher, not the handler."""
    return ToolDispatcher().run(registry.get(name), arguments)


def test_run_pipeline_forwards_the_manifest_and_returns_the_run_id(tmp_path: Path) -> None:
    launches: list[dict] = []
    registry = make(tmp_path, launches)

    result = call(
        registry, "run_pipeline", {"pipeline": "bacass", "params": {"assembler": "unicycler"}}
    )

    assert result.ok
    assert "run-42" in result.output
    assert launches == [{"pipeline": "bacass", "params": {"assembler": "unicycler"}, "inputs": {}}]


def test_invalid_arguments_never_reach_the_handler(tmp_path: Path) -> None:
    launches: list[dict] = []
    registry = make(tmp_path, launches)

    dispatcher = ToolDispatcher()
    missing = dispatcher.run(registry.get("run_pipeline"), {})
    typed = dispatcher.run(registry.get("run_pipeline"), {"pipeline": 5})
    extra = dispatcher.run(registry.get("run_pipeline"), {"pipeline": "bacass", "cmd": "rm"})

    assert missing.error_code == typed.error_code == extra.error_code == "invalid_arguments"
    assert launches == []


def test_unknown_pipeline_is_refused_and_nothing_launches(tmp_path: Path) -> None:
    launches: list[dict] = []
    registry = make(tmp_path, launches)

    result = call(registry, "run_pipeline", {"pipeline": "ghost"})

    assert result.ok is False
    assert "ghost" in (result.error or "")
    assert launches == []


def test_inputs_outside_the_workspace_are_refused(tmp_path: Path) -> None:
    launches: list[dict] = []
    registry = make(tmp_path, launches)

    result = call(
        registry, "run_pipeline", {"pipeline": "bacass", "inputs": {"input": "/etc/passwd"}}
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

    result = call(registry, "run_pipeline", {"pipeline": "bacass"})

    assert result.ok is False
    assert "queue full" in (result.error or "")


def test_wait_run_polls_until_terminal(tmp_path: Path) -> None:
    from types import SimpleNamespace

    calls = {"n": 0}

    def status_of(run_id: str):
        calls["n"] += 1
        if calls["n"] < 2:
            return SimpleNamespace(status="running", exit_code=None, error=None)
        return SimpleNamespace(status="done", exit_code=0, error=None)

    registry = ToolRegistry()
    PipelineTools(
        known_pipelines={"bacass"},
        workspace=tmp_path,
        launch=lambda *args: "run-1",
        status_of=status_of,
        logs_of=lambda run_id: "assembly: ok",
    ).register(registry)

    result = call(registry, "wait_run", {"run_id": "run-1", "timeout_s": 2})

    assert result.ok
    assert "done" in result.output
    assert calls["n"] >= 2


def test_wait_run_times_out_without_hanging(tmp_path: Path) -> None:
    from types import SimpleNamespace

    registry = ToolRegistry()
    PipelineTools(
        known_pipelines={"bacass"},
        workspace=tmp_path,
        launch=lambda *args: "run-1",
        status_of=lambda run_id: SimpleNamespace(status="running", exit_code=None, error=None),
        logs_of=lambda run_id: "",
    ).register(registry)

    result = call(registry, "wait_run", {"run_id": "run-1", "timeout_s": 0.1})

    assert result.ok is False
    assert "timeout" in (result.error or "")


def test_read_logs_returns_the_run_tail(tmp_path: Path) -> None:
    from types import SimpleNamespace

    registry = ToolRegistry()
    PipelineTools(
        known_pipelines={"bacass"},
        workspace=tmp_path,
        launch=lambda *args: "run-1",
        status_of=lambda run_id: SimpleNamespace(status="done", exit_code=0, error=None),
        logs_of=lambda run_id: "nextflow: process completed",
    ).register(registry)

    result = call(registry, "read_logs", {"run_id": "run-1"})

    assert result.ok
    assert "process completed" in result.output


def test_read_logs_of_an_unknown_run_is_an_error(tmp_path: Path) -> None:
    registry = ToolRegistry()
    PipelineTools(
        known_pipelines={"bacass"},
        workspace=tmp_path,
        launch=lambda *args: "run-1",
        status_of=lambda run_id: None,
        logs_of=lambda run_id: "",
    ).register(registry)

    result = call(registry, "read_logs", {"run_id": "ghost"})

    assert result.ok is False
    assert "unknown run" in (result.error or "")


def test_wait_run_reports_a_failed_run(tmp_path: Path) -> None:
    from types import SimpleNamespace

    registry = ToolRegistry()
    PipelineTools(
        known_pipelines={"bacass"},
        workspace=tmp_path,
        launch=lambda *args: "run-1",
        status_of=lambda run_id: SimpleNamespace(status="failed", exit_code=1, error=None),
        logs_of=lambda run_id: "",
    ).register(registry)

    result = call(registry, "wait_run", {"run_id": "run-1"})

    assert result.ok is False
    assert "exit code 1" in (result.error or "")


def test_inputs_may_live_in_a_declared_read_root(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    assembly = data / "assembly.fna"
    assembly.write_text(">x\nACGT\n", encoding="utf-8")
    launches: list[dict] = []
    registry = ToolRegistry()
    PipelineTools(
        known_pipelines={"bacass"},
        workspace=tmp_path / "ws",
        launch=lambda name, params, inputs: launches.append(dict(inputs)) or "run-1",
        input_roots=(data,),
    ).register(registry)

    result = call(
        registry, "run_pipeline", {"pipeline": "bacass", "inputs": {"input": str(assembly)}}
    )

    assert result.ok
    assert launches[0]["input"] == str(assembly.resolve())
