"""Bounded tool-calling loop with budget and loop detection (spec §9, §13 S2)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from loom.agent.budget import Budget
from loom.agent.loop import PROMPT_PREFIX, AgentStop, LoopState, ModelDecision, run_loop
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolSpec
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

    # One recovery prompt (a user turn asking for a final answer) is spent
    # before the stop: a loop that gathered evidence must be able to report it.
    assert run.stop is AgentStop.NO_PROGRESS
    assert run.steps == 4
    assert any(item.startswith(PROMPT_PREFIX) for item in run.observations)


def test_a_nudge_lets_a_stuck_loop_finish_with_an_answer(tmp_path: Path) -> None:
    decisions = [
        ModelDecision(thought="read", tool="read_file", arguments={"path": f"missing{i}.txt"})
        for i in range(3)
    ] + [ModelDecision(thought="итог", final="отчёт по собранному")]
    calls = {"n": 0}

    def decide(observations: list[str]) -> ModelDecision:
        index = calls["n"]
        calls["n"] += 1
        return decisions[min(index, len(decisions) - 1)]

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=20),
        no_progress_window=3,
    )

    assert run.stop is AgentStop.FINAL
    assert run.final == "отчёт по собранному"
    assert any(item.startswith(PROMPT_PREFIX) for item in run.observations)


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


def test_an_unknown_tool_is_reported_in_the_reason(tmp_path: Path) -> None:
    run = run_loop(
        decide=scripted([ModelDecision(thought="?", tool="bash", arguments={})]),
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=2),
    )

    assert run.stop in {AgentStop.BUDGET, AgentStop.LOOP}
    assert any("unknown tool" in observation for observation in run.observations)


def test_successful_reads_count_as_progress(tmp_path: Path) -> None:
    for index in range(4):
        (tmp_path / f"f{index}.txt").write_text(f"content {index}", encoding="utf-8")
    decide = evolving(
        lambda step: (
            ModelDecision(thought="read", tool="read_file", arguments={"path": f"f{step % 4}.txt"})
            if step <= 4
            else ModelDecision(thought="done", final="ok")
        )
    )

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=10),
        no_progress_window=3,
    )

    assert run.stop is AgentStop.FINAL


def test_ping_pong_between_two_actions_is_detected(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b", encoding="utf-8")
    decide = evolving(
        lambda step: ModelDecision(
            thought="ping",
            tool="read_file",
            arguments={"path": "a.txt" if step % 2 else "b.txt"},
        )
    )

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=20),
        max_repeats=2,
    )

    assert run.stop is AgentStop.LOOP


def test_a_raising_tool_is_an_observation(tmp_path: Path) -> None:
    registry = make_registry(tmp_path)

    def boom(args):
        raise RuntimeError("tool bug")

    registry.register(
        ToolSpec(
            name="boom",
            description="always fails",
            effect=ToolEffect.READ,
            args_model=ToolArgs,
            run=boom,
        )
    )
    decide = scripted(
        [
            ModelDecision(thought="boom", tool="boom", arguments={}),
            ModelDecision(thought="done", final="пережил ошибку"),
        ]
    )

    journal: list[dict[str, Any]] = []
    run = run_loop(
        decide=decide, registry=registry, budget=Budget(max_steps=5), journal=journal.append
    )

    assert run.stop is AgentStop.FINAL
    assert any("tool bug" in observation for observation in run.observations)
    assert journal[0]["error_code"] == "tool_error"


def test_an_unknown_tool_is_feedback_not_a_crash(tmp_path: Path) -> None:
    decide = scripted(
        [
            ModelDecision(thought="?", tool="bash", arguments={}),
            ModelDecision(thought="done", final="ок"),
        ]
    )

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=5),
    )

    assert run.stop is AgentStop.FINAL
    assert any("unknown tool" in observation for observation in run.observations)


def test_should_stop_cancels_the_loop(tmp_path: Path) -> None:
    decide = evolving(
        lambda step: ModelDecision(
            thought="x", tool="write_file", arguments={"path": f"f{step}.txt", "content": "x"}
        )
    )

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=20),
        should_stop=lambda: True,
    )

    assert run.stop is AgentStop.CANCELLED


def test_before_tool_reports_the_call_the_loop_is_about_to_execute(tmp_path: Path) -> None:
    seen: list[ModelDecision] = []
    decide = scripted(
        [
            ModelDecision(
                thought="write",
                tool="write_file",
                arguments={"path": "a.txt", "content": "x"},
                tool_call_id="call_a",
            ),
            ModelDecision(thought="done", final="ok"),
        ]
    )

    run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=5),
        before_tool=seen.append,
    )

    assert [(decision.tool, decision.tool_call_id) for decision in seen] == [
        ("write_file", "call_a")
    ]


def test_a_tool_answer_is_written_under_the_decision_call_id(tmp_path: Path) -> None:
    from loom.agent.transcript import TranscriptEntry

    written: list[TranscriptEntry] = []
    decide = scripted(
        [
            ModelDecision(
                thought="write",
                tool="write_file",
                arguments={"path": "a.txt", "content": "x"},
                tool_call_id="call_a",
            ),
            ModelDecision(thought="done", final="ok"),
        ]
    )

    run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=5),
        on_message=written.extend,
    )

    assert [(entry.role, entry.tool_call_id) for entry in written] == [("tool", "call_a")]
    assert written[0].content.startswith("write_file: ")


def test_a_decision_without_a_call_id_writes_no_transcript(tmp_path: Path) -> None:
    """A legacy decider has no provider id to correlate an answer with."""
    written: list[object] = []
    decide = scripted(
        [
            ModelDecision(
                thought="write", tool="write_file", arguments={"path": "a.txt", "content": "x"}
            ),
            ModelDecision(thought="done", final="ok"),
        ]
    )

    run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=5),
        on_message=written.extend,
    )

    assert written == []


def test_on_state_persists_the_counters_at_each_boundary(tmp_path: Path) -> None:
    states: list[LoopState] = []
    decide = scripted(
        [
            ModelDecision(
                thought="write",
                tool="write_file",
                arguments={"path": "a.txt", "content": "x"},
                tool_call_id="call_a",
            ),
            ModelDecision(thought="done", final="ok"),
        ]
    )

    run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=5),
        on_state=states.append,
    )

    # One checkpoint after the tool boundary and one at the final answer.
    assert [state.steps for state in states] == [1, 2]
    assert states[-1].tool_calls == 1
