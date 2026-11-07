"""Memory search over sessions: store + API (spec §1.3)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.agent.transcript import ASSISTANT, USER, TranscriptEntry, TranscriptStore
from loom.core.config import LoomConfig
from loom.server.api import create_app
from loom.server.store import SessionStore


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    config = LoomConfig(db_path=str(tmp_path / "loom.db"), agent_loop=True)
    return TestClient(create_app(config))


def test_session_search_finds_a_transcript_word(tmp_path) -> None:
    store = SessionStore(str(tmp_path / "db.sqlite"))
    store.create_session("s1", source="test", task_text="hello", runtime="agent")
    transcript = TranscriptStore(store)
    transcript.append_many(
        "s1",
        [
            TranscriptEntry(role=USER, content="do an RNA-seq analysis of rice"),
            TranscriptEntry(role=ASSISTANT, content="done"),
        ],
    )
    results = store.search_sessions("rice")
    assert len(results) == 1
    assert results[0]["session_id"] == "s1"
    assert results[0]["snippet"]


def test_session_search_matches_task_text_too(tmp_path) -> None:
    store = SessionStore(str(tmp_path / "db.sqlite"))
    store.create_session("s2", source="test", task_text="variant calling BRCA1", runtime="agent")
    assert store.search_sessions("BRCA1") != []
    assert store.search_sessions("zzznothing") == []


def test_session_search_endpoint(client: TestClient) -> None:
    store = client.app.state.store
    store.create_session("s1", source="test", task_text="maize yield study", runtime="agent")
    response = client.get("/sessions/search", params={"q": "maize"})
    assert response.status_code == 200
    results = response.json()["results"]
    assert any(item["session_id"] == "s1" for item in results)
