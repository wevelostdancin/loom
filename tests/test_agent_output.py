"""Per-tool output budgets: preview in the prompt, full text on disk."""

from __future__ import annotations

from pathlib import Path

from loom.agent.budget import Budget
from loom.agent.loop import ModelDecision, run_loop
from loom.agent.output import apply_output_budget
from loom.agent.session import run_agent_session
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.server.events import EventBus
from loom.server.store import SessionStore


class _Args(ToolArgs):
    path: str = "."


def test_a_short_result_is_unchanged() -> None:
    result = ToolResult(ok=True, output="short")

    assert apply_output_budget(result, "grep", spill=lambda tool, text: "unused") == result


def test_a_long_result_becomes_a_preview_plus_a_reference() -> None:
    text = "x" * 30_000
    seen: list[tuple[str, str]] = []

    def spill(tool: str, body: str) -> str:
        seen.append((tool, body))
        return ".loom/observations/grep-abc.txt"

    result = apply_output_budget(
        ToolResult(ok=True, output=text), "grep", spill=spill, default_chars=12_000
    )

    assert seen == [("grep", text)]
    assert result.full_output == ".loom/observations/grep-abc.txt"
    assert len(result.summary) < len(text)
    assert "chars truncated" in result.summary
    assert result.full_output in result.observation
    assert text[:100] in result.summary


def test_the_per_tool_limit_wins_over_the_global_default() -> None:
    result = apply_output_budget(
        ToolResult(ok=True, output="y" * 15_000),
        "grep",
        spill=lambda tool, text: "ref",
        default_chars=20_000,
    )

    assert result.full_output == "ref"


def test_run_loop_replaces_the_observation_with_the_preview() -> None:
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="dump",
            description="dump",
            effect=ToolEffect.READ,
            args_model=_Args,
            run=lambda args: ToolResult(ok=True, output="z" * 50_000),
        )
    )
    decisions = iter(
        [
            ModelDecision(thought="dump", tool="dump", arguments={"path": "."}),
            ModelDecision(thought="done", final="finished"),
        ]
    )
    journal: list[dict] = []
    seen_observations: list[list[str]] = []

    def decide(observations: list[str]) -> ModelDecision:
        seen_observations.append(list(observations))
        return next(decisions)

    run = run_loop(
        decide=decide,
        registry=registry,
        budget=Budget(max_steps=5),
        journal=journal.append,
        spill=lambda tool, text: f"ref-{tool}",
        tool_result_chars=1_000,
    )

    assert run.stop.value == "final"
    step = next(row for row in journal if row.get("kind") == "tool_call")
    assert step["full_output"] == "ref-dump"
    assert len(step["observation"]) < 2_000
    assert "chars truncated" in step["observation"]
    assert "z" * 5_000 not in seen_observations[1][0]


def test_the_session_spills_into_the_workspace(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "loom.db")
    events = EventBus(store)
    store.create_session("s1", source="test", runtime="agent")
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="dump",
            description="dump",
            effect=ToolEffect.READ,
            args_model=_Args,
            run=lambda args: ToolResult(ok=True, output="q" * 20_000),
        )
    )
    decisions = iter(
        [
            ModelDecision(thought="dump", tool="dump", arguments={"path": "."}),
            ModelDecision(thought="done", final="finished"),
        ]
    )

    run_agent_session(
        store=store,
        events=events,
        session_id="s1",
        workspace=tmp_path / "workspace",
        budget=Budget(max_steps=5),
        decider=lambda observations: next(decisions),
        registry=registry,
        tool_result_chars=1_000,
    )

    files = list((tmp_path / "workspace" / ".loom" / "observations").glob("dump-*.txt"))
    assert len(files) == 1
    assert files[0].read_text(encoding="utf-8").startswith("qqqq")
