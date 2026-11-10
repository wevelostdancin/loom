"""The research state reaches the prompt, and the critic gate reads it.

Unit tests pin the rendered block; this one pins the wiring: the block is in the
system prompt of a real session, the prompt stays byte-identical while nothing
scientific changed, and Explore cannot close a goal before an independent
review.
"""

from __future__ import annotations

from pathlib import Path

from loom.corpus.service import attach_entity, update_hypothesis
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
