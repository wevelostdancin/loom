"""Deterministic provider-view compaction (Hermes pattern, ported as a design).

The durable transcript is the source of truth. Compaction never rewrites a
row: it appends one marker row and derives a smaller provider view from the
transcript. The marker records the covered seq range, so a restart rebuilds the
same view from durable data.

The view keeps the system prompt and the task (head), prunes long tool results,
and keeps a recent tail verbatim. The middle is replaced by a summary merged
into the system prompt, so no extra provider turn is added and role alternation
stays valid. A failed summary call falls back to a deterministic digest.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

from loom.agent.transcript import ASSISTANT, SYSTEM, TOOL, USER, TranscriptEntry

__all__ = [
    "COMPACTION_PREFIX",
    "CompactionMarker",
    "compact",
    "deterministic_summary",
    "estimate_tokens",
    "parse_marker",
    "provider_view",
    "render_entries",
]

#: Prefix of the durable marker row. The JSON header carries the covered seqs.
COMPACTION_PREFIX = "[[compaction]] "
#: Characters per token, the same rough estimate the budget uses.
CHARS_PER_TOKEN = 4
#: Messages kept verbatim at the start of the view (system prompt + task).
HEAD_MESSAGES = 2
#: A marker summary is clipped to this many characters before it is persisted.
SUMMARY_CHARS = 6_000


@dataclass(frozen=True)
class CompactionMarker:
    """The durable record of one compaction: which rows it replaced."""

    from_seq: int
    to_seq: int
    summary: str


def parse_marker(entry: TranscriptEntry) -> CompactionMarker | None:
    """Parse a marker row, or None when the entry is not a valid marker."""
    if not entry.content.startswith(COMPACTION_PREFIX):
        return None
    header, separator, summary = entry.content[len(COMPACTION_PREFIX) :].partition("\n")
    if not separator:
        return None
    try:
        data = json.loads(header)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    from_seq = data.get("from_seq")
    to_seq = data.get("to_seq")
    if not isinstance(from_seq, int) or not isinstance(to_seq, int):
        return None
    if isinstance(from_seq, bool) or isinstance(to_seq, bool):
        return None
    if from_seq <= 0 or to_seq < from_seq:
        return None
    return CompactionMarker(from_seq=from_seq, to_seq=to_seq, summary=summary)


def _markers(entries: Sequence[TranscriptEntry]) -> list[CompactionMarker]:
    return [marker for entry in entries if (marker := parse_marker(entry)) is not None]


def _prune(entry: TranscriptEntry, limit: int) -> TranscriptEntry:
    """Shorten one tool result in the derived view (the row stays intact)."""
    if limit <= 0 or entry.role != TOOL or len(entry.content) <= limit:
        return entry
    head = entry.content[: limit * 2 // 3]
    tail = entry.content[-(limit // 3) :] if limit >= 3 else ""
    removed = len(entry.content) - len(head) - len(tail)
    return replace(entry, content=f"{head}\n... [{removed} chars pruned] ...\n{tail}")


def _merge_summary(view: list[TranscriptEntry], summary: str) -> list[TranscriptEntry]:
    """Put the summary into the system prompt instead of adding a provider turn."""
    block = "\n\n## Compressed earlier history\n" + summary.strip()
    for index, entry in enumerate(view):
        if entry.role == SYSTEM:
            return [
                *view[:index],
                replace(entry, content=entry.content + block),
                *view[index + 1 :],
            ]
    return [TranscriptEntry(role=SYSTEM, content=summary.strip()), *view]


def provider_view(
    entries: Sequence[TranscriptEntry], *, prune_chars: int = 2_000
) -> list[TranscriptEntry]:
    """The messages a provider should see, derived from the durable transcript.

    Covered ranges are dropped, marker rows never become turns, and long tool
    results are pruned. The latest summary is merged into the system prompt.
    """
    markers = _markers(entries)
    covered = [(marker.from_seq, marker.to_seq) for marker in markers]
    latest = markers[-1] if markers else None
    view: list[TranscriptEntry] = []
    for entry in entries:
        if parse_marker(entry) is not None:
            continue
        if any(start <= entry.seq <= end for start, end in covered):
            continue
        view.append(_prune(entry, prune_chars))
    if latest is not None and latest.summary.strip():
        view = _merge_summary(view, latest.summary)
    return view


def estimate_tokens(entries: Sequence[TranscriptEntry]) -> int:
    """Rough token estimate: characters / 4, tool calls included."""
    total = 0
    for entry in entries:
        total += len(entry.content)
        for call in entry.tool_calls:
            total += len(json.dumps(call, ensure_ascii=False, default=str))
    return max(1, total // CHARS_PER_TOKEN)


def render_entries(entries: Sequence[TranscriptEntry]) -> str:
    """Deterministic plain-text rendering for the summarizer and the fallback."""
    lines: list[str] = []
    for entry in entries:
        if entry.role == ASSISTANT and entry.tool_calls:
            calls = ", ".join(
                f"{call.get('name')}({json.dumps(call.get('args'), ensure_ascii=False, default=str)[:200]})"
                for call in entry.tool_calls
            )
            lines.append(f"assistant -> {calls}")
        elif entry.role == TOOL:
            lines.append(f"tool[{entry.tool_call_id}]: {entry.content[:500]}")
        else:
            lines.append(f"{entry.role}: {entry.content[:800]}")
    return "\n".join(lines)


def deterministic_summary(entries: Sequence[TranscriptEntry]) -> str:
    """Content-free fallback when the summary model is unavailable."""
    body = render_entries(entries)[:SUMMARY_CHARS]
    return (
        "Deterministic summary (the summary model was unavailable). "
        "The durable transcript still holds every original message.\n" + body
    )


def _window(
    entries: Sequence[TranscriptEntry],
    *,
    max_tokens: int,
    tail_tokens: int,
    head_messages: int,
    prune_chars: int,
) -> tuple[list[TranscriptEntry], int, int] | None:
    """Choose the middle range to replace, or None when compaction is unsafe."""
    view = provider_view(entries, prune_chars=prune_chars)
    if estimate_tokens(view) <= max_tokens:
        return None
    start = min(max(1, head_messages), len(view))
    # Never start the replaced range on a tool answer: its assistant call
    # would stay in the head and the provider history would be invalid.
    while start > 0 and start < len(view) and view[start].role == TOOL:
        start -= 1
    if start <= 0 or start >= len(view):
        return None
    end = len(view)
    budget = tail_tokens
    if end > start and budget > 0:
        # Always protect the most recent message; then add earlier ones while
        # the tail budget allows. A huge entry just before the tail stays in
        # the compacted middle instead of swallowing the whole window.
        budget -= estimate_tokens([view[end - 1]])
        end -= 1
        while end > start:
            cost = estimate_tokens([view[end - 1]])
            if budget - cost < 0:
                break
            budget -= cost
            end -= 1
    # The tail must start at a complete turn, never on a tool answer.
    while end > start and view[end].role == TOOL:
        end -= 1
    if end <= start or view[end].role not in (USER, ASSISTANT):
        return None
    return view, start, end


def compact(
    entries: Sequence[TranscriptEntry],
    *,
    summarizer: Callable[[str], str] | None = None,
    max_tokens: int = 48_000,
    tail_tokens: int = 8_000,
    head_messages: int = HEAD_MESSAGES,
    prune_chars: int = 2_000,
) -> TranscriptEntry | None:
    """Return a marker row to append, or None when no safe window exists.

    The transcript is not mutated. The caller persists the returned row through
    the same sink as every other provider-visible message.
    """
    selected = _window(
        entries,
        max_tokens=max_tokens,
        tail_tokens=tail_tokens,
        head_messages=head_messages,
        prune_chars=prune_chars,
    )
    if selected is None:
        return None
    view, start, end = selected
    if any(entry.seq <= 0 for entry in view):
        # A transcript without durable seqs cannot record a covered range.
        return None
    text = render_entries(view[:end])
    summary = ""
    if summarizer is not None:
        try:
            summary = summarizer(text)
        except Exception:  # a failed summary must never fail the session
            summary = ""
    if not summary.strip():
        summary = deterministic_summary(view[:end])
    summary = summary.strip()[:SUMMARY_CHARS]
    markers = _markers(entries)
    from_seq = min([marker.from_seq for marker in markers] + [view[start].seq])
    to_seq = view[end - 1].seq
    header = json.dumps({"from_seq": from_seq, "to_seq": to_seq}, sort_keys=True)
    return TranscriptEntry(role=USER, content=f"{COMPACTION_PREFIX}{header}\n{summary}")
