"""profile_data, design_experiment and interpret_results as agent tools."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from loom.agent.tools.base import ToolRegistry
from loom.agent.tools.design import DesignTools
from loom.registry.loader import PipelineSpec

SPEC = PipelineSpec.model_validate(
    {
        "schema_version": 1,
        "name": "rnaseq-de-rice",
        "version": "1.0.0",
        "description": "Rice RNA-seq differential expression",
        "analysis_type": "rnaseq_de",
        "organism_scope": ["Oryza_sativa"],
        "input_types": ["fastq"],
        "reference_required": True,
        "tier": "core",
        "status": "approved",
        "nextflow": {"pipeline": "nf-core/rnaseq", "revision": "3.27.0"},
        "parameters": [{"name": "aligner", "type": "str", "default": "star_salmon"}],
        "thresholds": {},
        "expected_outputs": [{"name": "counts", "path": "results/counts.tsv", "format": "tsv"}],
        "resources": {"cpus": 2, "memory_gb": 8},
    }
)


class _Response:
    def __init__(self, content: str) -> None:
        self.content = content


class FakeLLM:
    """Return one scripted JSON payload; record the prompts."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.prompts: list[str] = []

    def invoke(self, messages: list[Any]) -> _Response:
        self.prompts.append(str(messages[-1].content))
        return _Response(json.dumps(self.payload))


def _tools(tmp_path: Path, llm: FakeLLM) -> DesignTools:
    return DesignTools(
        llm_factory=lambda: llm,
        read_roots=(tmp_path,),
        workspace=tmp_path / "workspace",
        pipeline_lookup=lambda name: SPEC,
    )


def test_profile_data_refuses_a_path_outside_the_read_roots(tmp_path: Path) -> None:
    tools = _tools(tmp_path, FakeLLM({}))

    result = tools.profile_data({"path": "/etc"})

    assert not result.ok
    assert "read roots" in (result.error or "")


def test_profile_data_measures_a_folder(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "S1_R1.fastq").write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    tools = _tools(tmp_path, FakeLLM({}))

    result = tools.profile_data({"path": str(data)})

    assert result.ok
    assert result.data["n_samples"] >= 1
    assert "kind" in result.data


def test_profile_data_resolves_a_relative_path_against_the_workspace(
    tmp_path: Path,
) -> None:
    """The agent's relative path is its workspace, not the process cwd."""
    data = tmp_path / "data"
    data.mkdir()
    (data / "S1_R1.fastq").write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    tools = DesignTools(
        llm_factory=lambda: FakeLLM({}),
        read_roots=(tmp_path,),
        workspace=tmp_path,
    )

    result = tools.profile_data({"path": "data"})

    assert result.ok


def test_design_experiment_returns_a_structured_draft(tmp_path: Path) -> None:
    llm = FakeLLM(
        {
            "summary": "draft",
            "hypothesis": "drought changes splicing",
            "design_type": "case-control",
            "groups": [{"name": "control", "role": "baseline", "n": 3}],
            "contrasts": ["drought vs control"],
            "risks": ["batch effect"],
        }
    )
    tools = _tools(tmp_path, llm)

    result = tools.design({"task": "design a drought RNA-seq", "pipeline": "rnaseq-de-rice"})

    assert result.ok
    assert result.data["design"]["hypothesis"] == "drought changes splicing"
    assert "drought RNA-seq" in llm.prompts[0]


def test_design_experiment_reports_an_unusable_answer(tmp_path: Path) -> None:
    class BrokenLLM:
        def invoke(self, messages: list[Any]) -> _Response:
            return _Response("not json at all")

    tools = DesignTools(llm_factory=BrokenLLM, read_roots=(tmp_path,))

    result = tools.design({"task": "design"})

    assert not result.ok
    assert "design_experiment" in (result.error or "")


def test_interpret_results_cites_the_evidence(tmp_path: Path) -> None:
    llm = FakeLLM(
        {
            "summary": "s",
            "key_findings": [
                {"finding": "412 DE genes", "evidence": "verdict.json", "confidence": "high"}
            ],
        }
    )
    tools = _tools(tmp_path, llm)

    result = tools.interpret({"results": "412 DE genes", "verdict": {"verdict": "reproduced"}})

    assert result.ok
    assert result.data["interpretation"]["key_findings"][0]["finding"] == "412 DE genes"


def test_the_tools_are_registered_as_read_only(tmp_path: Path) -> None:
    registry = ToolRegistry()
    _tools(tmp_path, FakeLLM({})).register(registry)

    for name in ("profile_data", "design_experiment", "interpret_results"):
        assert registry.get(name).effect.value == "read"
