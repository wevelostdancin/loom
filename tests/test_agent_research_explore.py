"""delegate_research in Explore: the wider child registry, nesting and corpus.

Spec §9 gives the Explore research child more than the read-only core: the
sandboxed ``run_python``, the corpus attachment tool, and the right to delegate
once more. The extra capability stays bounded: no plan, no operator question,
at most two delegation levels, and every step the child takes is charged to the
session budget it shares with the parent.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from loom.agent.budget import Budget
from loom.agent.tools.base import (
    ToolArgs,
    ToolDispatcher,
    ToolEffect,
    ToolRegistry,
    ToolResult,
    ToolSpec,
)
from loom.agent.tools.corpus import CorpusTools
from loom.agent.tools.research import MAX_DEPTH, ResearchTools
from loom.corpus.store import SqliteCorpusStore
from loom.server.store import SessionStore


class _NoArgs(ToolArgs):
    """A stub tool with no arguments: the child only needs it to exist."""


def _stub(name: str, effect: ToolEffect) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=name,
        effect=effect,
        args_model=_NoArgs,
        run=lambda args: ToolResult(ok=True, output=name),
    )


def _register(registry: ToolRegistry, name: str, effect: ToolEffect) -> None:
    registry.register(_stub(name, effect))


def _tool_turn(name: str, args: dict[str, Any], *, usage: dict[str, int] | None = None) -> Any:
    return SimpleNamespace(
        content=f"calling {name}",
        tool_calls=[{"id": f"call-{name}", "name": name, "args": args}],
        usage_metadata=usage,
    )


def _final(text: str, *, usage: dict[str, int] | None = None) -> Any:
    return SimpleNamespace(content=text, tool_calls=[], usage_metadata=usage)


class _ScriptedModel:
    """A provider double: one scripted response per invoke, in order."""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.bound: list[dict] = []

    def bind_tools(self, tools: Any) -> _ScriptedModel:
        self.bound = list(tools)
        return self

    def invoke(self, messages: Any) -> Any:
        if not self._responses:
            return _final("done")
        return self._responses.pop(0)


def _factory(responses: list[Any]) -> Any:
    return lambda: _ScriptedModel(responses)


def test_child_registry_includes_run_python_and_corpus_in_free(tmp_path: Path) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("s1", source="interactive")
    try:
        parent = ToolRegistry()
        _register(parent, "echo", ToolEffect.READ)
        _register(parent, "run_python", ToolEffect.COMPUTE)
        CorpusTools(store=store, session_id="s1").register(parent)
        tools = ResearchTools(
            model_factory=_factory([_final("synthesis")]),
            registry=parent,
            allow_compute=True,
        )
        tools.register(parent)

        result = tools.delegate({"task": "read the data"})

        assert result.ok
        assert {"run_python", "corpus_add"} <= set(result.data["tools"])
        # The wider registry is the Explore (free) envelope: the default child
        # keeps the read-only contract the other presets had.
        narrow = ResearchTools(
            model_factory=_factory([_final("synthesis")]),
            registry=parent,
        ).delegate({"task": "read the data"})
        assert "run_python" not in narrow.data["tools"]
        assert "corpus_add" in narrow.data["tools"]
    finally:
        store.close()


def test_child_registry_excludes_run_plan_and_ask_user() -> None:
    parent = ToolRegistry()
    _register(parent, "echo", ToolEffect.READ)
    _register(parent, "run_python", ToolEffect.COMPUTE)
    _register(parent, "run_plan", ToolEffect.COMPUTE)
    _register(parent, "ask_user", ToolEffect.READ)
    tools = ResearchTools(
        model_factory=_factory([_final("synthesis")]),
        registry=parent,
        allow_compute=True,
    )
    tools.register(parent)

    result = tools.delegate({"task": "read the data"})

    assert result.ok
    assert "run_python" in result.data["tools"]
    assert "run_plan" not in result.data["tools"]
    assert "ask_user" not in result.data["tools"]


def test_nested_delegation_depth_two_allowed_three_rejected() -> None:
    parent = ToolRegistry()
    _register(parent, "echo", ToolEffect.READ)
    factory = _factory([_final("synthesis")])
    root = ResearchTools(model_factory=factory, registry=parent)
    root.register(parent)

    child = root._child_registry(None)
    assert "delegate_research" in child.all()
    nested = child.get("delegate_research")
    # The child sees a delegate_research one level deeper, not the root tool.
    assert nested.run.__self__._depth == 1

    # Level 1 delegating again is level 2: allowed.
    level_one = ResearchTools(model_factory=factory, registry=parent, depth=1)
    assert level_one.delegate({"task": "look"}).ok

    # A delegation from level 2 would be level 3: refused, not silently dropped.
    level_two = ResearchTools(model_factory=factory, registry=parent, depth=MAX_DEPTH)
    refused = level_two.delegate({"task": "look"})

    assert refused.ok is False
    assert refused.error_code == "max_depth"


def test_child_budget_counts_into_session_budget() -> None:
    parent = ToolRegistry()
    _register(parent, "echo", ToolEffect.READ)
    budget = Budget(max_steps=10)
    usage = {"input_tokens": 100, "output_tokens": 50}
    tools = ResearchTools(
        model_factory=_factory(
            [_tool_turn("echo", {"text": "x"}, usage=usage), _final("synthesis", usage=usage)]
        ),
        registry=parent,
        budget_source=lambda: budget,
        cost_of=lambda metadata: 0.5 if metadata else 0.0,
    )
    tools.register(parent)

    result = tools.delegate({"task": "look"})

    assert result.ok
    assert result.data["steps"] == 2
    # The child spent two model calls and a dollar: the session budget carries
    # both, so a delegation cannot multiply the ceiling.
    assert budget.steps == 2
    assert budget.spent_usd == pytest.approx(1.0)


@pytest.mark.parametrize("spent_usd", [1.0, 1.5])
def test_delegation_refuses_when_parent_budget_is_spent(spent_usd: float) -> None:
    """A spent parent refuses the child instead of handing it an open gate.

    Budget reads ``max_usd == 0`` as "unlimited", so the remainder of an
    exhausted parent must never be passed down as the child's cap: the
    delegation is refused and no child loop starts.
    """
    parent = ToolRegistry()
    _register(parent, "echo", ToolEffect.READ)
    budget = Budget(max_usd=1.0, spent_usd=spent_usd)
    model = _ScriptedModel([_final("synthesis")])
    tools = ResearchTools(
        model_factory=lambda: model,
        registry=parent,
        budget_source=lambda: budget,
    )
    tools.register(parent)

    result = ToolDispatcher().run(parent.get("delegate_research"), {"task": "look"})

    assert result.ok is False
    assert result.error_code == "budget_exhausted"
    # The child never ran: no tools were bound and the parent's counters are
    # untouched by a delegation that would have had no cost gate.
    assert model.bound == []
    assert budget.steps == 0


def test_child_attaches_corpus_before_returning_synthesis(tmp_path: Path) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("s1", source="interactive")
    try:
        corpus = SqliteCorpusStore(store)
        paper_id = corpus.add_entity(
            "paper",
            {
                "title": "Single-cell RNA-seq of maize roots",
                "authors": ["Li, Q."],
                "year": 2024,
                "abstract": "We profile root cells across a drought time course.",
                "pmid": "12345678",
                "source": "pubmed",
            },
            session_id="s1",
        )
        parent = ToolRegistry()
        _register(parent, "echo", ToolEffect.READ)
        CorpusTools(store=store, session_id="s1").register(parent)
        tools = ResearchTools(
            model_factory=_factory(
                [
                    _tool_turn(
                        "corpus_add",
                        {
                            "kind": "claim",
                            "text": "Maize roots induce suberin biosynthesis under drought",
                            "paper_id": paper_id,
                            "locator": "section:Results#p3",
                            "quote": "suberin biosynthesis genes were induced 4-fold",
                        },
                    ),
                    _final("synthesis: suberin induction"),
                ]
            ),
            registry=parent,
        )
        tools.register(parent)

        result = tools.delegate({"task": "read the paper"})

        assert result.ok
        assert result.output == "synthesis: suberin induction"
        claims = [entity for entity in corpus.by_session("s1") if entity.kind == "claim"]
        assert len(claims) == 1
        assert claims[0].payload["paper_id"] == paper_id
        # The parent gets the synthesis, never the child's raw tool traffic.
        assert "attached" not in result.output
    finally:
        store.close()


@pytest.mark.parametrize("missing", [{"paper_id": ""}, {"locator": ""}])
def test_corpus_add_refuses_a_claim_without_its_source(
    tmp_path: Path, missing: dict[str, str]
) -> None:
    """The knowledge rule holds at the tool seam, not only inside attach_claim.

    A claim always names the paper and the locator of its quote; a loosened
    CorpusAddArgs must not be able to attach a source-less claim silently.
    """
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("s1", source="interactive")
    try:
        corpus = SqliteCorpusStore(store)
        paper_id = corpus.add_entity(
            "paper",
            {
                "title": "Single-cell RNA-seq of maize roots",
                "authors": ["Li, Q."],
                "year": 2024,
                "abstract": "We profile root cells across a drought time course.",
                "pmid": "12345678",
                "source": "pubmed",
            },
            session_id="s1",
        )
        registry = ToolRegistry()
        CorpusTools(store=store, session_id="s1").register(registry)
        arguments: dict[str, str] = {
            "kind": "claim",
            "text": "Maize roots induce suberin biosynthesis under drought",
            "paper_id": paper_id,
            "locator": "section:Results#p3",
            "quote": "suberin biosynthesis genes were induced 4-fold",
        }
        arguments.update(missing)

        result = ToolDispatcher().run(registry.get("corpus_add"), arguments)

        assert result.ok is False
        assert result.error_code == "invalid_entity"
        # Nothing entered the corpus: the rule refuses before the transaction.
        assert [entity for entity in corpus.by_session("s1") if entity.kind == "claim"] == []
    finally:
        store.close()
