"""Delegated runs: one `delegate` tool, a read-only subset, one answer."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from loom.agent.guardrails import FREE_GUARDRAILS
from loom.agent.loop import AgentRun, AgentStop, ModelDecision
from loom.agent.model import ChatModelDecider
from loom.agent.output import apply_output_budget
from loom.agent.policy import EffectPolicy
from loom.agent.subagent import (
    DELEGATE_HISTORY_FACT,
    FORBIDDEN_TOOLS,
    MAX_HISTORY_ENTRIES,
    MAX_SAVED_DELEGATES,
    PARTIAL_STOPS,
    DelegateHistoryStore,
    DelegateTool,
    _with_delegate_id,
    partial_report,
    run_subagent,
    subagent_registry,
)
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.agent.transcript import ASSISTANT, SYSTEM, USER, TranscriptEntry
from loom.store import SessionStore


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
    registry.register(_tool("delegate", ToolEffect.READ))
    return registry


def _recon(task: str, registry: ToolRegistry) -> Any:
    """A recon decider factory that answers without reading anything."""
    return lambda observations: ModelDecision(thought="", final=f"report for {task}")


def test_the_subset_is_read_only_and_never_reaches_a_forbidden_tool() -> None:
    subset = subagent_registry(_parent())

    # recon keeps the sandboxed REPL (it writes only inside the workspace) and
    # still never reaches a mutating or planning tool.
    assert sorted(subset.all()) == ["grep", "read_file", "run_python"]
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


def test_recon_mode_returns_the_delegated_answer() -> None:
    seen: list[str] = []

    def factory(task: str, registry: ToolRegistry) -> Any:
        seen.append(task)
        return lambda observations: ModelDecision(thought="", final=f"report for {task}")

    tool = DelegateTool(parent=_parent(), recon_factory=factory)

    result = tool.run({"task": "inspect /data/run42", "mode": "recon", "max_steps": 3})

    assert result.ok is True
    assert result.observation == "report for inspect /data/run42"
    assert result.summary.startswith("delegate(recon)")
    assert seen == ["inspect /data/run42"]


def test_the_tool_refuses_an_empty_task() -> None:
    tool = DelegateTool(parent=_parent(), recon_factory=_recon)

    result = tool.run({"task": "   ", "mode": "recon"})

    assert result.ok is False
    assert "task" in (result.error or "")


def test_the_tool_refuses_an_unknown_mode() -> None:
    tool = DelegateTool(parent=_parent(), recon_factory=_recon)

    result = tool.run({"task": "look", "mode": "browse"})

    assert result.ok is False
    assert "mode" in (result.error or "")


def test_the_tool_reports_a_factory_that_cannot_start() -> None:
    def factory(task: str, registry: ToolRegistry) -> Any:
        raise RuntimeError("no model configured")

    tool = DelegateTool(parent=_parent(), recon_factory=factory)

    result = tool.run({"task": "look", "mode": "recon"})

    assert result.ok is False
    assert "no model configured" in (result.error or "")


def test_a_recon_child_cannot_delegate_again() -> None:
    """A recon child has no depth counter, so it gets no delegation at all."""
    from loom.agent.tools.research import NEVER_DELEGATED

    subset = subagent_registry(_parent())

    assert "delegate" in FORBIDDEN_TOOLS
    assert "delegate" not in subset.all()
    # The research child registry is built from the parent, so it must refuse
    # the same names on its own side.
    assert "delegate" in NEVER_DELEGATED
    assert "memory_add" in NEVER_DELEGATED


def test_a_research_child_cannot_queue_promotion_proposals() -> None:
    """promote declares READ; a recon child must not queue operator decisions."""
    from loom.agent.tools.research import NEVER_DELEGATED, research_registry

    parent = _parent()
    parent.register(_tool("promote", ToolEffect.READ))

    child = research_registry(parent)

    assert "promote" in NEVER_DELEGATED
    assert "promote" not in child.all()
    assert "read_file" in child.all()


def test_the_model_cannot_ask_for_an_unbounded_run() -> None:
    import pytest as pytest_module
    from pydantic import ValidationError

    from loom.agent.subagent import DelegateArgs

    with pytest_module.raises(ValidationError):
        DelegateArgs(task="look", mode="recon", max_steps=10_000)


def test_a_long_answer_is_marked_as_truncated() -> None:
    from loom.agent.subagent import MAX_ANSWER_CHARS

    subset = subagent_registry(_parent())
    result = run_subagent(
        registry=subset,
        decide=lambda observations: ModelDecision(thought="", final="x" * (MAX_ANSWER_CHARS + 10)),
    )

    assert result.final is not None
    assert result.final.endswith("[… truncated]")


# -- partial results: a cut-off child hands over what it read -----------------


class _AlwaysCallingModel:
    """A child model that never answers: every turn reads the same file."""

    def __init__(self) -> None:
        self.calls = 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.calls += 1
        return SimpleNamespace(
            content="look",
            tool_calls=[{"id": f"c{self.calls}", "name": "read_file", "args": {"path": "a"}}],
            usage_metadata=None,
        )


def _always_reads(observations: list[str]) -> ModelDecision:
    return ModelDecision(thought="read", tool="read_file", arguments={"path": "a"})


def test_a_child_cut_off_by_its_budget_returns_partial_findings() -> None:
    """The verbatim bug: budget out, 18 steps of work, zero on the way back."""
    subset = subagent_registry(_parent())

    result = run_subagent(registry=subset, decide=_always_reads, max_steps=2)

    assert result.ok is False
    assert result.partial is True
    assert result.stop == "budget"
    assert result.steps == 2
    assert result.error is not None
    assert result.error.startswith(
        "⚠ ЧАСТИЧНЫЙ РЕЗУЛЬТАТ: делегированный прогон остановлен (budget:"
    )
    assert "шагов: 2" in result.error
    # What the child read travels back, and the excerpt is also in the payload.
    assert result.error.count("read_file: read_file ok") == 2
    assert "read_file: read_file ok" in result.findings


def test_a_no_progress_stop_returns_partial_findings() -> None:
    """A stalled child is still a child that read something."""
    # Distinct failures (not distinct successes): a successful read is progress,
    # so only a run of failed reads can stall the no-progress ladder.
    subset = ToolRegistry()
    subset.register(
        ToolSpec(
            name="read_file",
            description="read_file",
            effect=ToolEffect.READ,
            args_model=_Args,
            run=lambda args: ToolResult(ok=False, error=f"no such file: {args['path']}"),
        )
    )
    counter = {"n": 0}

    def decide(observations: list[str]) -> ModelDecision:
        counter["n"] += 1
        return ModelDecision(
            thought="read", tool="read_file", arguments={"path": f"missing{counter['n']}.txt"}
        )

    result = run_subagent(registry=subset, decide=decide, max_steps=10)

    assert result.ok is False
    assert result.partial is True
    assert result.stop == "no_progress"
    assert result.error is not None and result.error.startswith("⚠ ЧАСТИЧНЫЙ РЕЗУЛЬТАТ")
    # The evidence, not the loop's own steering prompt, is what travels back.
    assert "read_file: no such file: missing4.txt" in result.error
    assert "Не вызывай инструменты" not in result.error


def test_a_partial_result_with_no_observations_says_so() -> None:
    """Zero observations must be explicit, never an empty-looking partial."""
    message, findings = partial_report(
        AgentRun(stop=AgentStop.BUDGET, reason="step budget exhausted (0/0)", steps=0)
    )

    assert message.startswith("⚠ ЧАСТИЧНЫЙ РЕЗУЛЬТАТ: делегированный прогон остановлен")
    assert "наблюдений нет" in message
    assert "наблюдений нет" in findings


def test_a_clean_answer_is_not_marked_partial() -> None:
    subset = subagent_registry(_parent())

    result = run_subagent(
        registry=subset,
        decide=lambda observations: ModelDecision(thought="", final="3 samples, 2 conditions"),
    )

    assert result.ok is True
    assert result.partial is False
    assert result.findings == ""
    assert result.error is None
    assert result.final == "3 samples, 2 conditions"


def test_a_cancelled_child_stays_a_plain_failure() -> None:
    """Cancellation is not a budget stop: there is no evidence to hand over."""
    subset = subagent_registry(_parent())

    result = run_subagent(
        registry=subset,
        decide=_always_reads,
        should_stop=lambda: True,
    )

    assert result.ok is False
    assert result.partial is False
    assert result.stop == "cancelled"
    assert result.error is not None and "⚠ ЧАСТИЧНЫЙ РЕЗУЛЬТАТ" not in result.error


def test_the_delegate_tool_returns_partial_evidence_for_a_cut_off_recon() -> None:
    def factory(task: str, registry: ToolRegistry) -> Any:
        return _always_reads

    tool = DelegateTool(parent=_parent(), recon_factory=factory)

    result = tool.run({"task": "inspect /data", "mode": "recon", "max_steps": 2})

    assert result.ok is False
    assert result.data["partial"] is True
    assert result.data["steps"] == 2
    assert result.data["stop"] == "budget"
    assert result.data["mode"] == "recon"
    assert result.error is not None
    assert result.error.startswith(
        "⚠ ЧАСТИЧНЫЙ РЕЗУЛЬТАТ: делегированный прогон остановлен (budget:"
    )
    assert "read_file: read_file ok" in result.output
    assert result.summary.endswith("(partial)")


def test_research_mode_returns_partial_findings_when_cut_off() -> None:
    parent = _parent()
    tool = DelegateTool(parent=parent, model_factory=_AlwaysCallingModel)

    result = tool.run({"task": "sweep", "mode": "research", "max_steps": 2})

    assert result.ok is False
    assert result.data["partial"] is True
    assert result.data["mode"] == "research"
    assert result.data["stop"] == "budget"
    # The continuation note leads the text; the partial report follows it.
    assert result.error is not None and "⚠ ЧАСТИЧНЫЙ РЕЗУЛЬТАТ" in result.error
    assert "read_file: read_file ok" in result.error


def test_critic_mode_returns_partial_findings_when_cut_off() -> None:
    parent = _parent()
    tool = DelegateTool(parent=parent, model_factory=_AlwaysCallingModel)

    result = tool.run({"task": "review", "mode": "critic", "max_steps": 2})

    assert result.ok is False
    assert result.data["partial"] is True
    assert result.data["mode"] == "critic"
    assert result.error is not None and "⚠ ЧАСТИЧНЫЙ РЕЗУЛЬТАТ" in result.error
    assert "read_file: read_file ok" in result.error


def test_the_delegate_id_reaches_the_model_not_only_the_journal() -> None:
    """data is a journal fact: an id only there is invisible to the provider."""
    parent = _parent()
    result = DelegateTool(parent=parent, model_factory=_AlwaysCallingModel).run(
        {"task": "sweep", "mode": "research"}
    )

    delegate_id = result.data["delegate_id"]
    assert delegate_id.startswith("research-")
    assert delegate_id in (result.error or result.output)


def test_recon_respects_the_preset_compute_permission() -> None:
    """Explore hands the child run_python; the asking presets keep it out."""
    seen: list[set[str]] = []

    def factory(task: str, registry: ToolRegistry) -> Any:
        seen.append(set(registry.all()))
        return lambda observations: ModelDecision(thought="", final="ok")

    parent = _parent()
    DelegateTool(parent=parent, recon_factory=factory, allow_compute=True).run(
        {"task": "look", "mode": "recon"}
    )
    DelegateTool(parent=parent, recon_factory=factory, allow_compute=False).run(
        {"task": "look", "mode": "recon"}
    )

    assert "run_python" in seen[0]
    assert "run_python" not in seen[1]


def test_a_child_that_cannot_build_its_model_is_a_tool_error() -> None:
    """A provider that cannot start is a delegation failure, not a parent crash."""

    def boom() -> Any:
        raise RuntimeError("no api key for the child model")

    parent = _parent()
    for mode in ("research", "critic"):
        result = DelegateTool(parent=parent, model_factory=boom).run(
            {"task": "sweep", "mode": mode}
        )
        assert result.ok is False
        assert result.error_code == "delegate_failed"
        assert "no api key" in (result.error or "")


def test_the_child_decider_gets_the_deployment_limits() -> None:
    """A delegated run compacts and prunes like the parent, not with defaults."""
    config = SimpleNamespace(
        agent_compact_tokens=1_234,
        agent_compact_tail_tokens=4_321,
        agent_prune_tool_chars=9_999,
    )
    tool = DelegateTool(
        parent=_parent(),
        model_factory=lambda: _AlwaysCallingModel(),
        config=config,
    )

    decider = tool._child_decider(_AlwaysCallingModel(), task="sweep", tools=[], system="system")

    assert decider._compact_tokens == 1_234
    assert decider._compact_tail_tokens == 4_321
    assert decider._prune_tool_chars == 9_999
    # The seeded system+task rows carry synthetic seqs, so compaction can name
    # the range it covers (an in-memory child has no store row to stamp them).
    assert [entry.seq for entry in decider._history] == [1, 2]


def test_the_delegated_decider_keeps_a_20k_tool_result_by_default() -> None:
    """Research/critic children are built without the arg: the default must be 20k."""
    decider = ChatModelDecider(_AlwaysCallingModel(), task="t")

    assert decider._prune_tool_chars == 20_000
    assert AgentStop.BUDGET in PARTIAL_STOPS and AgentStop.LOOP in PARTIAL_STOPS


# -- continuation: resume a child from its saved transcript -------------------


class _ScriptedModel:
    """A child model that records the messages it sees and answers once."""

    def __init__(self, final: str, seen: list[list[Any]]) -> None:
        self._final = final
        self._seen = seen

    def bind_tools(self, tools: Any) -> _ScriptedModel:
        return self

    def invoke(self, messages: list[Any]) -> SimpleNamespace:
        self._seen.append(list(messages))
        return SimpleNamespace(content=self._final, tool_calls=[], usage_metadata=None)


def _memory_store() -> tuple[DelegateHistoryStore, dict[str, Any]]:
    backing: dict[str, Any] = {}

    def load() -> Any:
        return backing.get("payload")

    def save(payload: Any) -> None:
        backing["payload"] = payload

    return DelegateHistoryStore(load=load, save=save), backing


def test_a_research_child_continues_from_its_saved_transcript() -> None:
    seen: list[list[Any]] = []
    finals = iter(["first answer", "second answer"])
    store, backing = _memory_store()
    tool = DelegateTool(
        parent=_parent(),
        model_factory=lambda: _ScriptedModel(next(finals), seen),
        history_store=store,
    )

    first = tool.run({"task": "sweep the papers", "mode": "research"})
    assert first.ok is True
    delegate_id = first.data["delegate_id"]
    assert delegate_id.startswith("research-")

    second = tool.run({"task": "now the methods", "mode": "research", "continue_id": delegate_id})

    assert second.ok is True
    assert "second answer" in second.output
    assert second.data["delegate_id"] == delegate_id
    assert len(seen) == 2
    first_turn = [str(message.content) for message in seen[0]]
    continued = [str(message.content) for message in seen[1]]
    assert "sweep the papers" in first_turn
    # The continuation saw the first transcript and the new USER turn, not a
    # fresh session: that is the whole point of continue_id.
    assert "sweep the papers" in continued
    assert "first answer" in continued
    assert "now the methods" in continued
    stored = backing["payload"]["histories"][0]
    assert stored["mode"] == "research"
    assert any(entry["content"] == "sweep the papers" for entry in stored["entries"])


def test_a_continued_transcript_stamps_seqs_above_the_stored_ones() -> None:
    seen: list[list[Any]] = []
    finals = iter(["first answer", "second answer"])
    store, backing = _memory_store()
    tool = DelegateTool(
        parent=_parent(),
        model_factory=lambda: _ScriptedModel(next(finals), seen),
        history_store=store,
    )

    first = tool.run({"task": "one", "mode": "research"})
    delegate_id = first.data["delegate_id"]
    before = [entry["seq"] for entry in backing["payload"]["histories"][0]["entries"]]

    tool.run({"task": "two", "mode": "research", "continue_id": delegate_id})

    after = [entry["seq"] for entry in backing["payload"]["histories"][0]["entries"]]
    assert after[: len(before)] == before
    new = after[len(before) :]
    assert new
    assert min(new) > max(before)


def test_continue_refuses_unknown_recon_mismatched_and_pending_ids() -> None:
    store, backing = _memory_store()
    seen: list[list[Any]] = []
    finals = iter(["answer"])
    tool = DelegateTool(
        parent=_parent(),
        model_factory=lambda: _ScriptedModel(next(finals), seen),
        recon_factory=_recon,
        history_store=store,
    )

    unknown = tool.run({"task": "x", "mode": "research", "continue_id": "research-nope"})
    assert unknown.ok is False
    assert unknown.error_code == "unknown_delegate"

    recon = tool.run({"task": "look", "mode": "recon"})
    assert recon.ok is True
    recon_id = recon.data["delegate_id"]
    assert recon_id.startswith("recon-")
    refused = tool.run({"task": "x", "mode": "recon", "continue_id": recon_id})
    assert refused.ok is False
    assert refused.error_code == "not_continuable"

    research = tool.run({"task": "sweep", "mode": "research"})
    research_id = research.data["delegate_id"]
    mismatched = tool.run({"task": "x", "mode": "critic", "continue_id": research_id})
    assert mismatched.ok is False
    assert mismatched.error_code == "mode_mismatch"

    backing["payload"] = {
        "version": 1,
        "histories": [
            {
                "delegate_id": "research-pending",
                "mode": "research",
                "entries": [
                    {
                        "role": "system",
                        "content": "system",
                        "tool_call_id": None,
                        "tool_calls": [],
                        "seq": 1,
                    },
                    {
                        "role": "user",
                        "content": "task",
                        "tool_call_id": None,
                        "tool_calls": [],
                        "seq": 2,
                    },
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_call_id": None,
                        "tool_calls": [{"id": "c1", "name": "read_file", "args": {"path": "a"}}],
                        "seq": 3,
                    },
                ],
            }
        ],
    }
    pending = tool.run({"task": "x", "mode": "research", "continue_id": "research-pending"})
    assert pending.ok is False
    assert pending.error_code == "pending_calls"
    assert "read_file (c1)" in (pending.error or "")
    # None of the refusals reached a model call.
    assert len(seen) == 1


def test_the_oldest_saved_transcript_is_evicted() -> None:
    seen: list[list[Any]] = []
    finals = iter(["a", "b", "c", "d", "e"])
    store, backing = _memory_store()
    tool = DelegateTool(
        parent=_parent(),
        model_factory=lambda: _ScriptedModel(next(finals), seen),
        history_store=store,
    )

    ids = [
        tool.run({"task": f"task {index}", "mode": "research"}).data["delegate_id"]
        for index in range(MAX_SAVED_DELEGATES + 1)
    ]

    histories = backing["payload"]["histories"]
    assert len(histories) == MAX_SAVED_DELEGATES
    kept = [history["delegate_id"] for history in histories]
    assert ids[0] not in kept
    assert ids[-1] in kept

    evicted = tool.run({"task": "x", "mode": "research", "continue_id": ids[0]})
    assert evicted.ok is False
    assert evicted.error_code == "unknown_delegate"

    continued = tool.run({"task": "again", "mode": "research", "continue_id": ids[-1]})
    assert continued.ok is True


def test_a_saved_transcript_is_capped_by_entry_count() -> None:
    seen: list[list[Any]] = []
    store, backing = _memory_store()
    tool = DelegateTool(
        parent=_parent(),
        model_factory=lambda: _ScriptedModel("answer", seen),
        history_store=store,
    )
    entries: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": "system",
            "tool_call_id": None,
            "tool_calls": [],
            "seq": 1,
        },
        {
            "role": "user",
            "content": "task 0",
            "tool_call_id": None,
            "tool_calls": [],
            "seq": 2,
        },
    ]
    for index in range(1, MAX_HISTORY_ENTRIES + 60):
        entries.append(
            {
                "role": "assistant" if index % 2 else "user",
                "content": f"message {index}",
                "tool_call_id": None,
                "tool_calls": [],
                "seq": index + 2,
            }
        )
    backing["payload"] = {
        "version": 1,
        "histories": [{"delegate_id": "research-long", "mode": "research", "entries": entries}],
    }

    result = tool.run(
        {"task": "continue the sweep", "mode": "research", "continue_id": "research-long"}
    )

    assert result.ok is True
    stored = backing["payload"]["histories"][0]["entries"]
    assert len(stored) <= MAX_HISTORY_ENTRIES
    assert stored[-1]["content"] == "answer"
    assert any(entry["content"] == "continue the sweep" for entry in stored)


# -- audit round 2: the child's transcript, journal, policy and limits ---------
#
# Each test below names the defect it pins: a transcript that was never saved
# (the fact kind was missing), a transcript that ended with an unanswered tool
# call, a child whose steps were invisible to the journal, a child cut off at
# the parent's default ladder, a compaction without a summarizer, and a
# continuation note that a bounded observation cut off.


class _OneReadModel:
    """Two turns: read once, then answer. The step must reach the journal."""

    def __init__(self) -> None:
        self.calls = 0

    def bind_tools(self, tools: Any) -> _OneReadModel:
        return self

    def invoke(self, messages: list[Any]) -> SimpleNamespace:
        self.calls += 1
        if self.calls == 1:
            return SimpleNamespace(
                content="look",
                tool_calls=[{"id": "c1", "name": "read_file", "args": {"path": "a"}}],
                usage_metadata=None,
            )
        return SimpleNamespace(content="found it", tool_calls=[], usage_metadata=None)


def test_a_saved_transcript_round_trips_through_the_session_store(tmp_path) -> None:
    """B1: the driver's save must not die on an unknown fact kind.

    The driver wires DelegateHistoryStore to SessionStore.get_fact/set_fact.
    A kind missing from FACT_KINDS makes set_fact raise, the exception is
    swallowed in _remember, and every continue_id is "unknown_delegate".
    """
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("s1", source="test", task_text="x", mode="explore")
    history = DelegateHistoryStore(
        load=lambda: store.get_fact("s1", DELEGATE_HISTORY_FACT),
        save=lambda payload: store.set_fact("s1", DELEGATE_HISTORY_FACT, payload),
    )
    seen: list[list[Any]] = []
    finals = iter(["first answer", "second answer"])
    tool = DelegateTool(
        parent=_parent(),
        model_factory=lambda: _ScriptedModel(next(finals), seen),
        history_store=history,
    )

    first = tool.run({"task": "sweep the papers", "mode": "research"})
    assert first.ok is True
    delegate_id = first.data["delegate_id"]
    stored = store.get_fact("s1", DELEGATE_HISTORY_FACT)
    assert stored is not None and stored["histories"][0]["delegate_id"] == delegate_id

    second = tool.run({"task": "now the methods", "mode": "research", "continue_id": delegate_id})

    assert second.ok is True, second.error
    assert "second answer" in second.output


def test_a_child_cut_off_by_its_budget_can_still_be_continued() -> None:
    """B2: a budget stop must not leave the last tool call unanswered.

    The answer reached the child transcript only on the next decide call, which
    a budget stop never makes; the saved history then ended with an open call
    and _continue refused it.
    """
    seen: list[list[Any]] = []
    models = iter([_AlwaysCallingModel(), _ScriptedModel("resumed answer", seen)])
    store, _backing = _memory_store()
    tool = DelegateTool(
        parent=_parent(),
        model_factory=lambda: next(models),
        history_store=store,
    )

    first = tool.run({"task": "sweep", "mode": "research", "max_steps": 2})
    assert first.ok is False
    assert first.data["partial"] is True
    assert first.data["stop"] == "budget"

    second = tool.run(
        {"task": "now finish", "mode": "research", "continue_id": first.data["delegate_id"]}
    )

    assert second.ok is True, second.error
    assert "resumed answer" in second.output


def test_a_child_step_lands_in_the_session_journal() -> None:
    """B3: a delegated tool call must be auditable in decisions."""
    rows: list[dict[str, Any]] = []
    tool = DelegateTool(
        parent=_parent(),
        model_factory=_OneReadModel,
        journal=rows.append,
    )

    result = tool.run({"task": "sweep", "mode": "research"})

    assert result.ok is True, result.error
    assert [row["tool"] for row in rows if row.get("tool") == "read_file"]
    assert rows[0]["kind"] == "tool_call"


def test_a_child_tool_call_goes_through_the_session_effect_policy(tmp_path) -> None:
    """B3: the deny floor applies to a delegated call too."""
    policy = EffectPolicy(workspace=tmp_path, deny_globs=("a",))
    tool = DelegateTool(
        parent=_parent(),
        model_factory=_AlwaysCallingModel,
        policy_source=lambda: policy,
    )

    result = tool.run({"task": "sweep", "mode": "research", "max_steps": 2})

    assert result.ok is False
    assert result.data["stop"] == "budget"
    assert "denied by policy" in (result.error or "")
    assert "read_file ok" not in (result.error or "")


def test_a_child_inherits_the_presets_guardrails() -> None:
    """B4: an Explore child must not be cut off at the smart ladder."""
    default_steps = (
        DelegateTool(parent=_parent(), model_factory=_AlwaysCallingModel)
        .run({"task": "sweep", "mode": "research", "max_steps": 20})
        .data["steps"]
    )
    free_steps = (
        DelegateTool(
            parent=_parent(),
            model_factory=_AlwaysCallingModel,
            guardrails=FREE_GUARDRAILS,
        )
        .run({"task": "sweep", "mode": "research", "max_steps": 20})
        .data["steps"]
    )

    assert default_steps < free_steps


def test_the_child_decider_gets_the_parent_summarizer_and_fallbacks() -> None:
    """B5: compaction and the provider fallback chain reach the child."""

    def summarize(text: str) -> str:
        return "summary"

    def fallback_factory(name: str) -> Any:
        return _AlwaysCallingModel()

    tool = DelegateTool(
        parent=_parent(),
        model_factory=_AlwaysCallingModel,
        summarizer=summarize,
        fallback_models=("backup-model",),
        fallback_factory=fallback_factory,
    )

    decider = tool._child_decider(_AlwaysCallingModel(), task="sweep", tools=[], system="system")

    assert decider._summarizer is summarize
    assert decider._fallbacks == ("backup-model",)
    assert decider._model_factory is fallback_factory


def test_the_tool_description_does_not_promise_a_recon_continuation() -> None:
    """B6: recon keeps no transcript, so the description must say so."""
    registry = ToolRegistry()
    DelegateTool(parent=_parent(), recon_factory=_recon).register(registry)

    description = registry.get("delegate").description

    assert "cannot be continued" in description
    assert "research/critic" in description


def test_a_recon_result_carries_no_continuation_note() -> None:
    """B6: a recon id is not continuable, so the model must not be told it is."""
    tool = DelegateTool(parent=_parent(), recon_factory=_recon)

    result = tool.run({"task": "look", "mode": "recon"})

    assert result.ok is True
    assert result.data["delegate_id"].startswith("recon-")
    assert "[delegate_id:" not in (result.output or "") + (result.error or "")


def test_recon_refuses_sources_it_cannot_apply() -> None:
    """B6: silently ignoring a narrowing argument is not an answer."""
    tool = DelegateTool(parent=_parent(), recon_factory=_recon)

    result = tool.run({"task": "look", "mode": "recon", "sources": ["read_file"]})

    assert result.ok is False
    assert result.error_code == "unsupported_argument"


def test_the_continuation_note_survives_a_bounded_observation() -> None:
    """B7: the note must not be the first thing a truncation drops."""
    annotated = _with_delegate_id(
        ToolResult(ok=True, output="x" * 9_000, data={"delegate_id": "research-abc123"})
    )

    bounded = apply_output_budget(
        annotated,
        "delegate",
        spill=lambda tool, body: "spill/delegate.txt",
        default_chars=8_200,
    )

    assert "delegate_id: research-abc123" in bounded.observation
    assert bounded.full_output == "spill/delegate.txt"


def test_a_transcript_is_saved_once_and_only_when_it_changed() -> None:
    """B8: an append-only fact must not gain a revision it does not need."""
    saves: list[dict[str, Any]] = []
    backing: dict[str, Any] = {}

    def load() -> Any:
        return backing.get("payload")

    def save(payload: Any) -> None:
        saves.append(payload)
        backing["payload"] = payload

    tool = DelegateTool(parent=_parent(), history_store=DelegateHistoryStore(load=load, save=save))
    entries = [
        TranscriptEntry(role=SYSTEM, content="system"),
        TranscriptEntry(role=USER, content="task"),
        TranscriptEntry(role=ASSISTANT, content="answer"),
    ]

    assert tool._remember("research-1", "research", entries) is True
    # The same transcript again: no second revision of the whole payload.
    assert tool._remember("research-1", "research", entries) is False
    # A transcript that never got an answer has nothing to continue.
    assert tool._remember("research-2", "research", entries[:2]) is False
    assert len(saves) == 1


def test_a_delegation_that_saved_nothing_does_not_advertise_a_continuation() -> None:
    """B6/B8: a note the tool cannot honour is worse than no note.

    A child whose model never starts has only the seeded system+task rows: no
    transcript is saved, so the id would resolve to "unknown_delegate".
    """
    store, _backing = _memory_store()

    def boom() -> Any:
        raise RuntimeError("no api key for the child model")

    result = DelegateTool(parent=_parent(), model_factory=boom, history_store=store).run(
        {"task": "sweep", "mode": "research"}
    )

    assert result.ok is False
    assert result.data["resumable"] is False
    assert "[delegate_id:" not in (result.error or "")


# -- the driver wiring: a real SessionStore, a real decisions journal ----------


class _ChildModel:
    """One child turn: read a missing file, then synthesise."""

    def __init__(self) -> None:
        self.calls = 0

    def bind_tools(self, tools: Any) -> _ChildModel:
        return self

    def invoke(self, messages: list[Any]) -> SimpleNamespace:
        self.calls += 1
        if self.calls == 1:
            return SimpleNamespace(
                content="look",
                tool_calls=[{"id": "c1", "name": "read_file", "args": {"path": "x"}}],
                usage_metadata=None,
            )
        return SimpleNamespace(content="child synthesis", tool_calls=[], usage_metadata=None)


def test_the_driver_saves_the_child_and_journals_its_steps(tmp_path, monkeypatch) -> None:
    """B1/B3 end to end: the driver's own wiring, not a dict stand-in.

    The delegate tool is registered by the driver with DelegateHistoryStore
    bound to SessionStore facts and with the decisions journal. Before the fix
    the fact kind did not exist (the save was swallowed) and the child's steps
    were absent from decisions.
    """
    from tests.test_runner_agent import make_service

    _config, store, service = make_service(tmp_path)
    store.create_session(
        "s1", source="test", task_text="обзор", mode="explore", agent_mode="explore"
    )
    service._injected_llm = _ChildModel()
    turns = {"n": 0}

    def decide(observations: list[str]) -> ModelDecision:
        turns["n"] += 1
        if turns["n"] == 1:
            return ModelDecision(
                thought="delegate",
                tool="delegate",
                arguments={"task": "sweep", "mode": "research"},
                tool_call_id="p1",
            )
        return ModelDecision(thought="", final="готово")

    monkeypatch.setattr(service, "_build_decider", lambda *args, **kwargs: decide)
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    stored = store.get_fact("s1", DELEGATE_HISTORY_FACT)
    assert stored is not None
    delegate_id = stored["histories"][0]["delegate_id"]
    assert delegate_id.startswith("research-")
    assert any(row["tool"] == "read_file" for row in store.decisions("s1"))


# -- the live chain: the subagent card's facts travel in the event -------------


def test_a_delegated_step_event_carries_its_structured_result(tmp_path) -> None:
    """R2-B1: the chain draws a subagent card from the event, not from a slug.

    result.data was a journal fact only, so the live chain saw the tool name and
    the raw arguments: a delegation rendered as "delegate" with a task clipped
    from its tail, and no mode, step count or continuation id.
    """
    from loom.agent.budget import Budget
    from loom.agent.session import run_agent_session
    from loom.events import EventBus

    store = SessionStore(str(tmp_path / "loom.db"))
    events = EventBus(store)
    # A fresh registry: _parent() already holds a delegate stub, and the real
    # tool refuses to be registered over it.
    registry = ToolRegistry()
    registry.register(_tool("read_file", ToolEffect.READ))
    DelegateTool(parent=registry, recon_factory=_recon).register(registry)
    decisions = iter(
        [
            ModelDecision(
                thought="поручу разведку",
                tool="delegate",
                arguments={"task": "inspect /data", "mode": "recon"},
                tool_call_id="c1",
            ),
            ModelDecision(thought="", tool="read_file", arguments={"path": "a"}, tool_call_id="c2"),
            ModelDecision(thought="", final="готово"),
        ]
    )

    run = run_agent_session(
        store=store,
        events=events,
        session_id="s1",
        workspace=tmp_path,
        budget=Budget(max_steps=5),
        decider=lambda observations: next(decisions),
        registry=registry,
    )

    assert run.stop is AgentStop.FINAL
    steps = {
        str(event.payload["tool"]): event.payload
        for event in events.replay("s1")
        if event.kind == "agent_step" and event.payload.get("tool")
    }
    delegate = steps["delegate"]["delegate"]
    assert delegate["mode"] == "recon"
    assert delegate["delegate_id"].startswith("recon-")
    assert delegate["steps"] == 1
    assert delegate["stop"] == "final"
    # The fields the chain already read keep their shape.
    assert steps["delegate"]["arguments"] == {"task": "inspect /data", "mode": "recon"}
    assert steps["delegate"]["outcome"] == "ok"
    # An ordinary tool call carries no subagent card.
    assert steps["read_file"]["delegate"] is None
