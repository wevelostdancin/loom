"""Research topics: a durable thread over sessions and their corpus (spec §4.1).

A topic is the stable shell around a series of sessions on one question: its
name, its question and the corpus accumulated so far. The topic's corpus is
the union of the corpora of its sessions plus the entities attached to the
topic directly, so an insight found in one session is visible in the next.

A topic is optional: a one-off session keeps working without one, and the
session→topic link is an append-only session fact (``topic_id``), not a
column — moving a session to another topic keeps the previous link readable.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from loom.corpus.models import CorpusEntity
from loom.corpus.store import CorpusStore
from loom.server.store import SessionStore

__all__ = [
    "COUNTER_KINDS",
    "FACT_TOPIC",
    "Topic",
    "create_topic",
    "get_topic",
    "list_topics",
    "set_session_topic",
    "set_topic_summary",
    "topic_corpus",
]

#: Session fact kind that links a session to its topic (spec §4.1).
FACT_TOPIC = "topic_id"

#: Corpus kinds the topic counters expose (spec §4.1 home) and their names.
COUNTER_KINDS: dict[str, str] = {
    "paper": "papers",
    "claim": "claims",
    "algorithm": "algorithms",
    "hypothesis": "hypotheses",
}


@dataclass(frozen=True)
class Topic:
    """One research thread: what it is called, what it asks, when it started."""

    id: str
    title: str
    question: str
    created_at: str
    #: The last attachment summary a session of this topic recorded (spec §8.4);
    #: empty until a session in the topic closes.
    summary: str = ""


def _now() -> str:
    """Current time as an ISO-8601 UTC string."""
    return datetime.now(UTC).isoformat()


def _fact_payload(text: str) -> dict[str, Any]:
    """Decode a stored fact payload; a hand-edited row never breaks a read."""
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _topic_session_ids(conn: sqlite3.Connection, topic_id: str) -> list[str]:
    """Sessions whose latest ``topic_id`` fact names the topic, oldest link first."""
    rows = conn.execute(
        "SELECT fact.session_id AS session_id, fact.payload AS payload"
        " FROM session_facts AS fact"
        " WHERE fact.kind = ?"
        "   AND fact.revision = (SELECT MAX(latest.revision)"
        "                        FROM session_facts AS latest"
        "                        WHERE latest.session_id = fact.session_id"
        "                          AND latest.kind = fact.kind)"
        " ORDER BY fact.created_at, fact.session_id",
        (FACT_TOPIC,),
    ).fetchall()
    return [
        str(row["session_id"])
        for row in rows
        if _fact_payload(row["payload"]).get("topic_id") == topic_id
    ]


def _topic_counts(conn: sqlite3.Connection, topic_id: str) -> dict[str, int]:
    """Accumulated corpus of a topic by kind (the home counters, spec §4.1)."""
    session_ids = _topic_session_ids(conn, topic_id)
    sql = "SELECT kind, COUNT(*) AS total FROM corpus_entities WHERE topic_id = ?"
    params: list[Any] = [topic_id]
    if session_ids:
        sql += f" OR session_id IN ({', '.join('?' for _ in session_ids)})"
        params.extend(session_ids)
    sql += " GROUP BY kind"
    totals = {row["kind"]: int(row["total"]) for row in conn.execute(sql, params)}
    return {counter: totals.get(kind, 0) for kind, counter in COUNTER_KINDS.items()}


def create_topic(store: SessionStore, title: str, question: str = "") -> Topic:
    """Create a research topic and return it.

    Raises:
        ValueError: The title is blank (a nameless thread could not be listed).

    """
    clean_title = title.strip()
    if not clean_title:
        raise ValueError("a topic needs a non-empty title")
    topic = Topic(
        id=uuid.uuid4().hex,
        title=clean_title,
        question=question.strip(),
        created_at=_now(),
    )
    with store.write_transaction() as conn:
        conn.execute(
            "INSERT INTO corpus_topics (id, title, question, created_at) VALUES (?, ?, ?, ?)",
            (topic.id, topic.title, topic.question, topic.created_at),
        )
    return topic


def get_topic(store: SessionStore, topic_id: str) -> Topic | None:
    """One topic by id, or None when it was never created."""
    with store.locked() as conn:
        row = conn.execute(
            "SELECT id, title, question, created_at, summary FROM corpus_topics WHERE id = ?",
            (topic_id,),
        ).fetchone()
    if row is None:
        return None
    return Topic(
        id=row["id"],
        title=row["title"],
        question=row["question"],
        created_at=row["created_at"],
        summary=str(row["summary"] or ""),
    )


def set_topic_summary(store: SessionStore, topic_id: str, summary: str) -> None:
    """Store the closing attachment summary of one of the topic's sessions (§8.4).

    The topic keeps the latest summary its sessions recorded: the corpus is
    already the union of their entities, so the summary is the readable half of
    "nothing is lost" rather than a second copy of the attachments.
    """
    with store.write_transaction() as conn:
        conn.execute(
            "UPDATE corpus_topics SET summary = ? WHERE id = ?",
            (summary, topic_id),
        )


def set_session_topic(store: SessionStore, session_id: str, topic_id: str) -> None:
    """Point a session at a topic through the append-only ``topic_id`` fact.

    Raises:
        ValueError: The topic does not exist.

    """
    if get_topic(store, topic_id) is None:
        raise ValueError(f"unknown topic: {topic_id}")
    store.set_fact(session_id, FACT_TOPIC, {"topic_id": topic_id})


def topic_corpus(corpus: CorpusStore, store: SessionStore, topic_id: str) -> list[CorpusEntity]:
    """The accumulated corpus of a topic, oldest entity first.

    The union of the corpora of the sessions attached to the topic and the
    entities attached to the topic directly; an entity that is both belongs to
    the topic once.
    """
    entities: dict[str, CorpusEntity] = {}
    with store.locked() as conn:
        session_ids = _topic_session_ids(conn, topic_id)
    for session_id in session_ids:
        for entity in corpus.by_session(session_id):
            entities.setdefault(entity.id, entity)
    for entity in corpus.by_topic(topic_id):
        entities.setdefault(entity.id, entity)
    return sorted(entities.values(), key=lambda entity: entity.created_at)


def list_topics(store: SessionStore) -> list[dict[str, Any]]:
    """Every topic, oldest first, with the entity counts of its corpus by kind."""
    with store.locked() as conn:
        rows = conn.execute(
            "SELECT id, title, question, created_at, summary FROM corpus_topics ORDER BY rowid"
        ).fetchall()
        return [
            {
                "id": row["id"],
                "title": row["title"],
                "question": row["question"],
                "created_at": row["created_at"],
                "summary": str(row["summary"] or ""),
                "counts": _topic_counts(conn, row["id"]),
            }
            for row in rows
        ]
