"""Bounded tool-calling loop with budget and loop detection (spec §9, §13 S2)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from loom.agent.budget import Budget
from loom.agent.loop import (
    NO_PROGRESS_NUDGE,
    PROMPT_PREFIX,
    AgentStop,
    LoopState,
    ModelDecision,
    ToolCallArgs,
    run_loop,
)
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


def parallel_reads(*paths: str) -> ModelDecision:
    """One model turn declaring a batch of read_file calls."""
    calls = tuple(
        ToolCallArgs(tool="read_file", arguments={"path": path}, tool_call_id=f"call_{index}")
        for index, path in enumerate(paths)
    )
    first = calls[0]
    return ModelDecision(
        thought="read the batch",
        tool=first.tool,
        arguments=dict(first.arguments),
        tool_call_id=first.tool_call_id,
        tool_calls=calls,
    )


def test_one_turn_with_four_failed_parallel_calls_is_a_single_step(tmp_path: Path) -> None:
    """The idle ladder counts steps, not calls (docs/agent-auto.md §9)."""
    decide = scripted(
        [
            parallel_reads("missing1.txt", "missing2.txt", "missing3.txt", "missing4.txt"),
            ModelDecision(thought="итог", final="данных нет"),
        ]
    )

    run = run_loop(decide=decide, registry=make_registry(tmp_path), budget=Budget(max_steps=10))

    assert run.stop is AgentStop.FINAL
    assert run.steps == 2
    assert not any(NO_PROGRESS_NUDGE in item for item in run.observations)


def test_a_mixed_batch_with_one_fresh_result_is_not_an_idle_step(tmp_path: Path) -> None:
    """One successful call re-arms the ladder; its failed siblings are one step."""
    for index in range(4):
        (tmp_path / f"ok{index}.txt").write_text(f"content {index}", encoding="utf-8")
    turns = [
        parallel_reads(
            f"ok{index}.txt",
            f"missing{index}-a.txt",
            f"missing{index}-b.txt",
            f"missing{index}-c.txt",
        )
        for index in range(4)
    ]
    decide = scripted([*turns, ModelDecision(thought="итог", final="ok")])

    run = run_loop(decide=decide, registry=make_registry(tmp_path), budget=Budget(max_steps=10))

    assert run.stop is AgentStop.FINAL
    assert run.steps == 5
    assert not any(NO_PROGRESS_NUDGE in item for item in run.observations)


def test_three_idle_steps_nudge_and_do_not_halt(tmp_path: Path) -> None:
    idle_turns = [
        ModelDecision(thought="read", tool="read_file", arguments={"path": f"missing{index}.txt"})
        for index in range(3)
    ]
    decide = scripted([*idle_turns, ModelDecision(thought="итог", final="по собранному")])

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=10),
        no_progress_window=3,
    )

    assert run.stop is AgentStop.FINAL
    assert run.final == "по собранному"
    assert any(NO_PROGRESS_NUDGE in item for item in run.observations)


def test_four_idle_steps_halt_with_the_step_count_in_the_reason(tmp_path: Path) -> None:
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
    assert run.steps == 4
    assert run.reason == "4 steps in a row produced no new artifacts"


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


def test_parallel_calls_run_concurrently_and_the_exclusive_waits(tmp_path: Path) -> None:
    """Parallel-safe calls share a group; an exclusive call is a barrier (§2.1)."""
    import threading

    from loom.agent.loop import MAX_PARALLEL_TOOL_CALLS, ToolCallArgs
    from loom.agent.tools.base import ToolResult

    assert MAX_PARALLEL_TOOL_CALLS == 4
    barrier = threading.Barrier(2, timeout=5)
    lock = threading.Lock()
    finished: list[str] = []
    seen_at_exclusive: list[int] = []

    def slow_read(arguments):
        # Releasing the barrier needs both calls inside at once: a sequential
        # executor would time out here and fail the test.
        barrier.wait()
        with lock:
            finished.append("parallel")
        return ToolResult(ok=True, output="read")

    def write(arguments):
        seen_at_exclusive.append(len(finished))
        return ToolResult(ok=True, output="wrote")

    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="slow_read",
            description="slow read",
            effect=ToolEffect.READ,
            args_model=ToolArgs,
            run=slow_read,
            parallel_safe=True,
        )
    )
    registry.register(
        ToolSpec(
            name="write",
            description="write",
            effect=ToolEffect.WRITE,
            args_model=ToolArgs,
            run=write,
        )
    )
    decide = scripted(
        [
            ModelDecision(
                thought="два чтения и запись",
                tool_calls=(
                    ToolCallArgs(tool="slow_read", tool_call_id="call_a"),
                    ToolCallArgs(tool="slow_read", tool_call_id="call_b"),
                    ToolCallArgs(tool="write", tool_call_id="call_c"),
                ),
            ),
            ModelDecision(thought="done", final="готово"),
        ]
    )

    run = run_loop(decide=decide, registry=registry, budget=Budget(max_steps=5))

    assert run.stop is AgentStop.FINAL
    assert sorted(finished) == ["parallel", "parallel"]
    # The exclusive call ran alone, only after the whole parallel group ended.
    assert seen_at_exclusive == [2]
    assert run.observations.count("slow_read: read") == 2
    assert "write: wrote" in run.observations


def test_a_batch_of_calls_is_answered_and_history_stays_paired(tmp_path: Path) -> None:
    from loom.agent.loop import ToolCallArgs
    from loom.agent.transcript import TranscriptEntry

    written: list[TranscriptEntry] = []
    decide = scripted(
        [
            ModelDecision(
                thought="два чтения",
                tool_calls=(
                    ToolCallArgs(tool="list_dir", arguments={"path": "."}, tool_call_id="call_a"),
                    ToolCallArgs(tool="list_dir", arguments={"path": "."}, tool_call_id="call_b"),
                ),
            ),
            ModelDecision(thought="done", final="готово"),
        ]
    )

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=5),
        on_message=written.extend,
    )

    assert run.stop is AgentStop.FINAL
    # Every declared call has exactly one answer, under its own id.
    assert [entry.tool_call_id for entry in written] == ["call_a", "call_b"]
    assert all(entry.content.startswith("list_dir: ") for entry in written)


def test_a_stop_mid_batch_answers_the_unexecuted_calls(tmp_path: Path) -> None:
    """A call that never ran is answered "not executed": the history stays paired."""
    from loom.agent.loop import ToolCallArgs
    from loom.agent.transcript import TranscriptEntry

    written: list[TranscriptEntry] = []
    checks = {"n": 0}

    def should_stop() -> bool:
        checks["n"] += 1
        # The top-of-loop check and the first call pass; the stop lands mid-batch.
        return checks["n"] > 2

    decide = scripted(
        [
            ModelDecision(
                thought="запись и чтение",
                tool_calls=(
                    ToolCallArgs(
                        tool="write_file",
                        arguments={"path": "a.txt", "content": "x"},
                        tool_call_id="call_a",
                    ),
                    ToolCallArgs(
                        tool="read_file", arguments={"path": "a.txt"}, tool_call_id="call_b"
                    ),
                ),
            )
        ]
    )

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=5),
        should_stop=should_stop,
        on_message=written.extend,
    )

    assert run.stop is AgentStop.CANCELLED
    answers = {entry.tool_call_id: entry.content for entry in written}
    assert answers["call_a"].startswith("write_file: ")
    assert answers["call_b"] == "read_file: not executed: cancelled by the operator"


def test_a_repeated_batch_stops_and_answers_every_call(tmp_path: Path) -> None:
    """The repeat guard applies to every call of a batch (guard logic unchanged)."""
    from loom.agent.loop import ToolCallArgs
    from loom.agent.transcript import TranscriptEntry

    written: list[TranscriptEntry] = []
    decide = scripted(
        [
            ModelDecision(
                thought="три одинаковых чтения",
                tool_calls=tuple(
                    ToolCallArgs(tool="list_dir", arguments={"path": "."}, tool_call_id=f"call_{i}")
                    for i in (1, 2, 3)
                ),
            )
        ]
    )

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=5),
        max_repeats=2,
        on_message=written.extend,
    )

    assert run.stop is AgentStop.LOOP
    # The guard fired before the group was dispatched: nothing ran, yet every
    # declared call has exactly one answer.
    assert run.observations == ()
    assert [entry.tool_call_id for entry in written] == ["call_1", "call_2", "call_3"]
    assert all("not executed" in entry.content for entry in written)
    assert "repeated 3 times" in written[-1].content


def test_steer_messages_become_user_turns_at_the_step_boundary(tmp_path: Path) -> None:
    """Spec §1.2: a queued operator message is a user turn before the next call."""
    from loom.agent.transcript import USER, TranscriptEntry

    written: list[TranscriptEntry] = []
    seen: list[list[str]] = []
    queue: list[str] = []

    def decide(observations: list[str]) -> ModelDecision:
        seen.append([entry.content for entry in written])
        if len(seen) == 1:
            queue.append("считай только образец S1")  # the operator steers mid-step
            return ModelDecision(
                thought="запишу",
                tool="write_file",
                arguments={"path": "a.txt", "content": "x"},
                tool_call_id="call_1",
            )
        return ModelDecision(thought="готово", final="ответ")

    def steer() -> list[str]:
        items, queue[:] = list(queue), []
        return items

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=10),
        steer=steer,
        on_message=written.extend,
    )

    assert run.stop is AgentStop.FINAL
    # The tool answer of the first step comes first, then the steer user turn,
    # and only then the model is asked again: the order the operator wrote it.
    assert [entry.role for entry in written] == ["tool", USER]
    assert written[0].tool_call_id == "call_1"
    assert written[1].content == "считай только образец S1"
    assert seen[0] == []
    assert seen[1] == [written[0].content, "считай только образец S1"]


def test_pause_before_stops_at_the_boundary_and_a_resume_continues_the_counters(
    tmp_path: Path,
) -> None:
    """Spec §1.2: pause keeps the LoopState; the resumed run continues it."""
    pause = {"on": False}
    counter = {"n": 0}

    def decide(observations: list[str]) -> ModelDecision:
        counter["n"] += 1
        if counter["n"] == 1:
            pause["on"] = True  # the operator pauses during the first step
            return ModelDecision(
                thought="шаг",
                tool="write_file",
                arguments={"path": "one.txt", "content": "1"},
            )
        return ModelDecision(thought="готово", final="ответ")

    first = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=10),
        pause_before=lambda current: pause["on"],
    )

    assert first.stop is AgentStop.PAUSED
    assert first.state is not None and first.state.steps == 1

    pause["on"] = False
    second = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=10),
        state=first.state,
        pause_before=lambda current: pause["on"],
    )

    assert second.stop is AgentStop.FINAL
    assert second.final == "ответ"
    assert second.steps == 2  # continued from 1, not restarted


def bounded(decision_for, limit: int = 30):
    """A decider that refuses to spin forever.

    Anti-loop guards must stop these runs within a few steps; the cap turns an
    unbounded loop into a loud failure instead of a hung test.
    """
    counter = {"n": 0}

    def decide(observations: list[str]) -> ModelDecision:
        counter["n"] += 1
        if counter["n"] > limit:
            raise RuntimeError("the loop did not stop")
        return decision_for(counter["n"])

    return decide


def test_error_paths_count_as_no_progress(tmp_path: Path) -> None:
    """Budgets of 0 are unlimited: only the guards may stop this run."""
    decide = bounded(lambda step: ModelDecision(thought="?", tool=f"nope{step}", arguments={}))

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(),
        no_progress_window=3,
    )

    # An error observation is no new artifact: the nudge is spent, and a second
    # no-progress step stops the run instead of spinning on error paths.
    assert run.stop is AgentStop.NO_PROGRESS
    assert run.steps == 4
    assert any(item.startswith(PROMPT_PREFIX) for item in run.observations)


def test_a_repeated_unknown_tool_is_stopped_by_the_repeat_guard(tmp_path: Path) -> None:
    """The repeat guard sees an action before the registry lookup does."""
    same = ModelDecision(thought="?", tool="ghost", arguments={})
    decide = bounded(lambda step: same)

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(),
        max_repeats=2,
    )

    assert run.stop is AgentStop.LOOP
    assert run.steps == 3
    assert any("unknown tool" in observation for observation in run.observations)


# -- guardrail ladder (Hermes tool_guardrails pattern) -----------------------


def test_the_ladder_warns_once_before_the_legacy_repeat_stop(tmp_path: Path) -> None:
    """A repeated action warns at 2 and the legacy stop still fires at 3."""
    from loom.agent.tools.base import ToolResult

    counter = {"n": 0}

    def tick(arguments):
        counter["n"] += 1
        # A different observation each time: only the repeated *action* ladder
        # may fire, not the repeated-result one.
        return ToolResult(ok=True, output=f"tick {counter['n']}")

    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="tick",
            description="counts",
            effect=ToolEffect.READ,
            args_model=ToolArgs,
            run=tick,
        )
    )
    run = run_loop(
        decide=scripted([ModelDecision(thought="again", tool="tick", arguments={})]),
        registry=registry,
        budget=Budget(max_steps=20),
        max_repeats=2,
    )

    assert run.stop is AgentStop.LOOP
    assert run.steps == 3
    warnings = [item for item in run.observations if item.startswith(PROMPT_PREFIX)]
    assert len(warnings) == 1
    assert "change the approach" in warnings[0]


def test_repeated_results_warn_then_halt_with_the_ladder(tmp_path: Path) -> None:
    from loom.agent.tools.base import ToolResult

    class StepArgs(ToolArgs):
        step: int = 0

    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="echo",
            description="same result",
            effect=ToolEffect.READ,
            args_model=StepArgs,
            run=lambda arguments: ToolResult(ok=True, output="same"),
        )
    )
    decide = evolving(
        lambda step: ModelDecision(thought="again", tool="echo", arguments={"step": step})
    )

    run = run_loop(decide=decide, registry=registry, budget=Budget(max_steps=10))

    assert run.stop is AgentStop.LOOP
    assert run.steps == 3
    assert run.reason == "the same result was repeated 3 times"
    warnings = [item for item in run.observations if item.startswith(PROMPT_PREFIX)]
    assert len(warnings) == 1
    assert "change the approach" in warnings[0]


def test_a_new_artifact_resets_the_repeated_result_counter(tmp_path: Path) -> None:
    (tmp_path / "f1.txt").write_text("same", encoding="utf-8")
    (tmp_path / "f2.txt").write_text("same", encoding="utf-8")
    decide = evolving(
        lambda step: {
            1: ModelDecision(thought="read", tool="read_file", arguments={"path": "f1.txt"}),
            2: ModelDecision(thought="read", tool="read_file", arguments={"path": "f2.txt"}),
            3: ModelDecision(
                thought="write",
                tool="write_file",
                arguments={"path": "new.txt", "content": "new"},
            ),
            4: ModelDecision(thought="read", tool="read_file", arguments={"path": "f1.txt"}),
        }.get(step, ModelDecision(thought="done", final="ok"))
    )

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=10),
    )

    assert run.stop is AgentStop.FINAL
    assert run.steps == 5
    # The warning was spent once; the artifact re-armed the counter, so the
    # identical observations after it never reach the halt.
    warnings = [item for item in run.observations if item.startswith(PROMPT_PREFIX)]
    assert len(warnings) == 1


def test_the_legacy_repeat_stop_fires_at_the_configured_threshold(tmp_path: Path) -> None:
    from loom.agent.tools.base import ToolResult

    counter = {"n": 0}

    def tick(arguments):
        counter["n"] += 1
        return ToolResult(ok=True, output=f"tick {counter['n']}")

    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="tick",
            description="counts",
            effect=ToolEffect.READ,
            args_model=ToolArgs,
            run=tick,
        )
    )
    run = run_loop(
        decide=scripted([ModelDecision(thought="again", tool="tick", arguments={})]),
        registry=registry,
        budget=Budget(max_steps=20),
        max_repeats=4,
    )

    assert run.stop is AgentStop.LOOP
    assert run.steps == 5
    assert run.reason == "the same action was repeated 5 times"


def test_the_default_profiles_keep_the_legacy_repeat_threshold(tmp_path: Path) -> None:
    """smart/manual still stop at the third repeat, not at the ladder's fourth.

    The ladder's repeated-action halt is 4 for the default profiles; letting it
    raise the legacy stop moved the stop to the fourth repeat. Only a profile
    that tolerates more repeats than the legacy stop (free warns at 6) may move
    it.
    """
    from loom.agent.policy import HITL_PROFILES
    from loom.agent.tools.base import ToolResult

    def run_profile(name: str):
        counter = {"n": 0}

        def tick(arguments):
            counter["n"] += 1
            return ToolResult(ok=True, output=f"tick {counter['n']}")

        registry = ToolRegistry()
        registry.register(
            ToolSpec(
                name="tick",
                description="counts",
                effect=ToolEffect.READ,
                args_model=ToolArgs,
                run=tick,
            )
        )
        return run_loop(
            decide=scripted([ModelDecision(thought="again", tool="tick", arguments={})]),
            registry=registry,
            budget=Budget(max_steps=20),
            max_repeats=2,
            guardrails=HITL_PROFILES[name].guardrails,
        )

    for name in ("smart", "manual"):
        run = run_profile(name)

        assert run.stop is AgentStop.LOOP, name
        assert run.steps == 3, name
        assert run.reason == "the same action was repeated 3 times", name


# -- chat liveness: commentary and started calls ----------------------------


def test_a_turn_publishes_its_commentary_once_and_never_the_final_answer(
    tmp_path: Path,
) -> None:
    """The why-before-a-tool-batch is a message of its own, not a step rationale."""
    commentary: list[str] = []
    starts: list[tuple[str, str, str]] = []
    decide = scripted(
        [
            ModelDecision(
                thought="сначала посмотрю файлы", tool="list_dir", arguments={"path": "."}
            ),
            ModelDecision(thought="итог", final="готово"),
        ]
    )

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=5),
        on_commentary=commentary.append,
        on_tool_start=lambda call, thought, thinking: starts.append((call.tool, thought, thinking)),
    )

    assert run.stop is AgentStop.FINAL
    # Once, for the tool turn; the final answer rides in its own agent_step.
    assert commentary == ["сначала посмотрю файлы"]
    assert starts == [("list_dir", "сначала посмотрю файлы", "")]


def test_tool_start_is_reported_before_the_handler_runs(tmp_path: Path) -> None:
    """A 47 s call must show up on screen when it starts, not when it returns."""
    from loom.agent.tools.base import ToolResult

    order: list[str] = []
    rows: list[dict[str, Any]] = []

    def probe(arguments):
        order.append("handler")
        return ToolResult(ok=True, output="probed")

    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="probe",
            description="probe",
            effect=ToolEffect.READ,
            args_model=ToolArgs,
            run=probe,
        )
    )
    decide = scripted(
        [
            ModelDecision(thought="проверю", tool="probe", arguments={}, tool_call_id="call_1"),
            ModelDecision(thought="done", final="ok"),
        ]
    )

    def journal(row: dict[str, Any]) -> None:
        rows.append(row)
        order.append("record:" + str(row.get("kind")))

    run = run_loop(
        decide=decide,
        registry=registry,
        budget=Budget(max_steps=5),
        journal=journal,
        on_tool_start=lambda call, thought, thinking: order.append(
            "start:" + str(call.tool_call_id)
        ),
    )

    assert run.stop is AgentStop.FINAL
    # Start, then the handler, then its result: the UI has a row while it works.
    assert order[:3] == ["start:call_1", "handler", "record:tool_call"]
    # The result carries the same call id, so the UI settles that very row.
    assert [row["call_id"] for row in rows if row["kind"] == "tool_call"] == ["call_1"]


def test_a_policy_denied_call_is_never_announced_as_started(tmp_path: Path) -> None:
    """The tool never runs, so no tool_started row may claim it did."""
    from loom.agent.policy import EffectPolicy

    starts: list[str] = []
    decide = scripted(
        [
            ModelDecision(
                thought="запишу",
                tool="write_file",
                arguments={"path": "a.txt", "content": "x"},
                tool_call_id="call_denied",
            ),
            ModelDecision(thought="done", final="ok"),
        ]
    )

    run = run_loop(
        decide=decide,
        registry=make_registry(tmp_path),
        budget=Budget(max_steps=5),
        policy=EffectPolicy(workspace=tmp_path, deny_globs=("*.txt",)),
        on_tool_start=lambda call, thought, thinking: starts.append(call.tool),
    )

    assert run.stop is AgentStop.FINAL
    assert starts == []
    assert not (tmp_path / "a.txt").exists()
