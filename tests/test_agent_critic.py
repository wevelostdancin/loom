"""delegate(mode="critic"): a cold-context statistical review.

The author of an analysis is the worst person to audit it. A critic child gets
a reviewer's prompt, no parent history, no corpus writes and no plan execution,
but it can recompute a number with run_python. Its verdict is recorded as a
fact, and Explore may not close a goal that never faced one.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from loom.agent import goals
from loom.agent.loop import ModelDecision
from loom.agent.subagent import DelegateArgs, DelegateTool, subagent_registry
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.agent.tools.goal import GoalTools
from loom.agent.tools.research import CRITIC_ALLOWED, MAX_STEPS_CAP
from loom.corpus.service import attach_entity, update_hypothesis
from loom.server.agent_driver import critic_verdict
from loom.store import SessionStore
from tests.test_runner_agent import make_service


class _Args(ToolArgs):
    text: str = ""


class _ScriptedModel:
    """One turn: the verdict, with no tool calls."""

    def __init__(self, verdict: str = "VERDICT: weak; FINDINGS: no FDR") -> None:
        self.verdict = verdict

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        return SimpleNamespace(content=self.verdict, tool_calls=[], usage_metadata=None)


def _parent_registry() -> ToolRegistry:
    registry = ToolRegistry()
    for name, effect in (
        ("read_file", ToolEffect.READ),
        ("corpus_list", ToolEffect.READ),
        ("literature", ToolEffect.NETWORK),
        ("run_python", ToolEffect.COMPUTE),
        ("corpus_add", ToolEffect.READ),
        ("run_plan", ToolEffect.COMPUTE),
        ("write_file", ToolEffect.WRITE),
    ):
        registry.register(
            ToolSpec(
                name=name,
                description=name,
                effect=effect,
                args_model=_Args,
                run=lambda args: ToolResult(ok=True, output="ok"),
            )
        )
    return registry


def test_a_critic_returns_its_verdict_and_records_the_review() -> None:
    parent = _parent_registry()
    reviews: list[str] = []
    tool = DelegateTool(
        parent=parent,
        model_factory=_ScriptedModel,
        on_review=reviews.append,
    )

    result = tool.run({"task": "review hypothesis h1", "mode": "critic"})

    assert result.ok, result.error
    assert "VERDICT: weak" in result.output
    assert result.data["mode"] == "critic"
    # The recorded review is the child's answer, not the continuation note the
    # model sees in front of it (the note leads so a truncation cannot drop it).
    assert reviews[0] in result.output
    assert result.output.startswith("[delegate_id:")
    assert result.data["delegate_id"] in result.output


def test_a_critic_cannot_write_corpus_or_run_plans() -> None:
    parent = _parent_registry()
    tool = DelegateTool(parent=parent, model_factory=_ScriptedModel)

    result = tool.run({"task": "review", "mode": "critic"})

    assert result.ok, result.error
    tools = set(result.data["tools"])
    assert "corpus_add" not in tools
    assert "run_plan" not in tools
    assert "write_file" not in tools
    assert "read_file" in tools
    assert "literature" in tools


def test_a_critic_may_recompute_with_run_python() -> None:
    parent = _parent_registry()
    tool = DelegateTool(parent=parent, model_factory=_ScriptedModel)

    result = tool.run({"task": "review", "mode": "critic"})

    assert result.ok, result.error
    assert "run_python" in result.data["tools"]
    assert set(result.data["tools"]) <= CRITIC_ALLOWED


def test_recon_gets_the_sandboxed_python_it_needs_to_read_dirty_data() -> None:
    subset = subagent_registry(_parent_registry(), allow_compute=True)

    assert "run_python" in subset.all()
    assert "write_file" not in subset.all()


def test_goal_completion_requires_a_critic_review(tmp_path) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("s1", source="test", task_text="x", mode="explore", runtime="agent")
    goals.set_active(store, "s1", "исследование")
    reviewed = {"done": False}
    tool = GoalTools(
        store,
        "s1",
        require_critic=lambda: None if reviewed["done"] else 'run delegate(mode="critic") first',
    )

    refused = tool.manage_goal({"action": "complete"})
    assert not refused.ok
    assert refused.error_code == "critic_required"
    assert (goals.get_goal(store, "s1") or {})["phase"] == "active"

    reviewed["done"] = True
    completed = tool.manage_goal({"action": "complete"})
    assert completed.ok
    assert (goals.get_goal(store, "s1") or {})["phase"] == "complete"


def test_the_delegation_ceiling_fits_a_real_literature_sweep() -> None:
    assert MAX_STEPS_CAP >= 24
    with pytest.raises(ValidationError):
        # The argument model refuses an unbounded run.
        DelegateArgs(task="x", mode="research", max_steps=MAX_STEPS_CAP + 1)


# --- the verdict marker and the gate it drives ---------------------------------

#: Every field a closing status must carry (loom.corpus.service).
STATISTICS = {
    "test": "Welch t-test",
    "n": 12,
    "effect_size": -1.8,
    "p_value": 0.004,
    "padj": 0.012,
    "confounders_checked": ["batch", "library depth"],
    "negative_control": "shuffled labels gave no enrichment",
}


def _explore_service(tmp_path):
    """An Explore session and the service that would drive it."""
    _config, store, service = make_service(tmp_path)
    store.create_session(
        "s1", source="test", task_text="обзор литературы", mode="explore", agent_mode="explore"
    )
    return store, service


def _closed_hypothesis(store, text: str = "H1: суберин растёт при засухе") -> str:
    """One hypothesis closed the way the corpus service closes it."""
    note = attach_entity(
        store,
        "experiment_note",
        {"text": "suberin rose 3.1x (p=0.004)", "run_id": "run-1"},
        session_id="s1",
    )
    hypothesis = attach_entity(store, "hypothesis", {"text": text}, session_id="s1")
    update_hypothesis(
        store,
        hypothesis,
        status="supported",
        evidence_ids=[note],
        statistics=STATISTICS,
        session_id="s1",
    )
    return hypothesis


@pytest.mark.parametrize(
    ("text", "reviewed", "verdict"),
    [
        ("checks done. VERDICT: PASS", True, "pass"),
        ("VERDICT: PASS. VERDICT: sound", True, "pass"),
        ("VERDICT: sound", True, "pass"),
        ("verdict: pass", True, "pass"),
        ("VERDICT: FAIL — no FDR", False, "fail"),
        ("VERDICT: weak", False, "fail"),
        ("VERDICT: unsound", False, "fail"),
        ("VERDICT: inconclusive", False, "fail"),
        ("I would say VERDICT: FAIL if FDR were missing; VERDICT: PASS", False, "fail"),
        ("the numbers look fine to me", False, "no-verdict"),
    ],
)
def test_the_verdict_marker_decides_the_review(text: str, reviewed: bool, verdict: str) -> None:
    """Only an explicit PASS unlocks; a FAIL and a missing marker never do."""
    assert critic_verdict(text) == {"reviewed": reviewed, "verdict": verdict}


def test_a_failed_verdict_blocks_goal_completion(tmp_path) -> None:
    """The FAIL the critic wrote is what refuses manage_goal(complete)."""
    store, service = _explore_service(tmp_path)
    _closed_hypothesis(store)
    store.set_fact(
        "s1", "critic_review", {"text": "VERDICT: FAIL", **critic_verdict("VERDICT: FAIL")}
    )
    goals.set_active(store, "s1", "исследование")
    tool = GoalTools(store, "s1", require_critic=lambda: service._critic_gate("s1"))

    refused = tool.manage_goal({"action": "complete"})

    assert not refused.ok
    assert refused.error_code == "critic_required"
    assert "statistical flaws" in refused.error
    assert 'delegate(mode="critic"' in refused.error
    assert (goals.get_goal(store, "s1") or {})["phase"] == "active"


def test_a_new_closure_invalidates_the_old_review(tmp_path) -> None:
    """A review vouches only for what was closed when it ran."""
    store, service = _explore_service(tmp_path)
    _closed_hypothesis(store, "H1: суберин растёт")
    store.set_fact(
        "s1", "critic_review", {"text": "VERDICT: PASS", **critic_verdict("VERDICT: PASS")}
    )
    assert service._critic_gate("s1") is None  # the pass unlocks this closure

    _closed_hypothesis(store, "H2: новое наблюдение")

    review = store.get_fact("s1", "critic_review")
    assert review is not None and review["reviewed"] is False
    assert service._critic_gate("s1") is not None


def test_the_terminal_done_is_refused_without_a_passing_review(tmp_path, monkeypatch) -> None:
    """An Explore session that closed hypotheses may not finish as done."""
    store, service = _explore_service(tmp_path)
    _closed_hypothesis(store)
    store.set_fact(
        "s1", "critic_review", {"text": "VERDICT: FAIL", **critic_verdict("VERDICT: FAIL")}
    )
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda *args, **kwargs: (
            lambda observations: ModelDecision(thought="готово", final="обзор завершён")
        ),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "failed"
    errors = [event for event in store.get_events("s1") if event["kind"] == "error"]
    assert errors and "critic_required" in errors[-1]["payload"]
    assert not [event for event in store.get_events("s1") if event["kind"] == "done"]


def test_a_passing_review_unlocks_the_terminal_done(tmp_path, monkeypatch) -> None:
    """The same session finishes when the critic approved what is closed."""
    store, service = _explore_service(tmp_path)
    _closed_hypothesis(store)
    store.set_fact(
        "s1", "critic_review", {"text": "VERDICT: PASS", **critic_verdict("VERDICT: PASS")}
    )
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda *args, **kwargs: (
            lambda observations: ModelDecision(thought="готово", final="обзор завершён")
        ),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"
