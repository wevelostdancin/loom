"""delegate(mode="critic"): a cold-context statistical review.

The author of an analysis is the worst person to audit it. A critic child gets
a reviewer's prompt, no parent history, no corpus writes and no plan execution,
but it can recompute a number with run_python. Its verdict is recorded as a
fact, and Explore may not close a goal that never faced one.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from loom.agent import goals
from loom.agent.subagent import DelegateArgs, DelegateTool, subagent_registry
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.agent.tools.goal import GoalTools
from loom.agent.tools.research import CRITIC_ALLOWED, MAX_STEPS_CAP
from loom.server.store import SessionStore


class _Args(ToolArgs):
    text: str = ""


class _ScriptedModel:
    """One turn: the verdict, with no tool calls."""

    def __init__(self, verdict: str = "VERDICT: weak; FINDINGS: no FDR") -> None:
        self.verdict = verdict

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        return SimpleNamespace(content=self.verdict, tool_calls=[], usage_metadata=None)


def _parent_registry() -> ToolRegistry:
    registry = ToolRegistry()
    for name, effect in (
        ("read_file", ToolEffect.READ),
        ("corpus_list", ToolEffect.READ),
        ("literature", ToolEffect.NETWORK),
        ("run_python", ToolEffect.COMPUTE),
        ("corpus_add", ToolEffect.READ),
        ("run_plan", ToolEffect.COMPUTE),
        ("write_file", ToolEffect.WRITE),
    ):
        registry.register(
            ToolSpec(
                name=name,
                description=name,
                effect=effect,
                args_model=_Args,
                run=lambda args: ToolResult(ok=True, output="ok"),
            )
        )
    return registry


def test_a_critic_returns_its_verdict_and_records_the_review() -> None:
    parent = _parent_registry()
    reviews: list[str] = []
    tool = DelegateTool(
        parent=parent,
        model_factory=_ScriptedModel,
        on_review=reviews.append,
    )

    result = tool.run({"task": "review hypothesis h1", "mode": "critic"})

    assert result.ok, result.error
    assert "VERDICT: weak" in result.output
    assert result.data["mode"] == "critic"
    assert reviews == [result.output]


def test_a_critic_cannot_write_corpus_or_run_plans() -> None:
    parent = _parent_registry()
    tool = DelegateTool(parent=parent, model_factory=_ScriptedModel)

    result = tool.run({"task": "review", "mode": "critic"})

    assert result.ok, result.error
    tools = set(result.data["tools"])
    assert "corpus_add" not in tools
    assert "run_plan" not in tools
    assert "write_file" not in tools
    assert "read_file" in tools
    assert "literature" in tools


def test_a_critic_may_recompute_with_run_python() -> None:
    parent = _parent_registry()
    tool = DelegateTool(parent=parent, model_factory=_ScriptedModel)

    result = tool.run({"task": "review", "mode": "critic"})

    assert result.ok, result.error
    assert "run_python" in result.data["tools"]
    assert set(result.data["tools"]) <= CRITIC_ALLOWED


def test_recon_gets_the_sandboxed_python_it_needs_to_read_dirty_data() -> None:
    subset = subagent_registry(_parent_registry(), allow_compute=True)

    assert "run_python" in subset.all()
    assert "write_file" not in subset.all()


def test_goal_completion_requires_a_critic_review(tmp_path) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("s1", source="test", task_text="x", mode="explore", runtime="agent")
    goals.set_active(store, "s1", "исследование")
    reviewed = {"done": False}
    tool = GoalTools(
        store,
        "s1",
        require_critic=lambda: None if reviewed["done"] else 'run delegate(mode="critic") first',
    )

    refused = tool.manage_goal({"action": "complete"})
    assert not refused.ok
    assert refused.error_code == "critic_required"
    assert (goals.get_goal(store, "s1") or {})["phase"] == "active"

    reviewed["done"] = True
    completed = tool.manage_goal({"action": "complete"})
    assert completed.ok
    assert (goals.get_goal(store, "s1") or {})["phase"] == "complete"


def test_the_delegation_ceiling_fits_a_real_literature_sweep() -> None:
    assert MAX_STEPS_CAP >= 24
    with pytest.raises(ValidationError):
        # The argument model refuses an unbounded run.
        DelegateArgs(task="x", mode="research", max_steps=MAX_STEPS_CAP + 1)
