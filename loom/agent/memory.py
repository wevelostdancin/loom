"""Agent memory: durable cross-session facts, extracted at session end (spec §1.3).

The pattern follows Hermes' memory_manager: the session end is the extraction
point (an aux model distills 0-5 durable facts), the next sessions search the
store and inject the relevant ones into the prompt. Everything is best-effort:
a missing model or a parse failure never breaks the session.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec

__all__ = [
    "MEMORY_KINDS",
    "MemoryTools",
    "collect_prompt_memories",
    "extract_memories",
]

MEMORY_KINDS = ("fact", "preference", "skill_hint")

_EXTRACT_PROMPT = (
    "Extract 0-5 durable facts or preferences about the USER (not the task) "
    "from this conversation that are worth remembering across sessions: who "
    "they are, how they work, stable preferences. Reply with a JSON object "
    '{"memories": [{"kind": "fact|preference|skill_hint", "text": "..."}]}. '
    'Reply {"memories": []} if nothing is worth keeping. JSON only.'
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
        rows = self._store.search_memories(query, limit=limit)
        if not rows:
            return ToolResult(ok=True, output="no memories match", summary="0 memories")
        lines = [f"- [{row['kind']}] {row['text']}" for row in rows]
        return ToolResult(
            ok=True,
            output="\n".join(lines),
            summary=f"{len(rows)} memories",
            data={"memories": rows},
        )


def _json_object(text: str) -> dict[str, Any] | None:
    """The first JSON object in a model reply, or None (lenient parse)."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match is None:
        return None
    try:
        payload = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def extract_memories(store: Any, llm: Any, conversation: str, *, limit: int = 5) -> int:
    """Distill durable memories from a finished conversation into the store.

    Best-effort: a model error or an unparseable reply stores nothing and
    returns 0. The caller never sees an exception.
    """
    conversation = conversation.strip()
    if not conversation or llm is None:
        return 0
    try:
        response = llm.invoke(
            [
                {"role": "system", "content": _EXTRACT_PROMPT},
                {"role": "user", "content": conversation[-20_000:]},
            ]
        )
        content = getattr(response, "content", "")
        payload = _json_object(content if isinstance(content, str) else str(content))
        if payload is None:
            return 0
        stored = 0
        for item in list(payload.get("memories") or [])[:limit]:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            kind = str(item.get("kind") or "fact").strip()
            if not text or kind not in MEMORY_KINDS:
                continue
            try:
                store.add_memory(text, kind)
                stored += 1
            except ValueError:
                continue
        return stored
    except Exception:
        return 0


def collect_prompt_memories(store: Any, query: str, limit: int = 3) -> str:
    """A prompt-ready block of memories relevant to the query (may be empty)."""
    rows = store.search_memories(query, limit=limit) if query.strip() else []
    if not rows:
        return ""
    lines = [f"- [{row['kind']}] {row['text']}" for row in rows]
    return "Remembered about the user:\n" + "\n".join(lines)
