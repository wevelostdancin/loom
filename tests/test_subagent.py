"""Delegated reconnaissance: a read-only subset, its own budget, one answer."""

from __future__ import annotations

from typing import Any

from loom.agent.loop import ModelDecision
from loom.agent.subagent import (
    FORBIDDEN_TOOLS,
    SubagentTool,
    run_subagent,
    subagent_registry,
)
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec


class _Args(ToolArgs):
    path: str = "a"


def _tool(name: str, effect: ToolEffect) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=name,
        effect=effect,
        args_model=_Args,
        run=lambda args: ToolResult(ok=True, output=f"{name} ok"),
    )


def _parent() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(_tool("read_file", ToolEffect.READ))
    registry.register(_tool("grep", ToolEffect.READ))
    registry.register(_tool("write_file", ToolEffect.WRITE))
    registry.register(_tool("run_python", ToolEffect.COMPUTE))
    # Declares READ but must still be unreachable from a delegated run.
    registry.register(_tool("run_plan", ToolEffect.READ))
    registry.register(_tool("subagent", ToolEffect.READ))
    return registry


def test_the_subset_is_read_only_and_never_reaches_a_forbidden_tool() -> None:
    subset = subagent_registry(_parent())

    assert sorted(subset.all()) == ["grep", "read_file"]
    assert not (set(subset.all()) & FORBIDDEN_TOOLS)


def test_the_subset_never_mutates_the_parent_registry() -> None:
    parent = _parent()

    subset = subagent_registry(parent)
    subset.register(_tool("extra", ToolEffect.READ))

    assert "extra" not in parent.all()


def test_a_delegated_run_returns_only_its_answer() -> None:
    subset = subagent_registry(_parent())

    result = run_subagent(
        registry=subset,
        decide=lambda observations: ModelDecision(thought="", final="3 samples, 2 conditions"),
        max_steps=4,
    )

    assert result.ok is True
    assert result.final == "3 samples, 2 conditions"
    assert result.steps == 1
    assert result.stop == "final"


def test_a_delegated_run_stops_on_its_own_budget() -> None:
    subset = subagent_registry(_parent())

    def decide(observations: list[str]) -> ModelDecision:
        return ModelDecision(thought="look again", tool="read_file", arguments={"path": "a"})

    result = run_subagent(registry=subset, decide=decide, max_steps=2)

    assert result.ok is False
    assert result.final is None
    assert result.steps <= 2
    assert result.error


def test_the_tool_returns_the_delegated_answer() -> None:
    seen: list[str] = []

    def factory(task: str, registry: ToolRegistry) -> Any:
        seen.append(task)
        return lambda observations: ModelDecision(thought="", final=f"report for {task}")

    tool = SubagentTool(parent=_parent(), factory=factory)

    result = tool.run({"task": "inspect /data/run42", "max_steps": 3})

    assert result.ok is True
    assert result.observation == "report for inspect /data/run42"
    assert "subagent" in result.summary
    assert seen == ["inspect /data/run42"]


def test_the_tool_refuses_an_empty_task() -> None:
    tool = SubagentTool(parent=_parent(), factory=lambda task, registry: lambda obs: None)

    result = tool.run({"task": "   "})

    assert result.ok is False
    assert "task" in (result.error or "")


def test_the_tool_reports_a_factory_that_cannot_start() -> None:
    def factory(task: str, registry: ToolRegistry) -> Any:
        raise RuntimeError("no model configured")

    tool = SubagentTool(parent=_parent(), factory=factory)

    result = tool.run({"task": "look"})

    assert result.ok is False
    assert "no model configured" in (result.error or "")


def test_a_delegated_run_cannot_delegate_again() -> None:
    """subagent -> research -> subagent would have no depth bound."""
    from loom.agent.tools.research import NEVER_DELEGATED

    subset = subagent_registry(_parent())

    assert "delegate_research" in FORBIDDEN_TOOLS
    assert "delegate_research" not in subset.all()
    # The research child registry is built from the parent, so it must refuse
    # the same names on its own side.
    assert "subagent" in NEVER_DELEGATED
    assert "memory_add" in NEVER_DELEGATED


def test_a_research_child_cannot_queue_promotion_proposals() -> None:
    """promote declares READ; a recon child must not queue operator decisions."""
    from loom.agent.tools.research import NEVER_DELEGATED, ResearchTools

    parent = _parent()
    parent.register(_tool("promote", ToolEffect.READ))
    tools = ResearchTools(model_factory=lambda: None, registry=parent)

    child = tools._child_registry(None)

    assert "promote" in NEVER_DELEGATED
    assert "promote" not in child.all()
    assert "read_file" in child.all()


def test_the_model_cannot_ask_for_an_unbounded_run() -> None:
    import pytest as pytest_module
    from pydantic import ValidationError

    from loom.agent.subagent import SubagentArgs

    with pytest_module.raises(ValidationError):
        SubagentArgs(task="look", max_steps=10_000)


def test_a_long_answer_is_marked_as_truncated() -> None:
    from loom.agent.subagent import MAX_ANSWER_CHARS

    subset = subagent_registry(_parent())
    result = run_subagent(
        registry=subset,
        decide=lambda observations: ModelDecision(thought="", final="x" * (MAX_ANSWER_CHARS + 10)),
    )

    assert result.final is not None
    assert result.final.endswith("[… truncated]")
