"""Tests for the deterministic chain executor and loader."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.chains.executor import StepResult, run_chain
from loom.chains.loader import load_chain
from loom.explore.models import ChainSpec, ChainStep, DataKind


def _spec(*steps: ChainStep) -> ChainSpec:
    return ChainSpec(id="ecoli_wgs", data_kind=DataKind.WGS, steps=list(steps))


def test_step_inputs_resolve_from_prior_outputs(tmp_path) -> None:
    calls: list[tuple[str, dict[str, str]]] = []

    def run_step(step: ChainStep, inputs: dict[str, str]) -> StepResult:
        calls.append((step.id, inputs))
        return StepResult(step_id=step.id, status="ok", outputs={"assembly": "asm.fa"})

    spec = _spec(
        ChainStep(id="assemble", pipeline="bacass"),
        ChainStep(
            id="type",
            pipeline="mlst",
            inputs={"assembly": "$steps.assemble.assembly"},
        ),
    )

    result = run_chain(spec, run_step, str(tmp_path))

    assert result.success is True
    assert calls[1] == ("type", {"assembly": "asm.fa"})


def test_required_failure_stops_the_chain(tmp_path) -> None:
    calls: list[str] = []

    def run_step(step: ChainStep, inputs: dict[str, str]) -> StepResult:
        calls.append(step.id)
        return StepResult(step_id=step.id, status="failed", error="boom")

    result = run_chain(
        _spec(ChainStep(id="assemble", pipeline="bacass"), ChainStep(id="type", pipeline="mlst")),
        run_step,
        str(tmp_path),
    )

    assert result.success is False
    assert calls == ["assemble"]
    assert result.failed[0].error == "boom"
    assert len(result.results) == 1


def test_optional_failure_does_not_stop_the_chain(tmp_path) -> None:
    calls: list[str] = []

    def run_step(step: ChainStep, inputs: dict[str, str]) -> StepResult:
        calls.append(step.id)
        if step.id == "screen":
            return StepResult(step_id=step.id, status="failed", error="db missing")
        return StepResult(step_id=step.id, status="ok")

    result = run_chain(
        _spec(
            ChainStep(id="assemble", pipeline="bacass"),
            ChainStep(id="screen", pipeline="funcscan", optional=True),
            ChainStep(id="report", pipeline="report"),
        ),
        run_step,
        str(tmp_path),
    )

    assert result.success is True
    assert calls == ["assemble", "screen", "report"]
    assert [r.status for r in result.results] == ["ok", "failed", "ok"]


def test_only_runs_a_named_subset(tmp_path) -> None:
    calls: list[str] = []

    def run_step(step: ChainStep, inputs: dict[str, str]) -> StepResult:
        calls.append(step.id)
        return StepResult(step_id=step.id, status="ok")

    result = run_chain(
        _spec(
            ChainStep(id="assemble", pipeline="bacass"),
            ChainStep(id="screen", pipeline="funcscan"),
        ),
        run_step,
        str(tmp_path),
        only=["assemble"],
    )

    assert calls == ["assemble"]
    assert [r.status for r in result.results] == ["ok", "skipped"]


def test_unresolved_reference_fails_required_step(tmp_path) -> None:
    def run_step(step: ChainStep, inputs: dict[str, str]) -> StepResult:
        return StepResult(step_id=step.id, status="ok")

    result = run_chain(
        _spec(
            ChainStep(
                id="type",
                pipeline="mlst",
                inputs={"assembly": "$steps.assemble.assembly"},
            )
        ),
        run_step,
        str(tmp_path),
    )

    assert result.success is False
    assert "unknown or not-yet-run" in (result.failed[0].error or "")


def test_runner_exception_is_recorded_not_raised(tmp_path) -> None:
    def run_step(step: ChainStep, inputs: dict[str, str]) -> StepResult:
        raise RuntimeError("nextflow missing")

    result = run_chain(_spec(ChainStep(id="assemble", pipeline="bacass")), run_step, str(tmp_path))

    assert result.success is False
    assert result.failed[0].error == "nextflow missing"


def test_relative_inputs_resolve_against_data_dir(tmp_path) -> None:
    seen: dict[str, str] = {}

    def run_step(step: ChainStep, inputs: dict[str, str]) -> StepResult:
        seen.update(inputs)
        return StepResult(step_id=step.id, status="ok")

    spec = ChainSpec(
        id="t",
        data_kind=DataKind.WGS,
        steps=[
            ChainStep(
                id="assemble",
                pipeline="bacass",
                inputs={"samplesheet": "reads/samplesheet.csv", "dir": "{data_dir}"},
            )
        ],
    )
    run_chain(spec, run_step, str(tmp_path))

    assert seen["samplesheet"] == str(tmp_path / "reads" / "samplesheet.csv")
    assert seen["dir"] == str(tmp_path)


def test_load_chain_from_yaml_and_mapping(tmp_path) -> None:
    path = tmp_path / "chain.yaml"
    path.write_text(
        "id: ecoli_wgs\ndata_kind: wgs\nsteps:\n  - id: assemble\n    pipeline: bacass\n",
        encoding="utf-8",
    )

    assert load_chain(path).steps[0].pipeline == "bacass"
    assert (
        load_chain({"id": "x", "data_kind": "wgs", "steps": [{"id": "a", "pipeline": "b"}]}).id
        == "x"
    )

    list_yaml = tmp_path / "list.yaml"
    list_yaml.write_text("- just\n- a list\n", encoding="utf-8")
    with pytest.raises(ValueError, match="mapping"):
        load_chain(list_yaml)


def test_resolve_outputs_maps_the_step_work_directory(tmp_path: Path) -> None:
    """A step's outputs are its expected_outputs globs under its own work dir."""
    from loom.chains.executor import resolve_outputs
    from loom.registry.index import RegistryIndex

    repo = Path(__file__).resolve().parents[1]
    spec = RegistryIndex(repo / "pipelines").get("fastq-trim-local")
    work = tmp_path / "step"
    trimmed = work / "results" / "trim"
    trimmed.mkdir(parents=True)
    stats = trimmed / "trim_stats.tsv"
    stats.write_text("sample\treads\n", encoding="utf-8")

    assert resolve_outputs(spec, work) == {
        "trim_stats": str(stats),
        "trimmed": str(trimmed),
    }

    # A declared output that is not there is absent, never a stale path.
    stats.unlink()
    assert resolve_outputs(spec, work) == {"trimmed": str(trimmed)}
