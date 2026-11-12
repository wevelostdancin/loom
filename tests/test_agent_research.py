"""`delegate(mode="research")`: an isolated, read-only child loop (audit A7)."""

from __future__ import annotations

from types import SimpleNamespace

from loom.agent.subagent import DelegateTool
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec


class _EchoArgs(ToolArgs):
    text: str = ""


class _WriteArgs(ToolArgs):
    path: str


class _ScriptedModel:
    """Two turns: one tool call, then the synthesis."""

    def __init__(self) -> None:
        self.calls = 0
        self.bound: list[dict] = []

    def bind_tools(self, tools):
        self.bound = list(tools)
        return self

    def invoke(self, messages):
        self.calls += 1
        if self.calls == 1:
            return SimpleNamespace(
                content="looking",
                tool_calls=[{"id": "c1", "name": "echo", "args": {"text": "x"}}],
                usage_metadata=None,
            )
        return SimpleNamespace(content="synthesis: x", tool_calls=[], usage_metadata=None)


def _parent_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="echo",
            description="echo",
            effect=ToolEffect.READ,
            args_model=_EchoArgs,
            run=lambda args: ToolResult(ok=True, output=f"echo:{args['text']}"),
        )
    )
    registry.register(
        ToolSpec(
            name="write",
            description="write",
            effect=ToolEffect.WRITE,
            args_model=_WriteArgs,
            run=lambda args: ToolResult(ok=True, output="wrote"),
        )
    )
    return registry


def test_research_returns_the_child_synthesis_and_hides_mutating_tools() -> None:
    parent = _parent_registry()
    tool = DelegateTool(parent=parent, model_factory=_ScriptedModel)
    tool.register(parent)

    result = tool.run({"task": "find x", "mode": "research"})

    assert result.ok
    # The synthesis plus the continuation id the model needs (data is a
    # journal fact, the provider only reads output/error). The id leads the
    # text: a bounded observation keeps the head and would drop a trailing note.
    assert "synthesis: x" in result.output
    assert result.output.startswith("[delegate_id:")
    assert result.data["delegate_id"] in result.output
    assert result.data["steps"] == 2
    assert result.data["mode"] == "research"
    assert "echo" in result.data["tools"]
    assert "write" not in result.data["tools"]


def test_research_refuses_when_no_read_only_tools_exist() -> None:
    parent = ToolRegistry()
    parent.register(
        ToolSpec(
            name="write",
            description="write",
            effect=ToolEffect.WRITE,
            args_model=_WriteArgs,
            run=lambda args: ToolResult(ok=True, output="wrote"),
        )
    )
    tool = DelegateTool(parent=parent, model_factory=_ScriptedModel)

    result = tool.run({"task": "find x", "mode": "research"})

    assert not result.ok
    assert "no read-only tools" in (result.error or "")
