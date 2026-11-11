"""profile_data as an agent tool."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import loom.agent.tools.design as design_module
from loom.agent.output import apply_output_budget
from loom.agent.tools.base import ToolRegistry
from loom.agent.tools.design import DesignTools


def _tools(tmp_path: Path) -> DesignTools:
    return DesignTools(
        llm_factory=lambda: None,
        read_roots=(tmp_path,),
        workspace=tmp_path / "workspace",
    )


def test_profile_data_refuses_a_path_outside_the_read_roots(tmp_path: Path) -> None:
    tools = _tools(tmp_path)

    result = tools.profile_data({"path": "/etc"})

    assert not result.ok
    assert "read roots" in (result.error or "")


def test_profile_data_measures_a_folder(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "S1_R1.fastq").write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    tools = _tools(tmp_path)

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
        llm_factory=lambda: None,
        read_roots=(tmp_path,),
        workspace=tmp_path,
    )

    result = tools.profile_data({"path": "data"})

    assert result.ok


def test_the_tool_is_registered_as_read_only(tmp_path: Path) -> None:
    registry = ToolRegistry()
    _tools(tmp_path).register(registry)

    assert registry.get("profile_data").effect.value == "read"
    assert list(registry.all()) == ["profile_data"]


def test_profile_data_returns_the_whole_report_and_the_budget_truncates_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tool never slices its own JSON: the provider budget does the cut."""
    data = tmp_path / "data"
    data.mkdir()
    summary = [f"line {index}: " + "s" * 80 for index in range(300)]
    report = {
        "data_dir": str(data),
        "kind": "fastq",
        "layout": "paired",
        "n_samples": 1,
        "read_length": 150,
        "q30_fraction": 0.9,
        "gc_fraction": 0.5,
        "duplication": 0.1,
        "risks": [],
        "options": [],
        "summary": summary,
    }
    fake = SimpleNamespace(report=SimpleNamespace(model_dump=lambda mode="json": dict(report)))
    monkeypatch.setattr(design_module, "profile_dataset", lambda *args, **kwargs: fake)
    tools = _tools(tmp_path)

    result = tools.profile_data({"path": str(data)})

    assert result.ok
    # Over the old 8_000-char cap, the whole report arrives: it parses as JSON.
    assert len(result.output) > 8_000
    assert json.loads(result.output)["summary"] == summary
    assert result.data["summary"] == summary

    # The provider budget is the only truncator, and it spills the full text.
    seen: list[str] = []
    budgeted = apply_output_budget(
        result, "profile_data", spill=lambda tool, body: seen.append(body) or "ref"
    )
    assert seen == [result.output]
    preview = json.loads(budgeted.summary)
    assert preview["_truncated"]["dropped"] > 0
    assert "read_file" in preview["_truncated"]["note"]
