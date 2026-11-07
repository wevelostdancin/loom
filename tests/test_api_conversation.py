"""Follow-up conversation route: only a finished agent session accepts a turn."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.core.config import LoomConfig
from loom.server.api import create_app


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    config = LoomConfig(db_path=str(tmp_path / "loom.db"), agent_loop=True)
    return TestClient(create_app(config))


def test_a_pending_session_does_not_accept_a_follow_up(client: TestClient) -> None:
    created = client.post("/sessions", json={"task_text": "привет"})
    assert created.status_code == 201
    session_id = created.json()["session_id"]

    response = client.post(f"/sessions/{session_id}/messages", json={"task_text": "ещё"})

    assert response.status_code == 409
    assert "wait for it to finish" in response.json()["detail"]


def test_an_unknown_session_is_404(client: TestClient) -> None:
    assert client.post("/sessions/nope/messages", json={"task_text": "ещё"}).status_code == 404


def test_a_graph_session_is_not_a_conversation(client: TestClient) -> None:
    store = client.app.state.store
    store.create_session(
        "s1",
        source="test",
        task_text="manifest",
        mode="explore",
        runtime="graph",
    )
    store.update_status("s1", "done")

    response = client.post("/sessions/s1/messages", json={"task_text": "ещё"})

    assert response.status_code == 409
    assert "only agent sessions" in response.json()["detail"]
