"""Per-tool output budgets: preview in the prompt, full text on disk."""

from __future__ import annotations

from pathlib import Path

from loom.agent.budget import Budget
from loom.agent.loop import ModelDecision, run_loop
from loom.agent.output import (
    CHARS_PER_TOKEN,
    DEFAULT_TURN_CHARS,
    MIN_RESULT_CHARS,
    MIN_TURN_CHARS,
    PINNED_TOOLS,
    apply_output_budget,
    budget_for_context_window,
)
from loom.agent.session import run_agent_session
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.agent.tools.sources.base import wrap_source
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


def test_a_small_window_shrinks_the_budget_to_the_floor() -> None:
    result_chars, turn_chars = budget_for_context_window(4_000, result_chars=12_000)

    assert result_chars == MIN_RESULT_CHARS == 8_000
    assert turn_chars == MIN_TURN_CHARS == 16_000


def test_a_medium_window_scales_between_the_floor_and_the_cap() -> None:
    result_chars, turn_chars = budget_for_context_window(16_000, result_chars=12_000)
    window_chars = 16_000 * CHARS_PER_TOKEN

    assert result_chars == int(window_chars * 0.15) == 9_600
    assert turn_chars == int(window_chars * 0.30) == 19_200


def test_a_large_window_is_capped_by_the_defaults() -> None:
    result_chars, turn_chars = budget_for_context_window(1_000_000, result_chars=12_000)

    assert result_chars == 12_000
    assert turn_chars == DEFAULT_TURN_CHARS


def test_an_unknown_window_keeps_todays_behaviour() -> None:
    assert budget_for_context_window(None, result_chars=12_000) == (12_000, DEFAULT_TURN_CHARS)
    assert budget_for_context_window(0, result_chars=12_000) == (12_000, DEFAULT_TURN_CHARS)


def test_read_file_is_never_truncated() -> None:
    text = "r" * 100_000
    spilled: list[str] = []

    def spill(tool: str, body: str) -> str:
        spilled.append(body)
        return "unused"

    result = ToolResult(ok=True, output=text)

    assert "read_file" in PINNED_TOOLS
    assert apply_output_budget(result, "read_file", spill=spill, default_chars=1_000) is result
    assert spilled == []


def test_the_passed_budget_caps_a_larger_per_tool_limit() -> None:
    # grep's own limit is 12_000; a window budget of 8_000 must win.
    result = apply_output_budget(
        ToolResult(ok=True, output="g" * 9_000),
        "grep",
        spill=lambda tool, text: "ref",
        default_chars=MIN_RESULT_CHARS,
    )

    assert result.full_output == "ref"
    assert "chars truncated" in result.summary


def test_a_truncated_fenced_result_keeps_both_source_markers() -> None:
    # A read may be larger than the tool-result budget; cutting its tail must
    # not drop the closing marker and leave data looking like the prompt (§12.1).
    text = wrap_source("literature", "PMC10234567", "p" * 30_000)

    result = apply_output_budget(
        ToolResult(ok=True, output=text), "literature", spill=lambda tool, body: "ref"
    )

    assert result.full_output == "ref"
    assert result.summary.startswith("[[source: literature PMC10234567]]")
    assert result.summary.endswith("[[/source]]")
    assert result.summary.count("[[source:") == 1
    assert result.summary.count("[[/source]]") == 1
    # The cut is announced inside the fence, not by dropping the closing marker.
    assert result.summary.index("chars truncated") < result.summary.index("[[/source]]")
    assert len(result.summary) <= 12_000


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
