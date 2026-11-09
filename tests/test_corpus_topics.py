"""Research topics aggregating sessions and their corpus (spec §4.1).

A topic is the stable shell around a series of sessions on one question. Its
corpus is the union of the corpora of the sessions attached to it plus the
entities attached to the topic directly. The topic is optional: a one-off
session keeps working without one.
"""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.core.config import LoomConfig
from loom.corpus.store import SqliteCorpusStore
from loom.corpus.topics import (
    create_topic,
    list_topics,
    set_session_topic,
    topic_corpus,
)
from loom.server.api import create_app
from loom.server.store import SessionStore


@pytest.fixture()
def store(tmp_path: Path) -> Generator[SessionStore, None, None]:
    s = SessionStore(str(tmp_path / "loom.db"))
    yield s
    s.close()


@pytest.fixture()
def corpus(store: SessionStore) -> SqliteCorpusStore:
    return SqliteCorpusStore(store)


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


def test_create_topic_and_attach_session(store: SessionStore) -> None:
    topic = create_topic(
        store,
        "Maize drought response",
        "Which maize root genes answer drought?",
    )

    assert len(topic.id) == 32
    assert topic.title == "Maize drought response"
    assert topic.question == "Which maize root genes answer drought?"
    assert topic.created_at

    store.create_session("s1", source="interactive", task_text="survey maize drought papers")
    set_session_topic(store, "s1", topic.id)

    assert store.get_fact("s1", "topic_id") == {"topic_id": topic.id}
    assert [revision["payload"] for revision in store.get_fact_history("s1", "topic_id")] == [
        {"topic_id": topic.id}
    ]

    listed = list_topics(store)
    assert [item["id"] for item in listed] == [topic.id]
    assert listed[0]["title"] == "Maize drought response"
    assert listed[0]["counts"] == {
        "papers": 0,
        "claims": 0,
        "algorithms": 0,
        "hypotheses": 0,
    }

    # A nameless thread could not be listed, so it is refused up front.
    with pytest.raises(ValueError):
        create_topic(store, "   ")

    # The fact is append-only: re-attaching keeps the previous revision and the
    # latest one wins.
    other = create_topic(store, "Rice roots")
    set_session_topic(store, "s1", other.id)
    assert store.get_fact("s1", "topic_id") == {"topic_id": other.id}
    assert len(store.get_fact_history("s1", "topic_id")) == 2

    # A topic with no sessions counts zero, and a malformed (hand-edited) fact
    # never breaks the listing.
    store.create_session("s2", source="interactive")
    store.set_fact("s2", "topic_id", "not-json")
    assert [item["counts"] for item in list_topics(store)] == [
        {"papers": 0, "claims": 0, "algorithms": 0, "hypotheses": 0},
        {"papers": 0, "claims": 0, "algorithms": 0, "hypotheses": 0},
    ]


def test_topic_corpus_unions_session_attachments(
    store: SessionStore, corpus: SqliteCorpusStore
) -> None:
    topic = create_topic(store, "Maize drought response")
    for session_id in ("s1", "s2", "s3"):
        store.create_session(session_id, source="interactive")
    set_session_topic(store, "s1", topic.id)
    set_session_topic(store, "s2", topic.id)

    paper = corpus.add_entity("paper", _paper(), session_id="s1")
    claim = corpus.add_entity("claim", _claim(), session_id="s2")
    direct = corpus.add_entity(
        "hypothesis",
        {"text": "Suberin biosynthesis protects roots from drought"},
        topic_id=topic.id,
    )
    # An entity attached by a session of the topic AND directly to the topic
    # belongs to the topic once.
    both = corpus.add_entity(
        "algorithm",
        {
            "name": "drought_score",
            "description": "Score cells by suberin gene expression",
            "session_id": "s1",
            "artifact_path": "runs/s1/drought_score.py",
            "sha256": "a" * 64,
        },
        topic_id=topic.id,
        session_id="s1",
    )
    foreign = corpus.add_entity("paper", _paper("Rice panicle development"), session_id="s3")

    found = topic_corpus(corpus, store, topic.id)

    assert [entity.id for entity in found] == [paper, claim, direct, both]
    assert foreign not in [entity.id for entity in found]
    assert topic_corpus(corpus, store, "no-such-topic") == []


def test_topic_counters_endpoint(client: TestClient) -> None:
    store = client.app.state.store
    store.create_session("s1", source="interactive")
    store.create_session("s2", source="interactive")

    created = client.post(
        "/corpus/topics",
        json={"title": "Maize drought", "question": "Which genes?"},
    )
    assert created.status_code == 201
    topic = created.json()
    assert len(topic["id"]) == 32
    assert topic["title"] == "Maize drought"
    assert topic["question"] == "Which genes?"
    assert client.post("/corpus/topics", json={"title": "   "}).status_code == 422
    assert client.post("/corpus/topics", json={"title": ""}).status_code == 422
    assert (
        client.post("/sessions/no-such-session/topic", json={"topic_id": topic["id"]}).status_code
        == 404
    )

    attached = client.post("/sessions/s1/topic", json={"topic_id": topic["id"]})
    assert attached.status_code == 200
    assert attached.json() == {"session_id": "s1", "topic_id": topic["id"]}
    client.post("/sessions/s2/topic", json={"topic_id": topic["id"]})

    corpus = SqliteCorpusStore(store)
    paper = corpus.add_entity("paper", _paper(), session_id="s1")
    claim = corpus.add_entity("claim", _claim(), session_id="s2")
    algorithm = corpus.add_entity(
        "algorithm",
        {
            "name": "drought_score",
            "description": "Score cells by suberin gene expression",
            "session_id": "s1",
            "artifact_path": "runs/s1/drought_score.py",
            "sha256": "a" * 64,
        },
        topic_id=topic["id"],
    )
    hypothesis = corpus.add_entity(
        "hypothesis",
        {"text": "Suberin biosynthesis protects roots from drought"},
        topic_id=topic["id"],
    )

    listed = client.get("/corpus/topics")
    assert listed.status_code == 200
    topics = listed.json()["topics"]
    assert len(topics) == 1
    assert topics[0]["counts"] == {
        "papers": 1,
        "claims": 1,
        "algorithms": 1,
        "hypotheses": 1,
    }

    entities = client.get(f"/corpus/topics/{topic['id']}/entities")
    assert entities.status_code == 200
    assert {item["id"] for item in entities.json()["entities"]} == {
        paper,
        claim,
        algorithm,
        hypothesis,
    }

    claims = client.get(f"/corpus/topics/{topic['id']}/entities", params={"kind": "claim"})
    assert [item["kind"] for item in claims.json()["entities"]] == ["claim"]

    assert client.get("/corpus/topics/no-such-topic/entities").status_code == 404
    assert (
        client.get(
            f"/corpus/topics/{topic['id']}/entities", params={"kind": "nonsense"}
        ).status_code
        == 422
    )


def test_session_without_topic_still_works(client: TestClient) -> None:
    created = client.post("/sessions", json={"task_text": "survey maize papers"})
    assert created.status_code == 201
    session_id = created.json()["session_id"]

    facts = client.get(f"/sessions/{session_id}/facts").json()["facts"]
    assert "topic_id" not in facts
    assert client.get("/corpus/topics").json() == {"topics": []}

    # Attaching to a topic that does not exist is refused, never silently stored.
    unknown = client.post(f"/sessions/{session_id}/topic", json={"topic_id": "no-such-topic"})
    assert unknown.status_code == 404
    assert client.get(f"/sessions/{session_id}/facts").json()["facts"].get("topic_id") is None
