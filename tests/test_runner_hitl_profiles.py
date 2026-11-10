"""HITL profiles in session facts: the ``manual`` alias and the Explore preset.

Spec §3.2 (the Auto HITL toggle lives in session facts), §5.4 (the presets) and
§5.5 (the Explore prompt no longer stages the run) of
``docs/superpowers/specs/2026-11-09-loom-explore-ecosystem.md``.

``agent_mode`` stays the run mode (``auto``/``explore``); ``manual`` is no
longer a mode — it is Auto plus the ``manual`` HITL preset, stored in the
``hitl_profile`` fact. These tests pin the alias on the way in, the new value on
the way out, the mid-session toggle and the free Explore envelope.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from loom.agent.guardrails import FREE_GUARDRAILS
from loom.agent.loop import AgentRun, AgentStop, LoopState
from loom.corpus.models import Algorithm
from loom.corpus.service import attach_algorithm
from loom.server import runner_service
from loom.server.api import create_app
from loom.server.runner_service import (
    SessionRunnerService,
    _agent_mode_of,
    hitl_profile_name,
)
from loom.server.store import SessionStore
from tests.support.fake_step_runner import graph_config


def make_store(tmp_path: Path) -> SessionStore:
    """A store on a tmp database (the config lives in the tmp tree)."""
    config = graph_config(tmp_path)
    return SessionStore(config.db_path)


class Harness:
    """One real service whose loop seam is stubbed, plus the HTTP app on top.

    The subject is the runner/API wiring: the session fact, the preset the
    drive builds and the step boundary. The loop has its own tests.
    """

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> None:
        self.config = graph_config(
            tmp_path,
            explore_requires_pipeline_approval=False,
            **overrides,
        )
        self.store = SessionStore(self.config.db_path)
        self.service = SessionRunnerService(self.store, self.config)
        self.app = create_app(self.config, service=self.service)
        self.client = TestClient(self.app)
        #: The task text the drive assembled and the kwargs it handed the loop.
        self.captured: dict[str, Any] = {}
        self._monkeypatch = monkeypatch

    def session(self, session_id: str, *, agent_mode: str = "auto") -> str:
        self.store.create_session(
            session_id,
            source="test",
            task_text="Поздоровайся",
            agent_mode=agent_mode,
        )
        return session_id

    def drive(self, session_id: str) -> dict[str, Any]:
        """Run one real drive with the loop replaced by a scripted final answer."""
        captured = self.captured

        def build_decider(target: str, task: str, registry: Any, **kwargs: Any) -> Any:
            captured["task"] = task
            return lambda observations: None

        def fake_run_agent_session(**kwargs: Any) -> AgentRun:
            captured.update(kwargs)
            return AgentRun(
                stop=AgentStop.FINAL,
                reason="final",
                steps=1,
                final="ok",
                state=LoopState(steps=1),
            )

        self._monkeypatch.setattr(self.service, "_build_decider", build_decider)
        self._monkeypatch.setattr(runner_service, "run_agent_session", fake_run_agent_session)
        self.service._run_agent(session_id)
        return captured

    def close(self) -> None:
        self.service.shutdown()
        self.app.state.store.close()
        self.store.close()


#: A factory for harnesses the fixture closes after the test.
MakeHarness = Any


@pytest.fixture
def make_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[MakeHarness]:
    """Build harnesses on one tmp tree and close every store afterwards."""
    created: list[Harness] = []

    def factory(**overrides: Any) -> Harness:
        harness = Harness(tmp_path, monkeypatch, **overrides)
        created.append(harness)
        return harness

    yield factory
    for harness in created:
        harness.close()


def test_manual_alias_maps_to_auto_with_manual_hitl(tmp_path: Path) -> None:
    """``agent_mode="manual"`` is stored as Auto plus the manual preset fact."""
    store = make_store(tmp_path)
    try:
        store.create_session("m1", source="test", agent_mode="manual")

        row = store.get_session("m1")
        assert row is not None
        assert row["agent_mode"] == "auto"
        assert store.get_fact("m1", "hitl_profile") == {"profile": "manual"}
        assert _agent_mode_of(row) == "auto"
        assert hitl_profile_name(store, "m1", row) == "manual"
    finally:
        store.close()


def test_responses_expose_new_hitl_profile_value(tmp_path: Path) -> None:
    """A session response carries ``agent_mode: auto`` and the new preset value."""
    config = graph_config(tmp_path)
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    app = create_app(config, service=service)
    client = TestClient(app)
    try:
        created = client.post(
            "/sessions", json={"task_text": "Поздоровайся", "agent_mode": "manual"}
        )
        assert created.status_code == 201
        session_id = created.json()["session_id"]

        detail = client.get(f"/sessions/{session_id}").json()["session"]
        assert detail["agent_mode"] == "auto"
        assert detail["hitl_profile"] == "manual"

        listed = client.get("/sessions").json()["items"]
        row = next(item for item in listed if item["session_id"] == session_id)
        assert row["agent_mode"] == "auto"
        assert row["hitl_profile"] == "manual"
    finally:
        service.shutdown()
        app.state.store.close()
        store.close()


def test_hitl_toggle_mid_session_applies_next_step(make_harness: MakeHarness) -> None:
    """PATCH writes the fact now; the running drive pauses from the next step."""
    harness = make_harness(agent_max_steps=5)
    session_id = harness.session("toggle", agent_mode="auto")
    pause_before = harness.drive(session_id)["pause_before"]

    # The default Auto preset is smart: no per-step pause.
    assert pause_before(LoopState(steps=2)) is False

    response = harness.client.patch(f"/sessions/{session_id}/hitl", json={"profile": "manual"})
    assert response.status_code == 200
    assert response.json() == {
        "session_id": session_id,
        "agent_mode": "auto",
        "hitl_profile": "manual",
    }
    assert harness.store.get_fact(session_id, "hitl_profile") == {"profile": "manual"}
    # The same drive (its callback) now stops at the next boundary.
    assert pause_before(LoopState(steps=2)) is True

    response = harness.client.patch(f"/sessions/{session_id}/hitl", json={"profile": "smart"})
    assert response.status_code == 200
    assert pause_before(LoopState(steps=2)) is False


def test_explore_session_uses_free_profile_and_rejects_toggle(
    make_harness: MakeHarness,
) -> None:
    """Explore runs the free preset and the toggle is refused for it."""
    harness = make_harness(agent_max_steps=5)
    session_id = harness.session("explore", agent_mode="explore")

    loop = harness.drive(session_id)

    assert loop["guardrails"].repeated_action.warn_at == FREE_GUARDRAILS.repeated_action.warn_at
    assert loop["guardrails"].repeated_action.halt_at == FREE_GUARDRAILS.repeated_action.halt_at
    assert loop["budget"].max_steps == 10  # the free profile doubles 5
    assert loop["policy"].ask_effects == frozenset()
    assert loop["policy"].ask_tools == frozenset()
    assert loop["pause_before"](LoopState(steps=1)) is False

    detail = harness.client.get(f"/sessions/{session_id}").json()["session"]
    assert detail["agent_mode"] == "explore"
    assert detail["hitl_profile"] == "free"

    response = harness.client.patch(f"/sessions/{session_id}/hitl", json={"profile": "manual"})
    assert response.status_code == 400
    assert "free" in response.json()["detail"]
    assert harness.store.get_fact(session_id, "hitl_profile") is None


def test_explore_prompt_has_no_stage_directives(make_harness: MakeHarness) -> None:
    """§5.5: the assembled task no longer stages Explore; the system prompt frees it."""
    harness = make_harness()
    session_id = harness.session("prompt", agent_mode="explore")

    task = harness.drive(session_id)["task"]

    assert "Режим Explore" not in task
    assert "сначала исследуй" not in task
    assert "предложи план и задай вопросы" not in task
    assert "run_plan выполнится только после подтверждения оператора" not in task

    assert "исследуй свободно" in runner_service._AGENT_SYSTEM_PROMPT
    assert "фиксируй находки в корпус" in runner_service._AGENT_SYSTEM_PROMPT
    assert "строй планы" in runner_service._AGENT_SYSTEM_PROMPT
    # The research tools stay declared while the block is rewritten.
    assert "run_tool" in runner_service._AGENT_SYSTEM_PROMPT
    assert "env_info" in runner_service._AGENT_SYSTEM_PROMPT


def test_legacy_manual_session_reads_without_migration(tmp_path: Path) -> None:
    """A pre-toggle row (column ``manual``) keeps its preset without a rewrite."""
    store = make_store(tmp_path)
    try:
        store.create_session("legacy", source="test", agent_mode="auto")
        # Simulate the pre-Task-9 database: the mode lived in the column and no
        # hitl_profile fact existed yet.
        with store.write_transaction() as conn:
            conn.execute("UPDATE sessions SET agent_mode = 'manual' WHERE session_id = 'legacy'")

        row = store.get_session("legacy")
        assert row is not None
        assert row["agent_mode"] == "manual"
        assert _agent_mode_of(row) == "auto"
        assert hitl_profile_name(store, "legacy", row) == "manual"
        # Reading resolves the alias; it never migrates the row or writes a fact.
        assert store.get_fact("legacy", "hitl_profile") is None
    finally:
        store.close()


def test_session_close_records_the_attachment_summary(
    make_harness: MakeHarness,
) -> None:
    """§8.4: the closing summary names what the session attached to the corpus."""
    harness = make_harness()
    session_id = harness.session("summary", agent_mode="auto")
    attach_algorithm(
        harness.store,
        Algorithm(
            name="qc_script",
            description="Adapter trimming with the measured thresholds.",
            session_id=session_id,
            artifact_path="runs/qc.py",
            sha256="a" * 64,
        ),
        session_id=session_id,
    )

    harness.drive(session_id)

    summaries = [
        event for event in harness.store.get_events(session_id) if event["kind"] == "corpus_summary"
    ]
    assert summaries, "the close did not record the attachment summary"
    payload = json.loads(summaries[-1]["payload"])
    text = payload["text"]
    assert "Итог сессии" in text
    assert "algorithm: 1" in text
    assert payload["entities"][0]["kind"] == "algorithm"

    audits = [
        row
        for row in harness.store.list_audit(session_id=session_id)
        if row["action"] == "corpus.summary"
    ]
    assert audits and "algorithm: 1" in audits[0]["detail"]


def test_an_unreadable_corpus_is_an_explicit_journal_line(
    make_harness: MakeHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§8.4: what cannot be recorded says so instead of disappearing."""
    harness = make_harness()
    session_id = harness.session("summary-failed", agent_mode="auto")

    class BrokenCorpus:
        def __init__(self, store: Any) -> None:
            pass

        def by_session(self, session_id: str) -> list[Any]:
            raise RuntimeError("corpus unavailable")

    monkeypatch.setattr(runner_service, "SqliteCorpusStore", BrokenCorpus)

    harness.drive(session_id)

    summaries = [
        event for event in harness.store.get_events(session_id) if event["kind"] == "corpus_summary"
    ]
    assert summaries and "не удалось зафиксировать" in json.loads(summaries[-1]["payload"])["text"]
    audits = [
        row
        for row in harness.store.list_audit(session_id=session_id)
        if row["action"] == "corpus.summary"
    ]
    assert audits and "не удалось зафиксировать" in audits[0]["detail"]
