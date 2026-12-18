"""HITL profiles in session facts: the smart default and the manual preset.

The ``hitl_profile`` fact carries the mid-session toggle. These tests pin the
API shape, the toggle at the next step boundary and the legacy manual row.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from loom.agent.loop import AgentRun, AgentStop, LoopState
from loom.server import agent_driver
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService, hitl_profile_name
from loom.store import SessionStore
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
        self.config = graph_config(tmp_path, **overrides)
        self.store = SessionStore(self.config.db_path)
        self.service = SessionRunnerService(self.store, self.config)
        self.app = create_app(self.config, service=self.service)
        self.client = TestClient(self.app)
        #: The task text the drive assembled and the kwargs it handed the loop.
        self.captured: dict[str, Any] = {}
        self._monkeypatch = monkeypatch

    def session(self, session_id: str) -> str:
        self.store.create_session(session_id, source="test", task_text="Поздоровайся")
        return session_id

    def drive(self, session_id: str, *, stop: AgentStop = AgentStop.FINAL) -> dict[str, Any]:
        """Run one real drive with the loop replaced by a scripted final answer.

        ``stop`` selects how the scripted loop ends: the default closes the
        session, ``PAUSED`` parks it for the human like a per-step preset.
        """
        captured = self.captured

        def build_decider(target: str, task: str, registry: Any, **kwargs: Any) -> Any:
            captured["task"] = task
            return lambda observations: None

        def fake_run_agent_session(**kwargs: Any) -> AgentRun:
            captured.update(kwargs)
            return AgentRun(
                stop=stop,
                reason=stop.value,
                steps=1,
                final="ok" if stop is AgentStop.FINAL else None,
                state=LoopState(steps=1),
            )

        self._monkeypatch.setattr(self.service, "_build_decider", build_decider)
        self._monkeypatch.setattr(agent_driver, "run_agent_session", fake_run_agent_session)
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


def test_responses_expose_new_hitl_profile_value(tmp_path: Path) -> None:
    """A session response carries the HITL preset, not a run-mode field."""
    config = graph_config(tmp_path)
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    app = create_app(config, service=service)
    client = TestClient(app)
    try:
        created = client.post("/sessions", json={"task_text": "Поздоровайся"})
        assert created.status_code == 201
        session_id = created.json()["session_id"]
        switched = client.patch(f"/sessions/{session_id}/hitl", json={"profile": "manual"})
        assert switched.status_code == 200

        detail = client.get(f"/sessions/{session_id}").json()["session"]
        assert "agent_mode" not in detail
        assert detail["hitl_profile"] == "manual"

        listed = client.get("/sessions").json()["items"]
        row = next(item for item in listed if item["session_id"] == session_id)
        assert "agent_mode" not in row
        assert row["hitl_profile"] == "manual"
    finally:
        service.shutdown()
        app.state.store.close()
        store.close()


def test_hitl_toggle_mid_session_applies_next_step(make_harness: MakeHarness) -> None:
    """PATCH writes the fact now; the running drive pauses from the next step."""
    harness = make_harness(agent_max_steps=5)
    session_id = harness.session("toggle")
    pause_before = harness.drive(session_id)["pause_before"]

    # The default Auto preset is smart: no per-step pause.
    assert pause_before(LoopState(steps=2)) is False

    response = harness.client.patch(f"/sessions/{session_id}/hitl", json={"profile": "manual"})
    assert response.status_code == 200
    assert response.json() == {
        "session_id": session_id,
        "hitl_profile": "manual",
    }
    assert harness.store.get_fact(session_id, "hitl_profile") == {"profile": "manual"}
    # The same drive (its callback) now stops at the next boundary.
    assert pause_before(LoopState(steps=2)) is True

    response = harness.client.patch(f"/sessions/{session_id}/hitl", json={"profile": "smart"})
    assert response.status_code == 200
    assert pause_before(LoopState(steps=2)) is False


def test_legacy_manual_session_reads_without_migration(tmp_path: Path) -> None:
    """A pre-toggle row (column ``manual``) keeps its preset without a rewrite."""
    store = make_store(tmp_path)
    try:
        store.create_session("legacy", source="test")
        # Simulate a pre-toggle database: the column existed and no hitl_profile
        # fact was written yet. New databases no longer create the column.
        with store.write_transaction() as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
            if "agent_mode" not in columns:
                conn.execute(
                    "ALTER TABLE sessions ADD COLUMN agent_mode TEXT NOT NULL DEFAULT 'auto'"
                )
            conn.execute("UPDATE sessions SET agent_mode = 'manual' WHERE session_id = 'legacy'")

        row = store.get_session("legacy")
        assert row is not None
        assert hitl_profile_name(store, "legacy", row) == "manual"
        # Reading resolves the legacy row; it never migrates it or writes a fact.
        assert store.get_fact("legacy", "hitl_profile") is None
    finally:
        store.close()


def test_an_unset_effect_list_keeps_the_manual_preset_gates(tmp_path: Path) -> None:
    """LOOM_AGENT_ASK_EFFECTS unset must not silently empty the manual gates.

    The driver used to pass an empty frozenset when the variable was unset,
    which overrode the preset's own shell/network set: the documented manual
    gate for a network call simply never asked.
    """
    from loom.agent.policy import HITL_PROFILES, ToolEffect
    from loom.server.agent_driver import configured_ask_effects

    config = graph_config(tmp_path)
    assert config.agent_ask_effects == ""
    assert configured_ask_effects(config) is None
    assert ToolEffect.NETWORK in HITL_PROFILES["manual"].ask_effects

    config.agent_ask_effects = "network"
    assert configured_ask_effects(config) == frozenset({ToolEffect.NETWORK})
