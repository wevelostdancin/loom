"""``CorpusStore`` protocol and its SQLite implementation (spec §8.2).

The corpus lives in the shared durable SQLite next to sessions, facts and
memory: joins with sessions/artifacts stay in one database and an attachment
commits in one transaction with its audit entry. The protocol is the seam —
a future backend must not touch calling code.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from loom.corpus.models import CorpusEntity, EntityKind, canonical_payload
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

    def search(
        self,
        query: str,
        *,
        kind: str | None = None,
        topic_id: str | None = None,
        limit: int = 20,
    ) -> list[CorpusEntity]:
        """Entities whose payload contains ``query``, newest first."""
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

    def search(
        self,
        query: str,
        *,
        kind: str | None = None,
        topic_id: str | None = None,
        limit: int = 20,
    ) -> list[CorpusEntity]:
        """Entities whose payload contains ``query``, newest first.

        The match is a case-insensitive substring for ASCII (SQLite ``lower``
        does not fold Cyrillic); an empty query matches every entity.
        """
        clauses: list[str] = []
        params: list[Any] = []
        if query.strip():
            clauses.append("instr(lower(payload), lower(?)) > 0")
            params.append(query.strip())
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        if topic_id is not None:
            clauses.append("topic_id = ?")
            params.append(topic_id)
        sql = "SELECT * FROM corpus_entities"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY rowid DESC LIMIT ?"
        params.append(max(0, int(limit)))
        with self._store.locked() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_entity(row) for row in rows]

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
