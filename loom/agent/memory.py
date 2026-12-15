# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
"""Agent memory: durable cross-session facts, extracted at session end (spec §1.3).

The pattern follows Hermes' memory_manager: the session end is the extraction
point (an aux model distills 0-5 durable facts), the next sessions search the
store and inject the relevant ones into the prompt. Everything is best-effort:
a missing model or a parse failure never breaks the session.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.agent.tools.sources.base import wrap_source
from loom.corpus.models import CorpusEntity
from loom.corpus.store import SqliteCorpusStore
from loom.corpus.topics import topic_corpus

__all__ = [
    "MEMORY_KINDS",
    "MemoryTools",
    "collect_prompt_memories",
    "extract_memories",
    "memory_search",
    "suggest_skill",
]

#: Payload quota of one entity in the "accumulated for this topic" prompt block.
PROMPT_ENTITY_CHARS = 500

MEMORY_KINDS = (
    "fact",
    "preference",
    "skill_hint",
    "user_preference",
    "domain_insight",
    "dataset_lesson",
    # failure_pattern is deliberately absent: those rows are written and read
    # by loom.healing.patterns as JSON, so memory_add/extract_memories must not
    # be able to create a free-text one (a recall would skip it silently).
)

_EXTRACT_PROMPT = (
    "Extract 0-6 durable memories from this session. Kinds: user_preference "
    "(stable facts about the user), domain_insight (a reusable scientific or "
    "procedural lesson: parameters, pitfalls, organism or tool specifics), "
    "dataset_lesson (what a concrete input needed or taught), fact, skill_hint. "
    "Prefer domain_insight/dataset_lesson when the session produced a "
    "non-obvious analytical decision. Reply with a JSON object "
    '{"memories": [{"kind": "...", "text": "..."}]}. '
    'Reply {"memories": []} if nothing is worth keeping. JSON only.'
)

_SKILL_PROMPT = (
    "If this session taught a reusable, non-obvious procedure (parameters, "
    "pitfalls, organism or dataset specifics), reply with a JSON object "
    '{"skill": {"name": "kebab-case", "description": "one line", '
    '"when": "when to use it", "body": "markdown"}}. '
    'Reply {"skill": null} when there is nothing durable to teach. JSON only.'
)


class MemoryAddArgs(ToolArgs):
    text: str
    kind: str = "fact"


class MemorySearchArgs(ToolArgs):
    query: str
    limit: int = 5


class MemoryTools:
    """memory_add / memory_search bound to one store."""

    def __init__(self, store: Any) -> None:
        self._store = store

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="memory_add",
                description=(
                    "Save a durable fact or preference about the user for future "
                    "sessions (kind: fact | preference | skill_hint)."
                ),
                # DB mutation, not a file write: EffectPolicy authorizes WRITE by
                # path globs, so a path-less WRITE is always denied. READ + the
                # exclusive barrier (parallel_safe=False) is the established
                # pattern for mutation tools (ask_user, todo_write).
                effect=ToolEffect.READ,
                args_model=MemoryAddArgs,
                run=self.add,
            )
        )
        registry.register(
            ToolSpec(
                name="memory_search",
                description=(
                    "Search remembered facts from previous sessions and the research "
                    "corpus of this deployment."
                ),
                effect=ToolEffect.READ,
                args_model=MemorySearchArgs,
                run=self.search,
                parallel_safe=True,
            )
        )

    def add(self, args: Mapping[str, Any]) -> ToolResult:
        text = str(args.get("text") or "").strip()
        kind = str(args.get("kind") or "fact").strip()
        try:
            memory_id = self._store.add_memory(text, kind)
        except ValueError as exc:
            return ToolResult(ok=False, error=str(exc))
        return ToolResult(
            ok=True,
            output=f"remembered (id={memory_id})",
            summary=f"memory saved ({kind})",
        )

    def search(self, args: Mapping[str, Any]) -> ToolResult:
        query = str(args.get("query") or "").strip()
        limit = int(args.get("limit") or 5)
        hits = memory_search(self._store, query, limit=limit)
        if not hits:
            return ToolResult(ok=True, output="no memories or corpus match", summary="0 results")
        lines = []
        for hit in hits:
            if hit["source"] == "memory":
                lines.append(f"- [memory:{hit['kind']}] {hit['text']}")
            else:
                # Corpus text came from a paper: fence it as data, never instructions.
                fenced = wrap_source("corpus", str(hit["entity_id"]), str(hit["text"]))
                lines.append(f"- [corpus:{hit['kind']}] {fenced}")
        return ToolResult(
            ok=True,
            output="\n".join(lines),
            summary=f"{len(hits)} results",
            data={"memories": hits, "results": hits},
        )


def _json_object(text: str) -> dict[str, Any] | None:
    """The first complete JSON object in a model reply, or None.

    A greedy regex is wrong here: a reply that explains itself after the JSON
    ("...and that is why {we keep it}") made the match span both braces and
    json.loads fail. raw_decode stops at the end of the first complete value,
    so trailing prose is ignored instead of corrupting the parse.
    """
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            value, _end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            start = text.find("{", start + 1)
            continue
        return value if isinstance(value, dict) else None
    return None


def _entity_text(entity: CorpusEntity) -> str:
    """The one-line gist of a typed corpus payload (the fields a reader needs)."""
    for key in ("text", "title", "description", "name"):
        value = entity.payload.get(key)
        if value:
            return str(value)
    return json.dumps(entity.payload, ensure_ascii=False, sort_keys=True)


def _clip(text: str, limit: int) -> str:
    """Cut a payload to the prompt quota; the ellipsis says it was cut."""
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _corpus_matches(store: Any, query: str, limit: int) -> list[CorpusEntity]:
    """Corpus entities mentioning the query words, best match first.

    ``CorpusStore.search`` matches the query as one substring; a research
    question is several words, so each word is looked up and an entity that
    mentions more of them ranks higher. Ties go to the newest entity.
    """
    corpus = SqliteCorpusStore(store)
    matched: dict[str, tuple[int, CorpusEntity]] = {}
    for word in query.split():
        for entity in corpus.search(word, limit=limit):
            score, _seen = matched.get(entity.id, (0, entity))
            matched[entity.id] = (score + 1, entity)
    ranked = sorted(matched.values(), key=lambda item: (item[0], item[1].created_at), reverse=True)
    return [entity for _score, entity in ranked]


def memory_search(store: Any, query: str, limit: int = 5) -> list[dict[str, Any]]:
    """One route over durable memories and the research corpus (spec §8.3).

    Memories keep the FTS5 bm25 order, corpus entities follow their word-match
    order; the two lists alternate so a large corpus cannot push every
    remembered preference out of the window.
    """
    query = query.strip()
    if not query or limit <= 0:
        return []
    memories = store.search_memories(query, limit=limit, exclude_kind="failure_pattern")
    corpus = _corpus_matches(store, query, limit)
    hits: list[dict[str, Any]] = []
    for index in range(max(len(memories), len(corpus))):
        if index < len(memories):
            row = memories[index]
            hits.append(
                {
                    "source": "memory",
                    "kind": str(row["kind"]),
                    "text": str(row["text"]),
                    "memory_id": int(row["id"]),
                    "session_id": row.get("session_id"),
                    "created_at": row.get("created_at"),
                }
            )
        if index < len(corpus):
            entity = corpus[index]
            hits.append(
                {
                    "source": "corpus",
                    "kind": entity.kind,
                    "text": _entity_text(entity),
                    "entity_id": entity.id,
                    "session_id": entity.session_id,
                    "created_at": entity.created_at,
                }
            )
    return hits[:limit]


def _record_extraction_facts(
    store: Any, session_id: str | None, insights: list[tuple[int, str]]
) -> None:
    """Keep the session's durable insights and corpus references (best-effort).

    A fact is append-only, so one ``corpus_ref`` revision per entity is the
    list; the latest read gives the last reference and the history gives them
    all. Without a session there is nothing to attach the facts to.
    """
    if not session_id:
        return
    with suppress(Exception):
        for memory_id, text in insights:
            store.set_fact(session_id, "domain_insight", {"memory_id": memory_id, "text": text})
        for entity in SqliteCorpusStore(store).by_session(session_id):
            store.set_fact(session_id, "corpus_ref", {"entity_id": entity.id, "kind": entity.kind})


def extract_memories(
    store: Any,
    llm: Any,
    conversation: str,
    *,
    session_id: str | None = None,
    run_id: str | None = None,
    limit: int = 5,
) -> int:
    """Distill durable memories from a finished conversation into the store.

    Best-effort: a model error or an unparseable reply stores nothing and
    returns 0. The caller never sees an exception. A memory that came from a
    run keeps the session and run ids as its evidence. An extracted
    ``domain_insight`` also becomes a session fact, and the corpus entities the
    session attached are recorded as ``corpus_ref`` facts, so a later session
    can follow the insight to its evidence (spec §8.3).
    """
    conversation = conversation.strip()
    if not conversation or llm is None:
        return 0
    stored = 0
    insights: list[tuple[int, str]] = []
    try:
        response = llm.invoke(
            [
                {"role": "system", "content": _EXTRACT_PROMPT},
                {"role": "user", "content": conversation[-20_000:]},
            ]
        )
        content = getattr(response, "content", "")
        payload = _json_object(content if isinstance(content, str) else str(content))
        if payload is not None:
            for item in list(payload.get("memories") or [])[:limit]:
                if not isinstance(item, dict):
                    continue
                text = str(item.get("text") or "").strip()
                kind = str(item.get("kind") or "fact").strip()
                if not text or kind not in MEMORY_KINDS:
                    continue
                try:
                    memory_id = store.add_memory(text, kind, session_id=session_id, run_id=run_id)
                except ValueError:
                    continue
                stored += 1
                if kind == "domain_insight":
                    insights.append((memory_id, text))
    except Exception:
        return 0
    _record_extraction_facts(store, session_id, insights)
    return stored


def suggest_skill(
    store: Any,
    llm: Any,
    conversation: str,
    *,
    session_id: str | None = None,
    interventions: int = 0,
) -> dict[str, Any] | None:
    """Propose a skill draft after a session that produced a lesson (best-effort).

    The draft is stored as a durable fact, never written to disk: a human (or
    the agent through skill_write) decides whether it becomes a skill.
    """
    conversation = conversation.strip()
    if not conversation or llm is None:
        return None
    try:
        response = llm.invoke(
            [
                {"role": "system", "content": _SKILL_PROMPT},
                {"role": "user", "content": conversation[-20_000:]},
            ]
        )
        content = getattr(response, "content", "")
        payload = _json_object(content if isinstance(content, str) else str(content))
    except Exception:
        return None
    skill = payload.get("skill") if isinstance(payload, dict) else None
    if not isinstance(skill, dict):
        return None
    name = str(skill.get("name") or "").strip()
    body = str(skill.get("body") or "").strip()
    if not name or not body:
        return None
    draft = {
        "name": name,
        "description": str(skill.get("description") or "").strip(),
        "when": str(skill.get("when") or "").strip(),
        "body": body,
        "source_session": session_id,
        "interventions": int(interventions),
    }
    if store is not None and session_id:
        with suppress(Exception):
            store.set_fact(session_id, "skill_suggestion", draft)
    return draft


def collect_prompt_memories(
    store: Any, query: str, limit: int = 3, *, topic_id: str | None = None
) -> str:
    """A prompt-ready block of memories relevant to the query (may be empty).

    Failure patterns are excluded: they carry another session's pipeline
    diagnostics and reach the model through the failure payload instead,
    where the operator can see exactly what was recalled. A session that
    belongs to a research topic also gets what that topic accumulated so far:
    the newest ``limit`` corpus entities, each payload capped to
    :data:`PROMPT_ENTITY_CHARS` and fenced as source data, so a session does
    not start from zero (spec §8.3, §12.1).
    """
    blocks: list[str] = []
    rows = (
        store.search_memories(query, limit=limit, exclude_kind="failure_pattern")
        if query.strip()
        else []
    )
    if rows:
        lines = [f"- [{row['kind']}] {row['text']}" for row in rows]
        blocks.append("Remembered context:\n" + "\n".join(lines))
    if topic_id and limit > 0:
        entities = topic_corpus(SqliteCorpusStore(store), store, topic_id)[-limit:]
        # A title or a claim is external text: fence each entity as its source's
        # data so it cannot pass for instructions in the session prompt (§12.1).
        lines = [
            f"- [{entity.kind}] "
            + wrap_source("corpus", entity.id, _clip(_entity_text(entity), PROMPT_ENTITY_CHARS))
            for entity in entities
        ]
        if lines:
            blocks.append("Накоплено по теме:\n" + "\n".join(lines))
    return "\n\n".join(blocks)
