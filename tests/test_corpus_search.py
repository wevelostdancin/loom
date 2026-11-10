"""Corpus search: FTS5 case folding, bm25 ranking, filters and the fallback.

SQLite's lower() folds ASCII only, so the old instr scan never found
"резистентность" in "Резистентность" and returned every hit newest-first. The
FTS5 index over the payload folds every script and ranks the rows instead.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Generator
from pathlib import Path

import pytest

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
        "authors": ["Li, Q."],
        "year": 2024,
        "abstract": "We profile root cells across a drought time course.",
        "source": "pubmed",
    }
    payload.update(overrides)
    return payload


def _claim(text: str, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "text": text,
        "paper_id": "p1",
        "locator": "section:Results#p3",
        "quote": "the quoted sentence",
    }
    payload.update(overrides)
    return payload


def test_search_folds_cyrillic_case(corpus: SqliteCorpusStore) -> None:
    claim_id = corpus.add_entity(
        "claim", _claim("Резистентность к гербицидам связана с заменой Pro197")
    )

    assert [entity.id for entity in corpus.search("резистентность")] == [claim_id]
    assert [entity.id for entity in corpus.search("РЕЗИСТЕНТНОСТЬ")] == [claim_id]
    assert [entity.id for entity in corpus.search("Резистентность")] == [claim_id]


def test_search_ranks_the_best_bm25_match_first(corpus: SqliteCorpusStore) -> None:
    short_id = corpus.add_entity("paper", _paper(title="Drought resistance gene", abstract=""))
    long_id = corpus.add_entity(
        "paper",
        _paper(
            title="Drought resistance gene",
            abstract=" ".join(["filler"] * 80) + " drought resistance gene",
        ),
    )
    other_id = corpus.add_entity("paper", _paper(title="Drought time course", abstract=""))

    found = [entity.id for entity in corpus.search("drought resistance")]
    # Every word must appear; the shorter body ranks higher by bm25.
    assert found == [short_id, long_id]
    assert other_id not in found


def test_search_breaks_bm25_ties_by_newest_row(corpus: SqliteCorpusStore) -> None:
    first = corpus.add_entity("paper", _paper(title="Drought resistance gene", abstract=""))
    second = corpus.add_entity("paper", _paper(title="Drought resistance gene", abstract=""))

    assert [entity.id for entity in corpus.search("drought resistance")] == [second, first]


def test_search_treats_fts_syntax_as_plain_text(corpus: SqliteCorpusStore) -> None:
    paper_id = corpus.add_entity("paper", _paper())

    # Each of these is invalid or hostile FTS5 syntax; quoting keeps it text.
    for hostile in ["-", "*", ":", '"', "NEAR(", "AND OR NOT", "payload:x*", '"unterminated']:
        assert corpus.search(hostile) == []

    assert [entity.id for entity in corpus.search("maize -roots")] == [paper_id]
    assert [entity.id for entity in corpus.search('maize "roots"')] == [paper_id]


def test_search_applies_kind_and_topic_filters(corpus: SqliteCorpusStore) -> None:
    corpus.add_entity("paper", _paper(), topic_id="t1")
    claim_id = corpus.add_entity("claim", _claim("Suberin biosynthesis is induced"), topic_id="t1")
    other_id = corpus.add_entity(
        "paper", _paper(title="Maize root suberin profiling"), topic_id="t2"
    )

    assert [entity.id for entity in corpus.search("suberin", topic_id="t1")] == [claim_id]
    assert [entity.id for entity in corpus.search("suberin", kind="paper")] == [other_id]
    assert corpus.search("suberin", kind="paper", topic_id="t1") == []
    assert corpus.search("suberin", topic_id="t3") == []


def test_empty_query_lists_every_entity_newest_first(corpus: SqliteCorpusStore) -> None:
    first = corpus.add_entity("paper", _paper(), topic_id="t1")
    second = corpus.add_entity(
        "dataset",
        {"description": "Drought time course", "accession": "GSE12345", "source": "geo"},
        topic_id="t1",
    )
    third = corpus.add_entity("paper", _paper(title="Rice panicle architecture"), topic_id="t2")

    assert [entity.id for entity in corpus.search("")] == [third, second, first]
    assert [entity.id for entity in corpus.search("   ")] == [third, second, first]
    assert [entity.id for entity in corpus.search("", topic_id="t1")] == [second, first]
    assert [entity.id for entity in corpus.search("", limit=2)] == [third, second]


def test_search_falls_back_to_substring_when_fts_is_unavailable(
    corpus: SqliteCorpusStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    paper_id = corpus.add_entity("paper", _paper())

    def _missing_fts(*args: object, **kwargs: object) -> list[sqlite3.Row]:
        raise sqlite3.OperationalError("no such table: corpus_entities_fts")

    monkeypatch.setattr(SqliteCorpusStore, "_search_fts", _missing_fts)

    # An old database (or an SQLite without FTS5) still answers, without raising.
    assert [entity.id for entity in corpus.search("maize")] == [paper_id]
    assert corpus.search("nothing-like-this") == []


def test_migration_backfills_fts_for_rows_of_an_older_database(tmp_path: Path) -> None:
    path = str(tmp_path / "loom.db")
    first = SessionStore(path)
    claim_id = SqliteCorpusStore(first).add_entity(
        "claim", _claim("Резистентность к гербицидам связана с заменой Pro197")
    )
    first.close()

    # Simulate the release before the corpus index existed.
    with sqlite3.connect(path) as conn:
        for trigger in ("corpus_entities_ai", "corpus_entities_ad", "corpus_entities_au"):
            conn.execute(f"DROP TRIGGER {trigger}")
        conn.execute("DROP TABLE corpus_entities_fts")
        conn.execute("UPDATE schema_version SET version = 5 WHERE id = 1")
        conn.commit()

    second = SessionStore(path)
    try:
        corpus = SqliteCorpusStore(second)
        assert [entity.id for entity in corpus.search("резистентность")] == [claim_id]
        # The migration recreates the triggers too, so new rows are indexed.
        added = corpus.add_entity("paper", _paper(title="Suberin biosynthesis in maize roots"))
        assert [entity.id for entity in corpus.search("suberin")] == [added]
    finally:
        second.close()
