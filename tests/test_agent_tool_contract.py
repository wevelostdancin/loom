"""Typed tool contract: strict arguments, one invocation point, structured results.

Task 1 (P0): every tool carries a strict Pydantic args model, and the only
production invocation point is :class:`ToolDispatcher`. Invalid arguments are
a structured result, never a side effect.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

import loom.agent
from loom.agent.budget import Budget
from loom.agent.loop import AgentStop, ModelDecision, run_loop
from loom.agent.session import run_agent_session
from loom.agent.tools.base import (
    ToolArgs,
    ToolDispatcher,
    ToolEffect,
    ToolRegistry,
    ToolResult,
    ToolSpec,
)
from loom.server.events import EventBus
from loom.server.store import SessionStore

INVALID = "invalid_arguments"


class Nested(ToolArgs):
    limit: int


class ExampleArgs(ToolArgs):
    name: str
    count: int
    settings: Nested | None = None


def recorder(calls: list[dict[str, Any]], *, result: ToolResult | None = None):
    def handler(arguments: Any) -> ToolResult:
        calls.append(dict(arguments))
        return result or ToolResult(ok=True, output="ok")

    return handler


def example_tool(
    calls: list[dict[str, Any]],
    *,
    effect: ToolEffect = ToolEffect.READ,
    args_model: type[BaseModel] = ExampleArgs,
    result: ToolResult | None = None,
) -> ToolSpec:
    return ToolSpec(
        name="example",
        description="test tool",
        effect=effect,
        args_model=args_model,
        run=recorder(calls, result=result),
    )


def scripted(decisions: list[ModelDecision]):
    pending = iter(decisions)

    def decide(observations: list[str]) -> ModelDecision:
        return next(pending, decisions[-1])

    return decide


def test_missing_required_argument_never_reaches_the_handler() -> None:
    calls: list[dict[str, Any]] = []

    result = ToolDispatcher().run(example_tool(calls), {"name": "x"})

    assert result.ok is False
    assert result.error_code == INVALID
    assert "count" in (result.error or "")
    assert calls == []


def test_extra_argument_is_refused() -> None:
    calls: list[dict[str, Any]] = []

    result = ToolDispatcher().run(
        example_tool(calls), {"name": "x", "count": 1, "command": "rm -rf /"}
    )

    assert result.ok is False
    assert result.error_code == INVALID
    assert "command" in (result.error or "")
    assert calls == []


def test_strict_types_do_not_coerce_strings_or_numbers() -> None:
    calls: list[dict[str, Any]] = []
    dispatcher = ToolDispatcher()
    spec = example_tool(calls)

    numeric = dispatcher.run(spec, {"name": "x", "count": "5"})
    textual = dispatcher.run(spec, {"name": 5, "count": 1})

    assert numeric.error_code == textual.error_code == INVALID
    assert calls == []


def test_nested_objects_are_validated_and_handed_to_the_handler() -> None:
    calls: list[dict[str, Any]] = []
    dispatcher = ToolDispatcher()
    spec = example_tool(calls)

    accepted = dispatcher.run(spec, {"name": "x", "count": 1, "settings": {"limit": 3}})
    typed = dispatcher.run(spec, {"name": "x", "count": 1, "settings": {"limit": "3"}})
    nested_extra = dispatcher.run(
        spec, {"name": "x", "count": 1, "settings": {"limit": 3, "oops": True}}
    )

    assert accepted.ok
    assert calls == [{"name": "x", "count": 1, "settings": {"limit": 3}}]
    assert typed.error_code == nested_extra.error_code == INVALID
    assert len(calls) == 1


def test_registry_publishes_the_pydantic_object_schema() -> None:
    registry = ToolRegistry()
    registry.register(example_tool([]))

    declaration = registry.specs()[0]
    parameters = declaration["parameters"]

    assert declaration["name"] == "example"
    assert parameters["type"] == "object"
    assert parameters["additionalProperties"] is False
    assert parameters["required"] == ["name", "count"]
    assert parameters["properties"]["count"]["type"] == "integer"
    assert parameters["properties"]["settings"]["anyOf"]
    assert "run" not in declaration and "args_model" not in declaration


def test_tools_without_arguments_still_publish_an_object_schema() -> None:
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="noop",
            description="does nothing",
            effect=ToolEffect.READ,
            args_model=ToolArgs,
            run=recorder([]),
        )
    )

    parameters = registry.specs()[0]["parameters"]

    assert parameters["type"] == "object"
    assert parameters["properties"] == {}
    assert parameters["required"] == []


def test_a_loose_args_model_cannot_be_registered() -> None:
    class Loose(BaseModel):
        model_config = ConfigDict(extra="allow")
        path: str = "."

    with pytest.raises(TypeError, match="strict"):
        ToolSpec(
            name="loose",
            description="no strict contract",
            effect=ToolEffect.READ,
            args_model=Loose,
            run=recorder([]),
        )


def test_a_non_callable_handler_cannot_be_registered() -> None:
    with pytest.raises(TypeError, match="callable"):
        ToolSpec(
            name="broken",
            description="no handler",
            effect=ToolEffect.READ,
            args_model=ToolArgs,
            run="not callable",  # type: ignore[arg-type]
        )


def test_an_effect_outside_the_dispatcher_bounds_never_reaches_the_handler() -> None:
    calls: list[dict[str, Any]] = []
    spec = example_tool(calls, effect=ToolEffect.SHELL)

    result = ToolDispatcher(allowed_effects=frozenset({ToolEffect.READ})).run(
        spec, {"name": "x", "count": 1}
    )

    assert result.ok is False
    assert result.error_code == "effect_not_allowed"
    assert calls == []


def test_invalid_arguments_become_an_observation_not_a_side_effect() -> None:
    calls: list[dict[str, Any]] = []
    registry = ToolRegistry()
    registry.register(example_tool(calls))
    journal: list[dict[str, Any]] = []

    run = run_loop(
        decide=scripted(
            [
                ModelDecision(thought="bad call", tool="example", arguments={"name": "x"}),
                ModelDecision(thought="done", final="ok"),
            ]
        ),
        registry=registry,
        budget=Budget(max_steps=5),
        journal=journal.append,
    )

    assert run.stop is AgentStop.FINAL
    assert calls == []
    step = next(row for row in journal if row["kind"] == "tool_call")
    assert step["outcome"] == "error"
    assert step["error_code"] == INVALID
    assert "invalid arguments" in step["observation"]
    assert any(
        observation.startswith("example:") and "invalid" in observation
        for observation in run.observations
    )


class _ToolCallScopes(ast.NodeVisitor):
    """Collect the enclosing scopes of spec.run / dispatcher.run calls."""

    def __init__(self) -> None:
        self.scope: list[str] = []
        self.spec_run: list[str] = []
        self.dispatcher_run: list[str] = []

    def _enter(self, node: ast.AST, name: str) -> None:
        self.scope.append(name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._enter(node, node.name)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._enter(node, node.name)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._enter(node, node.name)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute):
            target = ast.unparse(node.func)
            if target == "spec.run":
                self.spec_run.append(".".join(self.scope))
            elif target == "dispatcher.run":
                self.dispatcher_run.append(".".join(self.scope))
        self.generic_visit(node)


def test_only_the_dispatcher_calls_the_tool_handler() -> None:
    package = Path(loom.agent.__file__).parent
    spec_run: list[tuple[str, str]] = []
    dispatcher_run: list[tuple[str, str]] = []
    for path in sorted(package.rglob("*.py")):
        visitor = _ToolCallScopes()
        visitor.visit(ast.parse(path.read_text(encoding="utf-8")))
        spec_run.extend((path.name, scope) for scope in visitor.spec_run)
        dispatcher_run.extend((path.name, scope) for scope in visitor.dispatcher_run)

    assert spec_run == [("base.py", "ToolDispatcher.run")]
    assert dispatcher_run == [("loop.py", "run_loop")]


def test_the_loop_routes_every_call_through_the_dispatcher() -> None:
    calls: list[dict[str, Any]] = []
    registry = ToolRegistry()
    registry.register(example_tool(calls))

    class SpyDispatcher(ToolDispatcher):
        def __init__(self) -> None:
            super().__init__()
            self.seen: list[tuple[str, dict[str, Any]]] = []

        def run(self, spec: ToolSpec, arguments: Any) -> ToolResult:
            self.seen.append((spec.name, dict(arguments)))
            return super().run(spec, arguments)

    spy = SpyDispatcher()

    run = run_loop(
        decide=scripted(
            [
                ModelDecision(
                    thought="ok call", tool="example", arguments={"name": "a", "count": 2}
                ),
                ModelDecision(thought="done", final="ok"),
            ]
        ),
        registry=registry,
        budget=Budget(max_steps=5),
        dispatcher=spy,
    )

    assert run.stop is AgentStop.FINAL
    assert spy.seen == [("example", {"name": "a", "count": 2})]
    assert calls == [{"name": "a", "count": 2, "settings": None}]


def test_the_model_sees_the_summary_plus_a_reference_not_the_full_output() -> None:
    big = "x" * 50_000
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="echo",
            description="echo a large body",
            effect=ToolEffect.READ,
            args_model=ToolArgs,
            run=lambda arguments: ToolResult(
                ok=True,
                output=big,
                summary="прочитано 50000 символов",
                full_output="artifacts/read-1.txt",
            ),
        )
    )
    journal: list[dict[str, Any]] = []

    run = run_loop(
        decide=scripted(
            [
                ModelDecision(thought="read all", tool="echo", arguments={}),
                ModelDecision(thought="done", final="ok"),
            ]
        ),
        registry=registry,
        budget=Budget(max_steps=5),
        journal=journal.append,
    )

    assert run.stop is AgentStop.FINAL
    step = next(row for row in journal if row["kind"] == "tool_call")
    assert step["summary"] == "прочитано 50000 символов"
    assert step["full_output"] == "artifacts/read-1.txt"
    assert step["observation"] == "прочитано 50000 символов\n[full output: artifacts/read-1.txt]"
    assert big not in step["observation"]
    assert run.observations[0].endswith("[full output: artifacts/read-1.txt]")


def test_a_summary_does_not_hide_the_tool_output() -> None:
    """The journal summary is metadata; the model still needs the answer body."""
    result = ToolResult(ok=True, output='{"ids":[1,2]}', summary="ncbi search: 13 characters")

    assert result.observation == '{"ids":[1,2]}'


def test_a_full_output_reference_never_echoes_the_body() -> None:
    big = "x" * 50_000

    result = ToolResult(ok=True, output=big, full_output="artifacts/read-1.bin")

    assert result.observation == "[full output: artifacts/read-1.bin]"
    assert big not in result.observation


def test_agent_step_events_carry_run_id_summary_and_error_code(tmp_path: Path) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    events = EventBus(store)
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="launch",
            description="launch a run",
            effect=ToolEffect.COMPUTE,
            args_model=ToolArgs,
            run=lambda arguments: ToolResult(
                ok=True, output="launched", summary="launched", run_id="run-7"
            ),
        )
    )
    calls: list[dict[str, Any]] = []
    registry.register(example_tool(calls))

    run = run_agent_session(
        store=store,
        events=events,
        session_id="s1",
        workspace=tmp_path,
        budget=Budget(max_steps=5),
        decider=scripted(
            [
                ModelDecision(thought="launch", tool="launch", arguments={}),
                ModelDecision(thought="bad call", tool="example", arguments={}),
                ModelDecision(thought="done", final="ok"),
            ]
        ),
        registry=registry,
    )

    assert run.stop is AgentStop.FINAL
    steps = [
        event
        for event in events.replay("s1")
        if event.kind == "agent_step" and event.payload.get("tool")
    ]
    assert [step.payload["tool"] for step in steps] == ["launch", "example"]
    assert steps[0].payload["run_id"] == "run-7"
    assert steps[0].payload["summary"] == "launched"
    assert steps[0].payload["error_code"] is None
    assert steps[1].payload["error_code"] == INVALID
    assert steps[1].payload["outcome"] == "error"
    assert calls == []
