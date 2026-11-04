"""Bounded tool-calling loop with budget and loop detection (spec §9, §13 S2)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from loom.agent.budget import Budget
from loom.agent.loop import AgentStop, ModelDecision, run_loop
from loom.agent.tools.base import ToolRegistry
from loom.agent.tools.files import WorkspaceFiles


def make_registry(tmp_path: Path) -> ToolRegistry:
    registry = ToolRegistry()
    WorkspaceFiles(tmp_path).register(registry)
    return registry


def scripted(decisions: list[ModelDecision]):
    calls = {"n": 0}

    def decide(observations: list[str]) -> ModelDecision:
        index = calls["n"]
        calls["n"] += 1
        return decisions[min(index, len(decisions) - 1)]

    return decide


def test_loop_runs_tools_journals_and_returns_the_final_answer(tmp_path: Path) -> None:
    journal: list[dict[str, Any]] = []
    decide = scripted(
        [
            ModelDecision(
                thought="write a note",
                tool="write_file",
                arguments={"path": "notes/a.txt", "content": "hello"},
            ),
            ModelDecision(thought="done", final="готово"),
        ]
    )

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=10),
        journal=journal.append,
    )

    assert run.stop is AgentStop.FINAL
    assert run.final == "готово"
    assert (tmp_path / "notes/a.txt").read_text(encoding="utf-8") == "hello"
    assert [row["action"] for row in journal] == ["write_file", "final"]
    assert journal[0]["artifacts"] == ["notes/a.txt"]
    assert journal[0]["inputs_hash"]


def evolving(decision_for):
    """A model whose every call differs: isolates budget from loop detection."""
    counter = {"n": 0}

    def decide(observations: list[str]) -> ModelDecision:
        counter["n"] += 1
        return decision_for(counter["n"])

    return decide


def test_loop_stops_when_the_step_budget_is_spent(tmp_path: Path) -> None:
    decide = evolving(
        lambda step: ModelDecision(
            thought="again",
            tool="write_file",
            arguments={"path": f"f{step}.txt", "content": "x"},
        )
    )

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=3),
    )

    assert run.stop is AgentStop.BUDGET
    assert run.steps == 3


def test_loop_detects_the_same_action_repeated(tmp_path: Path) -> None:
    same = ModelDecision(thought="again", tool="list_dir", arguments={"path": "."})

    run = run_loop(
        decide=scripted([same]),
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=20),
        max_repeats=2,
    )

    assert run.stop is AgentStop.LOOP
    assert run.steps == 3


def test_loop_stops_without_progress(tmp_path: Path) -> None:
    # Distinct actions (different paths) so the repeat guard cannot fire: only
    # the absence of new artifacts may stop this run.
    decide = evolving(
        lambda step: ModelDecision(
            thought="read", tool="read_file", arguments={"path": f"missing{step}.txt"}
        )
    )

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=20),
        no_progress_window=3,
    )

    assert run.stop is AgentStop.NO_PROGRESS
    assert run.steps == 3


def test_cost_is_charged_and_checked_before_the_next_call(tmp_path: Path) -> None:
    paid = ModelDecision(
        thought="paid",
        tool="list_dir",
        arguments={"path": "."},
        cost_usd=0.6,
    )

    budget = Budget(max_usd=1.0, max_steps=20)
    run = run_loop(decide=scripted([paid]), registry=make_registry(tmp_path), budget=budget)

    # Two paid calls happen, then the loop refuses a third one: the guard is
    # checked before every model call, and a call that overshoots is recorded.
    assert run.stop is AgentStop.BUDGET
    assert budget.spent_usd == 1.2
    assert run.steps == 2


def test_unknown_tool_stops_with_an_error(tmp_path: Path) -> None:
    run = run_loop(
        decide=scripted([ModelDecision(thought="?", tool="bash", arguments={})]),
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=5),
    )

    assert run.stop is AgentStop.ERROR
    assert "bash" in run.reason
