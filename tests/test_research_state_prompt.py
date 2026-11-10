"""The research state reaches the prompt, and the critic gate reads it.

Unit tests pin the rendered block; this one pins the wiring: the block is in the
system prompt of a real session, the prompt stays byte-identical while nothing
scientific changed, and Explore cannot close a goal before an independent
review.
"""

from __future__ import annotations

from pathlib import Path

from langchain_core.messages import SystemMessage, ToolMessage

from loom.agent.tools.base import ToolRegistry
from loom.corpus.service import attach_entity, update_hypothesis
from tests.test_agent_model import FakeModel, response
from tests.test_runner_agent import make_service


def _statistics() -> dict[str, object]:
    return {
        "test": "Welch t-test",
        "n": 12,
        "effect_size": -1.8,
        "p_value": 0.004,
        "padj": 0.012,
        "confounders_checked": ["batch"],
        "negative_control": "shuffled labels gave no enrichment",
    }


def _service(tmp_path: Path):
    _config, store, service = make_service(tmp_path)
    store.create_session(
        "s1",
        source="test",
        task_text="исследуй",
        mode="explore",
        agent_mode="explore",
        runtime="agent",
    )
    return store, service


def test_the_prompt_carries_the_research_state(tmp_path: Path) -> None:
    store, service = _service(tmp_path)
    hypothesis = attach_entity(store, "hypothesis", {"text": "Drought raises ABA"}, session_id="s1")
    note = attach_entity(
        store,
        "experiment_note",
        {"text": "ABA rose 3.1x", "run_id": "run-1"},
        session_id="s1",
    )
    update_hypothesis(
        store,
        hypothesis,
        status="supported",
        evidence_ids=[note],
        statistics=_statistics(),
        session_id="s1",
    )
    try:
        prompt = service._session_system_prompt("s1")
    finally:
        service.shutdown()

    assert "Research state" in prompt
    assert "Drought raises ABA" in prompt
    assert "supported" in prompt
    assert "Welch t-test" in prompt


def test_the_production_decider_is_callable_and_carries_the_plot(
    tmp_path: Path, monkeypatch
) -> None:
    """The driver returns the decider itself, not its bound decide method.

    report_images looks for remember_images on what the loop calls; a bound
    method has none, so every plot a tool drew was silently dropped before the
    model. The object must decide and keep the image hook at the same time.
    """
    _store, service = _service(tmp_path)
    model = FakeModel(
        [
            response("", [{"name": "run_python", "args": {}, "id": "call_1"}]),
            response("готово"),
        ]
    )
    monkeypatch.setattr("loom.llm.factory.get_llm", lambda **kwargs: model)
    plot = tmp_path / "plot-1.png"
    plot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    try:
        decider = service._build_decider("s1", "исследуй", ToolRegistry())
        assert callable(decider)
        assert decider([]).tool == "run_python"
        decider.remember_images("call_1", [(str(plot), "image/png")])
        assert decider(["run_python: 1 plot(s)"]).final == "готово"
    finally:
        service.shutdown()

    tool_message = next(m for m in model.seen[-1] if isinstance(m, ToolMessage))
    assert isinstance(tool_message.content, list)
    assert tool_message.content[0] == {"type": "text", "text": "run_python: 1 plot(s)"}
    assert tool_message.content[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_the_second_turn_carries_the_current_research_state(tmp_path: Path, monkeypatch) -> None:
    """The system prompt is rebuilt per call; the durable transcript is not.

    Turn 1 seeds the transcript while the research state is empty; a later turn
    constructs the decider on a non-empty history. Only the provider view may
    be rebuilt, or the record is rewritten and the prefix cache is lost.
    """
    store, service = _service(tmp_path)
    hypothesis = attach_entity(store, "hypothesis", {"text": "Drought raises ABA"}, session_id="s1")
    note = attach_entity(
        store,
        "experiment_note",
        {"text": "ABA rose 3.1x", "run_id": "run-1"},
        session_id="s1",
    )
    model = FakeModel([response("первый"), response("второй")])
    monkeypatch.setattr("loom.llm.factory.get_llm", lambda **kwargs: model)
    transcript: list = []
    service._transcripts["s1"] = (transcript, transcript.extend)
    try:
        decider = service._build_decider("s1", "исследуй", ToolRegistry())
        decider([])
        first = model.seen[0][0]
        assert isinstance(first, SystemMessage)
        assert "Drought raises ABA" in first.content
        assert "Welch t-test" not in first.content

        update_hypothesis(
            store,
            hypothesis,
            status="supported",
            evidence_ids=[note],
            statistics=_statistics(),
            session_id="s1",
        )
        decider([])
    finally:
        service._transcripts.pop("s1", None)
        service.shutdown()

    second = model.seen[1][0]
    assert isinstance(second, SystemMessage)
    assert "Drought raises ABA" in second.content
    assert "Welch t-test" in second.content
    # Only the derived view moved: the durable transcript keeps turn 1's prompt.
    systems = [entry for entry in transcript if entry.role == "system"]
    assert len(systems) == 1
    assert "Welch t-test" not in systems[0].content


def test_the_prompt_is_byte_identical_while_nothing_scientific_changes(tmp_path: Path) -> None:
    store, service = _service(tmp_path)
    attach_entity(store, "hypothesis", {"text": "Hypothesis A"}, session_id="s1")
    try:
        first = service._session_system_prompt("s1")
        second = service._session_system_prompt("s1")
    finally:
        service.shutdown()

    assert first == second


def test_the_prompt_changes_when_a_hypothesis_closes(tmp_path: Path) -> None:
    store, service = _service(tmp_path)
    hypothesis = attach_entity(store, "hypothesis", {"text": "Hypothesis A"}, session_id="s1")
    note = attach_entity(
        store, "experiment_note", {"text": "n=12, p=0.01", "run_id": "run-1"}, session_id="s1"
    )
    try:
        before = service._session_system_prompt("s1")
        update_hypothesis(
            store,
            hypothesis,
            status="refuted",
            evidence_ids=[note],
            statistics=_statistics(),
            session_id="s1",
        )
        after = service._session_system_prompt("s1")
    finally:
        service.shutdown()

    assert before != after
    assert "refuted" in after


def test_explore_cannot_close_a_goal_before_an_independent_review(tmp_path: Path) -> None:
    store, service = _service(tmp_path)
    hypothesis = attach_entity(store, "hypothesis", {"text": "Hypothesis A"}, session_id="s1")
    note = attach_entity(
        store, "experiment_note", {"text": "n=12, p=0.01", "run_id": "run-1"}, session_id="s1"
    )
    update_hypothesis(
        store,
        hypothesis,
        status="supported",
        evidence_ids=[note],
        statistics=_statistics(),
        session_id="s1",
    )
    try:
        refusal = service._critic_gate("s1")
        store.set_fact("s1", "critic_review", {"text": "VERDICT: sound", "reviewed": True})
        allowed = service._critic_gate("s1")
    finally:
        service.shutdown()

    assert refusal is not None and "critic" in refusal
    assert allowed is None


def test_a_delivery_session_is_not_asked_for_a_critic(tmp_path: Path) -> None:
    _config, store, service = make_service(tmp_path)
    store.create_session(
        "s1", source="test", task_text="доставь", mode="auto", agent_mode="auto", runtime="agent"
    )
    hypothesis = attach_entity(store, "hypothesis", {"text": "H"}, session_id="s1")
    note = attach_entity(
        store, "experiment_note", {"text": "n=12", "run_id": "run-1"}, session_id="s1"
    )
    update_hypothesis(
        store,
        hypothesis,
        status="supported",
        evidence_ids=[note],
        statistics=_statistics(),
        session_id="s1",
    )
    try:
        assert service._critic_gate("s1") is None
    finally:
        service.shutdown()
