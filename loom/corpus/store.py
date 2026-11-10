"""``CorpusStore`` protocol and its SQLite implementation (spec §8.2).

The corpus lives in the shared durable SQLite next to sessions, facts and
memory: joins with sessions/artifacts stay in one database and an attachment
commits in one transaction with its audit entry. The protocol is the seam —
a future backend must not touch calling code.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from loom.corpus.models import CorpusEntity, EntityKind, ValidationError, canonical_payload
from loom.server.store import SessionStore

__all__ = ["CorpusStore", "SqliteCorpusStore"]


def _now() -> str:
    """Current time as an ISO-8601 UTC string."""
    return datetime.now(UTC).isoformat()


@runtime_checkable
class CorpusStore(Protocol):
    """Storage seam for typed corpus entities (spec §8.2)."""

    def add_entity(
        self,
        kind: EntityKind,
        payload: Mapping[str, Any],
        *,
        topic_id: str | None = None,
        session_id: str | None = None,
        step_id: str | None = None,
    ) -> str:
        """Store one typed entity; return its id."""
        ...  # pragma: no cover

    def link(self, src_id: str, dst_id: str, rel: str) -> None:
        """Record a directed relation between two entities."""
        ...  # pragma: no cover

    def get(self, entity_id: str) -> CorpusEntity | None:
        """One entity by id, or None when it is not stored."""
        ...  # pragma: no cover

    def update_payload(self, entity_id: str, payload: Mapping[str, Any]) -> None:
        """Rewrite one entity payload, validated against its kind.

        Raises:
            ValidationError: The entity does not exist, or the payload does
                not match the model of its kind or the corpus budget.

        """
        ...  # pragma: no cover

    def search(
        self,
        query: str,
        *,
        kind: str | None = None,
        topic_id: str | None = None,
        limit: int = 20,
    ) -> list[CorpusEntity]:
        """Entities matching ``query``, best match first; empty query: newest first."""
        ...  # pragma: no cover

    def by_topic(self, topic_id: str, *, kind: str | None = None) -> list[CorpusEntity]:
        """Entities attached to one topic, in insertion order."""
        ...  # pragma: no cover

    def by_session(self, session_id: str) -> list[CorpusEntity]:
        """Entities attached by one session, in insertion order."""
        ...  # pragma: no cover


def _entity(row: sqlite3.Row) -> CorpusEntity:
    return CorpusEntity(
        id=row["id"],
        kind=row["kind"],
        topic_id=row["topic_id"],
        session_id=row["session_id"],
        created_at=row["created_at"],
        payload=json.loads(row["payload"]),
    )


#: Words of a user query: every script's letters and digits, nothing else.
_FTS_TOKEN_RE = re.compile(r"\w+")


def _fts_tokens(query: str) -> list[str]:
    """Word tokens of a user query, lowercased to match the unicode61 index."""
    return _FTS_TOKEN_RE.findall(query.lower())


def _fts_match(tokens: Sequence[str], operator: str) -> str:
    """Quote every token and join them, so user punctuation stays plain text."""
    return f" {operator} ".join(f'"{token}"' for token in tokens)


def _filter_clauses(kind: str | None, topic_id: str | None) -> tuple[list[str], list[Any]]:
    """WHERE fragments and their parameters narrowing a query to kind and topic."""
    clauses: list[str] = []
    params: list[Any] = []
    if kind is not None:
        clauses.append("e.kind = ?")
        params.append(kind)
    if topic_id is not None:
        clauses.append("e.topic_id = ?")
        params.append(topic_id)
    return clauses, params


class SqliteCorpusStore:
    """CorpusStore over the shared durable SQLite connection.

    Args:
        store: The SessionStore whose connection, lock and transactions own
            the corpus tables.

    """

    def __init__(self, store: SessionStore) -> None:
        self._store = store

    def add_entity(
        self,
        kind: EntityKind,
        payload: Mapping[str, Any],
        *,
        topic_id: str | None = None,
        session_id: str | None = None,
        step_id: str | None = None,
    ) -> str:
        """Validate the payload against its kind and insert the entity.

        Raises:
            ValidationError: Unknown kind, a payload that does not match its
                model, or one larger than the corpus budget.

        """
        body = canonical_payload(kind, payload)
        entity_id = uuid.uuid4().hex
        with self._store.write_transaction() as conn:
            conn.execute(
                "INSERT INTO corpus_entities"
                " (id, kind, topic_id, session_id, step_id, created_at, payload)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    entity_id,
                    kind,
                    topic_id,
                    session_id,
                    step_id,
                    _now(),
                    json.dumps(body, ensure_ascii=False, sort_keys=True),
                ),
            )
        return entity_id

    def link(self, src_id: str, dst_id: str, rel: str) -> None:
        """Record a directed relation (claim→paper, hypothesis→claim, ...)."""
        with self._store.write_transaction() as conn:
            conn.execute(
                "INSERT INTO corpus_links (src_id, dst_id, rel) VALUES (?, ?, ?)",
                (src_id, dst_id, rel),
            )

    def get(self, entity_id: str) -> CorpusEntity | None:
        """One entity by id, or None when it is not stored."""
        with self._store.locked() as conn:
            row = conn.execute(
                "SELECT * FROM corpus_entities WHERE id = ?", (entity_id,)
            ).fetchone()
        return None if row is None else _entity(row)

    def update_payload(self, entity_id: str, payload: Mapping[str, Any]) -> None:
        """Rewrite one entity payload, validated against its kind.

        A hypothesis changes status when its evidence changes; the entity keeps
        its id, session and topic, so every link to it stays valid.

        Raises:
            ValidationError: The entity does not exist, or the payload does not
                match the model of its kind or the corpus budget.

        """
        entity = self.get(entity_id)
        if entity is None:
            raise ValidationError(f"unknown corpus entity {entity_id!r}")
        body = canonical_payload(entity.kind, payload)
        with self._store.write_transaction() as conn:
            conn.execute(
                "UPDATE corpus_entities SET payload = ? WHERE id = ?",
                (json.dumps(body, ensure_ascii=False, sort_keys=True), entity_id),
            )

    def search(
        self,
        query: str,
        *,
        kind: str | None = None,
        topic_id: str | None = None,
        limit: int = 20,
    ) -> list[CorpusEntity]:
        """Entities matching ``query``, best match first; empty query: newest first.

        FTS5 does the matching: the unicode61 tokenizer folds case for every
        script (SQLite ``lower`` folds ASCII only, so Cyrillic used to miss)
        and bm25 ranks the rows. A database whose FTS index is missing still
        answers through the old substring scan instead of failing.
        """
        needle = query.strip()
        if not needle:
            return [_entity(row) for row in self._newest(kind=kind, topic_id=topic_id, limit=limit)]
        tokens = _fts_tokens(needle)
        if not tokens:
            # Punctuation only: a token index cannot match it, and handing it
            # to the FTS5 parser would only risk a syntax error.
            return []
        rows = self._ranked(needle, tokens, kind=kind, topic_id=topic_id, limit=limit)
        return [_entity(row) for row in rows]

    def _newest(self, *, kind: str | None, topic_id: str | None, limit: int) -> list[sqlite3.Row]:
        """Every entity, newest first — the behaviour of a blank query."""
        clauses, params = _filter_clauses(kind, topic_id)
        sql = "SELECT e.* FROM corpus_entities e"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY e.rowid DESC LIMIT ?"
        params.append(max(0, int(limit)))
        with self._store.locked() as conn:
            return conn.execute(sql, params).fetchall()

    def _ranked(
        self,
        needle: str,
        tokens: Sequence[str],
        *,
        kind: str | None,
        topic_id: str | None,
        limit: int,
    ) -> list[sqlite3.Row]:
        """AND the tokens, retry with OR when nothing matches, else scan.

        The substring scan is the fallback for a database whose FTS table is
        absent (written before the index existed, or an SQLite without FTS5):
        search degrades to its old behaviour rather than raising.
        """
        try:
            rows = self._search_fts(tokens, "AND", kind=kind, topic_id=topic_id, limit=limit)
            if not rows and len(tokens) > 1:
                rows = self._search_fts(tokens, "OR", kind=kind, topic_id=topic_id, limit=limit)
        except sqlite3.OperationalError:
            return self._search_substring(needle, kind=kind, topic_id=topic_id, limit=limit)
        return rows

    def _search_fts(
        self,
        tokens: Sequence[str],
        operator: str,
        *,
        kind: str | None,
        topic_id: str | None,
        limit: int,
    ) -> list[sqlite3.Row]:
        """One FTS5 MATCH query: bm25 ascending, ties to the newest rowid."""
        clauses, params = _filter_clauses(kind, topic_id)
        params.insert(0, _fts_match(tokens, operator))
        sql = (
            "SELECT e.* FROM corpus_entities_fts"
            " JOIN corpus_entities e ON e.rowid = corpus_entities_fts.rowid"
            " WHERE corpus_entities_fts MATCH ?"
        )
        if clauses:
            sql += " AND " + " AND ".join(clauses)
        sql += " ORDER BY bm25(corpus_entities_fts), e.rowid DESC LIMIT ?"
        params.append(max(0, int(limit)))
        with self._store.locked() as conn:
            return conn.execute(sql, params).fetchall()

    def _search_substring(
        self,
        needle: str,
        *,
        kind: str | None,
        topic_id: str | None,
        limit: int,
    ) -> list[sqlite3.Row]:
        """Legacy instr() scan: works without FTS5, but folds ASCII case only."""
        clauses, params = _filter_clauses(kind, topic_id)
        clauses.insert(0, "instr(lower(e.payload), lower(?)) > 0")
        params.insert(0, needle)
        sql = "SELECT e.* FROM corpus_entities e WHERE " + " AND ".join(clauses)
        sql += " ORDER BY e.rowid DESC LIMIT ?"
        params.append(max(0, int(limit)))
        with self._store.locked() as conn:
            return conn.execute(sql, params).fetchall()

    def by_topic(self, topic_id: str, *, kind: str | None = None) -> list[CorpusEntity]:
        """Entities attached to one topic, in insertion order."""
        sql = "SELECT * FROM corpus_entities WHERE topic_id = ?"
        params: list[Any] = [topic_id]
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY rowid"
        with self._store.locked() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_entity(row) for row in rows]

    def by_session(self, session_id: str) -> list[CorpusEntity]:
        """Entities attached by one session, in insertion order."""
        with self._store.locked() as conn:
            rows = conn.execute(
                "SELECT * FROM corpus_entities WHERE session_id = ? ORDER BY rowid",
                (session_id,),
            ).fetchall()
        return [_entity(row) for row in rows]
