"""CorpusStore round trips, links and the payload budget (spec §8.2).

The corpus lives in the shared SQLite next to sessions and memory: metadata
rows only, a typed JSON payload bounded to 4 KiB, and links between entities.
"""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest

from loom.corpus.models import ValidationError
from loom.corpus.store import SqliteCorpusStore
from loom.server.store import SessionStore


@pytest.fixture()
def store(tmp_path: Path) -> Generator[SessionStore, None, None]:
    s = SessionStore(str(tmp_path / "loom.db"))
    yield s
    s.close()


@pytest.fixture()
def corpus(store: SessionStore) -> SqliteCorpusStore:
    return SqliteCorpusStore(store)


def _paper(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "title": "Single-cell RNA-seq of maize roots",
        "authors": ["Li, Q.", "Smith, J."],
        "year": 2024,
        "abstract": "We profile root cells across a drought time course.",
        "pmid": "12345678",
        "doi": "10.1000/xyz",
        "source": "pubmed",
    }
    payload.update(overrides)
    return payload


def test_add_entity_roundtrip_and_search(corpus: SqliteCorpusStore) -> None:
    paper_id = corpus.add_entity("paper", _paper())

    assert len(paper_id) == 32
    entity = corpus.get(paper_id)
    assert entity is not None
    assert entity.id == paper_id
    assert entity.kind == "paper"
    assert entity.topic_id is None
    assert entity.session_id is None
    assert entity.created_at
    assert entity.payload["title"] == "Single-cell RNA-seq of maize roots"
    assert entity.payload["authors"] == ["Li, Q.", "Smith, J."]
    assert entity.payload["pmid"] == "12345678"

    assert [found.id for found in corpus.search("single-cell")] == [paper_id]
    assert corpus.search("nothing-like-this") == []
    assert corpus.search("single-cell", kind="claim") == []


def test_link_and_by_topic(store: SessionStore, corpus: SqliteCorpusStore) -> None:
    paper_id = corpus.add_entity("paper", _paper(), topic_id="t1")
    claim_id = corpus.add_entity(
        "claim",
        {
            "text": "Maize roots induce suberin biosynthesis under drought",
            "paper_id": paper_id,
            "locator": "section:Results#p3",
            "quote": "suberin biosynthesis genes were induced 4-fold",
        },
        topic_id="t1",
    )

    corpus.link(claim_id, paper_id, "claim_of")

    with store.locked() as conn:
        rows = conn.execute("SELECT src_id, dst_id, rel FROM corpus_links").fetchall()
    assert [(row["src_id"], row["dst_id"], row["rel"]) for row in rows] == [
        (claim_id, paper_id, "claim_of")
    ]

    assert [entity.id for entity in corpus.by_topic("t1")] == [paper_id, claim_id]
    assert [entity.id for entity in corpus.by_topic("t1", kind="claim")] == [claim_id]
    assert corpus.by_topic("other-topic") == []


def test_by_session(corpus: SqliteCorpusStore) -> None:
    dataset_id = corpus.add_entity(
        "dataset",
        {"description": "Drought time course", "accession": "GSE12345", "source": "geo"},
        session_id="s1",
    )
    method_id = corpus.add_entity(
        "method",
        {"description": "10x Chromium 3' scRNA-seq"},
        session_id="s2",
    )

    assert [entity.id for entity in corpus.by_session("s1")] == [dataset_id]
    assert [entity.id for entity in corpus.by_session("s2")] == [method_id]
    assert corpus.by_session("s3") == []


def test_payload_size_rejected_over_4kb(corpus: SqliteCorpusStore) -> None:
    with pytest.raises(ValidationError):
        corpus.add_entity("paper", _paper(abstract="a" * 5000))

    assert corpus.search("a") == []
