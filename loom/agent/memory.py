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
from loom.agent.tools.fence import wrap_source

__all__ = [
    "MEMORY_KINDS",
    "MemoryTools",
    "collect_prompt_memories",
    "extract_memories",
    "memory_search",
    "suggest_skill",
]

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
                # B24: a durable memory outlives the session, so persisting one
                # is a gated write, not a free READ. EffectPolicy has no path to
                # check here and routes a path-less WRITE to operator approval;
                # an operator grant reuses the same seam. Subagents are blocked
                # by NEVER_DELEGATED, and parallel_safe=False keeps the barrier.
                effect=ToolEffect.WRITE,
                args_model=MemoryAddArgs,
                run=self.add,
            )
        )
        registry.register(
            ToolSpec(
                name="memory_search",
                description="Search remembered facts from previous sessions.",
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
            return ToolResult(ok=True, output="no memories match", summary="0 results")
        lines = [f"- [memory:{hit['kind']}] {hit['text']}" for hit in hits]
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


def memory_search(store: Any, query: str, limit: int = 5) -> list[dict[str, Any]]:
    """Durable memories matching the query, in the FTS5 bm25 order."""
    query = query.strip()
    if not query or limit <= 0:
        return []
    memories = store.search_memories(query, limit=limit, exclude_kind="failure_pattern")
    return [
        {
            "source": "memory",
            "kind": str(row["kind"]),
            "text": str(row["text"]),
            "memory_id": int(row["id"]),
            "session_id": row.get("session_id"),
            "created_at": row.get("created_at"),
        }
        for row in memories
    ]


def _record_extraction_facts(
    store: Any, session_id: str | None, insights: list[tuple[int, str]]
) -> None:
    """Keep the session's durable insights as session facts (best-effort).

    Without a session there is nothing to attach the facts to.
    """
    if not session_id:
        return
    with suppress(Exception):
        for memory_id, text in insights:
            store.set_fact(session_id, "domain_insight", {"memory_id": memory_id, "text": text})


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
    ``domain_insight`` also becomes a session fact.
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


def collect_prompt_memories(store: Any, query: str, limit: int = 3) -> str:
    """A prompt-ready block of memories relevant to the query (may be empty).

    Failure patterns are excluded: they carry another session's pipeline
    diagnostics and reach the model through the failure payload instead,
    where the operator can see exactly what was recalled.

    Each recalled row is fenced as source data (B24): a durable memory is
    untrusted text, so an instruction stored in one session cannot become an
    instruction in a later session's task prompt.
    """
    rows = (
        store.search_memories(query, limit=limit, exclude_kind="failure_pattern")
        if query.strip()
        else []
    )
    if not rows:
        return ""
    lines = [
        wrap_source("memory", str(row["id"]), f"[{row['kind']}] {row['text']}") for row in rows
    ]
    return "Remembered context:\n" + "\n".join(lines)
