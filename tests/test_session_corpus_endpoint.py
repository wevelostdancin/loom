"""GET /sessions/{id}/corpus: the research memory of one session (spec §8.1).

The webapp's session panel shows what a session already attached, not the union
of a topic: the endpoint returns that session's entities, filtered by kind, and
an unknown session is a 404 instead of an empty list.
"""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.core.config import LoomConfig
from loom.corpus.store import SqliteCorpusStore
from loom.server.api import create_app


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    return TestClient(create_app(config))


def _paper(title: str = "Single-cell RNA-seq of maize roots") -> dict[str, object]:
    return {
        "title": title,
        "authors": ["Li, Q.", "Smith, J."],
        "year": 2024,
        "abstract": "We profile root cells across a drought time course.",
        "pmid": "12345678",
        "doi": "10.1000/xyz",
        "source": "pubmed",
    }


def _claim() -> dict[str, object]:
    return {
        "text": "Maize roots induce suberin biosynthesis under drought",
        "paper_id": "paper-1",
        "locator": "section:Results#p3",
        "quote": "suberin biosynthesis genes were induced 4-fold",
    }


@pytest.fixture()
def corpus(client: TestClient) -> Generator[tuple[SqliteCorpusStore, str, list[str]], None, None]:
    store = client.app.state.store
    store.create_session("s1", source="interactive")
    store.create_session("s2", source="interactive")
    corpus = SqliteCorpusStore(store)
    ids = [
        corpus.add_entity("paper", _paper(), session_id="s1"),
        corpus.add_entity("claim", _claim(), session_id="s1"),
        corpus.add_entity(
            "hypothesis",
            {"text": "Suberin biosynthesis protects roots from drought"},
            session_id="s1",
        ),
        corpus.add_entity("paper", _paper("A foreign paper"), session_id="s2"),
    ]
    yield corpus, "s1", ids


def test_the_session_corpus_lists_only_that_session(
    client: TestClient, corpus: tuple[SqliteCorpusStore, str, list[str]]
) -> None:
    _corpus, session_id, ids = corpus

    response = client.get(f"/sessions/{session_id}/corpus")

    assert response.status_code == 200
    body = response.json()
    assert body["session_id"] == session_id
    assert [entity["id"] for entity in body["entities"]] == ids[:3]
    assert {entity["kind"] for entity in body["entities"]} == {"paper", "claim", "hypothesis"}
    assert all(entity["session_id"] == session_id for entity in body["entities"])
    assert body["entities"][0]["payload"]["title"] == "Single-cell RNA-seq of maize roots"


def test_the_kind_filter_narrows_the_session_corpus(
    client: TestClient, corpus: tuple[SqliteCorpusStore, str, list[str]]
) -> None:
    _corpus, session_id, _ids = corpus

    claims = client.get(f"/sessions/{session_id}/corpus", params={"kind": "claim"})

    assert claims.status_code == 200
    assert [entity["kind"] for entity in claims.json()["entities"]] == ["claim"]


def test_an_unknown_session_is_a_404(client: TestClient) -> None:
    assert client.get("/sessions/no-such-session/corpus").status_code == 404


def test_an_unknown_kind_is_a_422(
    client: TestClient, corpus: tuple[SqliteCorpusStore, str, list[str]]
) -> None:
    _corpus, session_id, _ids = corpus

    response = client.get(f"/sessions/{session_id}/corpus", params={"kind": "nonsense"})

    assert response.status_code == 422


def test_an_empty_session_returns_an_empty_corpus(client: TestClient) -> None:
    store = client.app.state.store
    store.create_session("empty", source="interactive")

    response = client.get("/sessions/empty/corpus")

    assert response.status_code == 200
    assert response.json() == {"session_id": "empty", "entities": []}
