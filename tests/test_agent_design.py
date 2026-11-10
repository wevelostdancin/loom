"""profile_data as an agent tool."""

from __future__ import annotations

from pathlib import Path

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
