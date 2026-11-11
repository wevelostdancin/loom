"""Deterministic provider-view compaction (Hermes pattern, ported as a design).

The durable transcript is the source of truth. Compaction never rewrites a
row: it appends one marker row and derives a smaller provider view from the
transcript. The marker records the covered seq range, so a restart rebuilds the
same view from durable data.

The view keeps the system prompt and the task (head), prunes long tool results,
and keeps a recent tail verbatim. The middle is replaced by a summary carried
in its own synthetic user turn, placed where the covered range was: the system
prompt stays byte-identical so a provider prefix cache survives the compaction,
and the turn is folded into a neighbouring user turn when one is adjacent, so
role alternation stays valid. A failed summary call falls back to a
deterministic digest.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from loom.agent.output import PINNED_TOOLS, json_preview, text_preview
from loom.agent.transcript import ASSISTANT, TOOL, USER, TranscriptEntry

__all__ = [
    "COMPACTION_PREFIX",
    "SUMMARY_PREFIX",
    "CompactionMarker",
    "compact",
    "compaction_trigger",
    "deterministic_summary",
    "estimate_tokens",
    "parse_marker",
    "provider_view",
    "render_entries",
]

#: Prefix of the durable marker row. The JSON header carries the covered seqs.
COMPACTION_PREFIX = "[[compaction]] "
#: Prefix of the synthetic user turn that carries the summary into the view.
#: Deliberately distinct from COMPACTION_PREFIX: parse_marker must never mistake
#: a summary turn for a marker row.
SUMMARY_PREFIX = "[[compaction-summary]] "
#: Characters per token for Latin text. The cost accounting in loom.llm.cost
#: still uses a flat chars/4, so the two estimates disagree on non-Latin text:
#: compaction is the conservative one (it fires earlier, never later).
CHARS_PER_TOKEN = 4
#: Characters per token for non-Latin text. Cyrillic and CJK tokenize far denser
#: than English, so a flat /4 under-counts the prompt by roughly 2x: compaction
#: then fires only after the window is already full.
CHARS_PER_TOKEN_NON_LATIN = 2
#: Messages kept verbatim at the start of the view (system prompt + task + the
#: first assistant turn).
HEAD_MESSAGES = 3
#: Recent messages never summarised by compaction (Hermes protected tail).
PROTECT_LAST_N = 20
#: The trigger never exceeds this share of the effective context window.
TRIGGER_CAP = 0.85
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


#: The trailing line a budgeted observation carries: where the full output is.
_REFERENCE_SUFFIX = re.compile(r"\n\[full output: [^\]\n]+\]$")


def _tool_names(entries: Sequence[TranscriptEntry]) -> dict[str, str]:
    """call id -> tool name, from the assistant turns that declared the calls."""
    names: dict[str, str] = {}
    for entry in entries:
        for call in entry.tool_calls:
            call_id = call.get("id")
            name = call.get("name")
            if isinstance(call_id, str) and isinstance(name, str):
                names[call_id] = name
    return names


def _split_json_body(content: str) -> tuple[str, dict[str, Any] | list[Any], str] | None:
    """Split tool content into (prefix, JSON object/array, trailing reference).

    A budgeted observation reads "tool: {valid JSON preview}\n[full output:
    path]"; a legacy row may hold the raw JSON dump. Returns None when no JSON
    body spans the whole content between its prefix and its reference line.
    """
    suffix = ""
    head = content
    match = _REFERENCE_SUFFIX.search(content)
    if match is not None:
        suffix = match.group(0)
        head = content[: match.start()]
    start = next((index for index, char in enumerate(head) if char in "{["), None)
    if start is None:
        return None
    try:
        value = json.loads(head[start:])
    except ValueError:
        return None
    if not isinstance(value, (dict, list)):
        return None
    return head[:start], value, suffix


def _prune(entry: TranscriptEntry, limit: int) -> TranscriptEntry:
    """Shorten one tool result in the derived view (the row stays intact).

    The cut lands on a valid boundary, never inside a value: a JSON body (a
    budgeted preview or a legacy dump) becomes a valid JSON preview with a
    marker, and plain text loses whole lines. The durable transcript keeps
    every original row, so the marker only reports what this view is missing.
    """
    if limit <= 0 or entry.role != TOOL or len(entry.content) <= limit:
        return entry
    split = _split_json_body(entry.content)
    if split is not None:
        prefix, value, suffix = split
        preview = json_preview(
            value,
            max(0, limit - len(prefix) - len(suffix)),
            marker=lambda dropped: {
                "chars": len(entry.content),
                "dropped": dropped,
                "note": "pruned in the provider view; the durable transcript holds the full text",
            },
        )
        if preview is not None:
            return replace(entry, content=f"{prefix}{preview}{suffix}")
    return replace(
        entry,
        content=text_preview(
            entry.content,
            limit,
            note=lambda dropped: f"\n... [{dropped} chars pruned in the provider view]",
        ),
    )


def _insert_summary(
    view: list[TranscriptEntry], summary: str, *, after_seq: int
) -> list[TranscriptEntry]:
    """Carry the summary as its own user turn instead of rewriting the system prompt.

    The summary is deliberately NOT merged into the system message. A provider
    matches its prefix cache from the first byte of the request, so mutating the
    system prompt invalidated the whole cache on every compaction: the next call
    paid full price for the entire prefix. Here the system prompt and the
    protected head stay byte-identical, the new cache prefix simply ends at the
    synthetic turn, and the next compaction starts from there.

    The synthetic turn reuses the covered range last seq, so a later
    compaction still records a truthful covered range. It never enters the
    durable transcript: every read derives it from the marker row, which is
    why a restart rebuilds exactly the same view.
    """
    entry = TranscriptEntry(role=USER, content=f"{SUMMARY_PREFIX}{summary.strip()}", seq=after_seq)
    index = len(view)
    for position, item in enumerate(view):
        if item.seq > after_seq:
            index = position
            break
    # Role alternation is preserved in BOTH directions: two user turns in a
    # row are not a history every provider accepts.
    #
    # A following user turn is preferred: folding the summary there leaves the
    # whole head (system prompt + task + first answer) byte-identical, which is
    # exactly what the prefix cache needs. Only when the tail starts with an
    # assistant turn does the summary have to join the user turn before the
    # cut, and that turn then changes (the system prompt still does not).
    previous = view[index - 1] if index > 0 else None
    following = view[index] if index < len(view) else None
    if following is not None and following.role == USER:
        merged = replace(following, content=f"{entry.content}\n\n{following.content}")
        return [*view[:index], merged, *view[index + 1 :]]
    if previous is not None and previous.role == USER:
        merged = replace(previous, content=f"{previous.content}\n\n{entry.content}")
        return [*view[: index - 1], merged, *view[index:]]
    return [*view[:index], entry, *view[index:]]


def provider_view(
    entries: Sequence[TranscriptEntry], *, prune_chars: int = 2_000
) -> list[TranscriptEntry]:
    """The messages a provider should see, derived from the durable transcript.

    Covered ranges are dropped, marker rows never become turns, and long tool
    results are pruned. The latest summary is carried as a synthetic user turn
    at the position of the range it replaced; the system prompt is never edited.
    """
    markers = _markers(entries)
    covered = [(marker.from_seq, marker.to_seq) for marker in markers]
    latest = markers[-1] if markers else None
    tool_names = _tool_names(entries)
    view: list[TranscriptEntry] = []
    for entry in entries:
        if parse_marker(entry) is not None:
            continue
        if any(start <= entry.seq <= end for start, end in covered):
            continue
        # The model asked for this content explicitly (read_file, a spill
        # artifact): pruning it would hide the full output it went to read, so
        # the escape hatch out of a budgeted result stays open.
        if entry.role == TOOL and tool_names.get(entry.tool_call_id or "") in PINNED_TOOLS:
            view.append(entry)
            continue
        view.append(_prune(entry, prune_chars))
    if latest is not None and latest.summary.strip():
        view = _insert_summary(view, latest.summary, after_seq=latest.to_seq)
    return view


def _text_tokens(text: str) -> float:
    """Rough token count that does not under-count non-Latin scripts.

    A flat chars/4 assumes English-like BPE. Cyrillic and CJK sit closer to
    two characters per token, so the non-ASCII share is priced at the denser
    rate instead of being folded into the Latin estimate.
    """
    if not text:
        return 0.0
    non_ascii = sum(1 for char in text if ord(char) > 127)
    latin = len(text) - non_ascii
    return latin / CHARS_PER_TOKEN + non_ascii / CHARS_PER_TOKEN_NON_LATIN


def estimate_tokens(entries: Sequence[TranscriptEntry]) -> int:
    """Rough token estimate: characters / 4 for Latin, / 2 for the rest."""
    total = 0.0
    for entry in entries:
        total += _text_tokens(entry.content)
        for call in entry.tool_calls:
            total += _text_tokens(json.dumps(call, ensure_ascii=False, default=str))
    return max(1, int(total))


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


def compaction_trigger(
    context_tokens: int | None,
    max_output_tokens: int,
    threshold_percent: float = 0.5,
    minimum: int = 8_000,
) -> int | None:
    """The prompt estimate that should trigger compaction (Hermes rule).

    effective_window = context_tokens - max_output_tokens; the trigger is
    max(window * threshold_percent, minimum) but never more than 85% of the
    window, so the answer always leaves room for the model's own output. An
    unknown context (None or non-positive) returns None: the caller keeps its
    configured compact_tokens unchanged.
    """
    if context_tokens is None or context_tokens <= 0:
        return None
    window = context_tokens - max(0, max_output_tokens)
    if window <= 0:
        return None
    cap = int(window * TRIGGER_CAP)
    return min(max(int(window * threshold_percent), minimum), cap)


def _window(
    entries: Sequence[TranscriptEntry],
    *,
    max_tokens: int,
    tail_tokens: int,
    head_messages: int,
    protect_last_n: int,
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
    # A previous summary turn is the only copy of everything the earlier
    # marker covered: the next summary must start at it. Starting after it
    # dropped that text while the marker still claimed to cover the range,
    # which made the second summary quietly lossy.
    for position, item in enumerate(view):
        if item.content.startswith(SUMMARY_PREFIX):
            start = min(start, position)
            break
    if start <= 0 or start >= len(view):
        return None
    end = len(view)
    # Hermes protected tail: the last N messages are never summarised. It
    # applies only when a middle remains; a transcript too short for that
    # keeps the token-budget tail, so a small session can still compact.
    if protect_last_n > 0 and len(view) - protect_last_n > start:
        end = len(view) - protect_last_n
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
    # The tail must start at a complete turn, never on a tool answer. end can
    # still be len(view) when the tail budget is zero (config allows it), so
    # the guard bounds it before the index is read.
    end = min(end, len(view) - 1)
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
    protect_last_n: int = PROTECT_LAST_N,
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
        protect_last_n=protect_last_n,
        prune_chars=prune_chars,
    )
    if selected is None:
        return None
    view, start, end = selected
    if any(entry.seq <= 0 for entry in view):
        # A transcript without durable seqs cannot record a covered range.
        return None
    # Only the replaced middle is summarised: the protected head and tail
    # never enter the summary text either.
    text = render_entries(view[start:end])
    summary = ""
    if summarizer is not None:
        try:
            summary = summarizer(text)
        except Exception:  # a failed summary must never fail the session
            summary = ""
    if not summary.strip():
        summary = deterministic_summary(view[start:end])
    summary = summary.strip()[:SUMMARY_CHARS]
    markers = _markers(entries)
    from_seq = min([marker.from_seq for marker in markers] + [view[start].seq])
    to_seq = view[end - 1].seq
    header = json.dumps({"from_seq": from_seq, "to_seq": to_seq}, sort_keys=True)
    return TranscriptEntry(role=USER, content=f"{COMPACTION_PREFIX}{header}\n{summary}")
