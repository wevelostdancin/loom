"""FTS5 memory and session search (frontier audit A2)."""

from __future__ import annotations

from loom.agent.transcript import TranscriptEntry, TranscriptStore
from loom.server.store import SessionStore


def test_memories_fts_ranks_the_exact_phrase_first(tmp_path) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        store.add_memory("general note about rice", "fact")
        store.add_memory(
            "rice stress differential expression needs a pinned reference", "domain_insight"
        )
        rows = store.search_memories("differential expression", limit=5)
        assert rows
        assert rows[0]["kind"] == "domain_insight"
        assert "differential expression" in rows[0]["text"]
    finally:
        store.close()


def test_fts_backfills_an_older_database_without_duplicates(tmp_path) -> None:
    path = str(tmp_path / "loom.db")
    first = SessionStore(path)
    first.add_memory("legacy rice fact", "fact")
    first.create_session("s1", source="interactive", task_text="unrelated")
    TranscriptStore(first).append(
        "s1", TranscriptEntry(role="user", content="legacy transcript hit")
    )
    first.close()

    second = SessionStore(path)
    try:
        assert second.search_memories("legacy rice")[0]["text"] == "legacy rice fact"
        hits = second.search_sessions("transcript")
        assert [hit["session_id"] for hit in hits] == ["s1"]
        assert "legacy transcript" in (hits[0]["snippet"] or "")
    finally:
        second.close()

    third = SessionStore(path)
    try:
        assert len(third.search_sessions("transcript")) == 1
    finally:
        third.close()
