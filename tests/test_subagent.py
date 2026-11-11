"""Delegated runs: one `delegate` tool, a read-only subset, one answer."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from loom.agent.loop import AgentRun, AgentStop, ModelDecision
from loom.agent.model import ChatModelDecider
from loom.agent.subagent import (
    FORBIDDEN_TOOLS,
    PARTIAL_STOPS,
    DelegateTool,
    partial_report,
    run_subagent,
    subagent_registry,
)
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec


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
    assert result.error is not None and result.error.startswith("⚠ ЧАСТИЧНЫЙ РЕЗУЛЬТАТ")
    assert "read_file: read_file ok" in result.error


def test_critic_mode_returns_partial_findings_when_cut_off() -> None:
    parent = _parent()
    tool = DelegateTool(parent=parent, model_factory=_AlwaysCallingModel)

    result = tool.run({"task": "review", "mode": "critic", "max_steps": 2})

    assert result.ok is False
    assert result.data["partial"] is True
    assert result.data["mode"] == "critic"
    assert result.error is not None and result.error.startswith("⚠ ЧАСТИЧНЫЙ РЕЗУЛЬТАТ")
    assert "read_file: read_file ok" in result.error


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
