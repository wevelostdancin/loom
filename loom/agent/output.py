# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
"""Per-tool output budgets: preview in the prompt, full text on disk.

A tool result can be megabytes (a grep over a genome, a run log). The model
needs the facts, not the dump: a bounded preview travels in the transcript and
the full text is written to an artifact the model can read explicitly. This is
the Hermes tool-result budget pattern, kept dependency-free.

The invariant: the spilled artifact holds the tool output byte for byte, and
truncation exists only in the provider view. That view must stay usable, so a
JSON result becomes a valid JSON preview (whole elements/keys dropped, never a
cut mid-string) with a "_truncated" marker, plain text is cut on a line
boundary, and both name the artifact the model reads with read_file.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from loom.agent.tools.base import ToolResult
from loom.agent.tools.sources.base import SOURCE_CLOSE

__all__ = [
    "CHARS_PER_TOKEN",
    "DEFAULT_TOOL_OUTPUT_CHARS",
    "DEFAULT_TURN_CHARS",
    "MIN_RESULT_CHARS",
    "MIN_TURN_CHARS",
    "PINNED_TOOLS",
    "TOOL_OUTPUT_CHARS",
    "TRUNCATION_KEY",
    "apply_output_budget",
    "budget_for_context_window",
    "json_preview",
    "output_reference",
    "spill_dir",
    "text_preview",
]

#: Per-tool preview limits (characters). A tool absent here uses the default.
TOOL_OUTPUT_CHARS: dict[str, int] = {
    "grep": 12_000,
    "list_dir": 8_000,
    "glob": 8_000,
    "run_plan": 8_000,
    "read_run": 8_000,
}
DEFAULT_TOOL_OUTPUT_CHARS = 12_000

#: Tools the model asked for explicitly: their output is never truncated.
PINNED_TOOLS: set[str] = {"read_file"}

#: Rough characters per token, the same estimate compaction uses.
CHARS_PER_TOKEN = 4

#: Hermes floors: even a tiny window leaves a usable result and a usable turn.
MIN_RESULT_CHARS = 8_000
MIN_TURN_CHARS = 16_000

#: Default per-turn cap (the per-result cap is config.agent_tool_result_chars).
DEFAULT_TURN_CHARS = 24_000

#: The key of a JSON preview that reports what was dropped and where the rest
#: is. An object gains it as a key; a list gains it as its last item.
TRUNCATION_KEY = "_truncated"


def spill_dir(workspace: str | Path) -> Path:
    """Where full outputs live inside the session workspace."""
    return Path(workspace) / ".loom" / "observations"


def budget_for_context_window(
    context_length: int | None,
    *,
    result_chars: int = DEFAULT_TOOL_OUTPUT_CHARS,
    turn_chars: int = DEFAULT_TURN_CHARS,
) -> tuple[int, int]:
    """Per-result and per-turn character budgets for a model context window.

    Hermes rule: scale both budgets with the window (CHARS_PER_TOKEN), but keep
    a floor and the configured defaults as caps. An unknown window (None or 0)
    returns the configured caps unchanged, so today's behaviour is preserved.

    Args:
        context_length: Provider context window in tokens; None/0 means unknown.
        result_chars: Per-result default/cap (config.agent_tool_result_chars).
        turn_chars: Per-turn default/cap.

    Returns:
        (per_result_chars, per_turn_chars).
    """
    if not context_length or context_length <= 0:
        return result_chars, turn_chars
    window_chars = context_length * CHARS_PER_TOKEN
    per_result = max(MIN_RESULT_CHARS, min(int(window_chars * 0.15), result_chars))
    per_turn = max(MIN_TURN_CHARS, min(int(window_chars * 0.30), turn_chars))
    return per_result, per_turn


def _full_output_note(reference: str) -> str:
    """Where the untruncated text is, phrased as an instruction to read it."""
    return f"полный вывод: {reference} — читай через read_file"


def _dumps(value: Any) -> str:
    """Compact JSON: the preview keeps as many whole elements as fit."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _largest_fitting(render: Callable[[int], str], total: int, limit: int) -> str | None:
    """The biggest whole-prefix preview that fits in limit characters, or None.

    A binary search over the number of kept elements: every candidate is whole,
    so a JSON preview is never cut mid-string. None means even the bare marker
    is wider than the limit and the caller falls back to a text cut.
    """
    if len(render(0)) > limit:
        return None
    low, high = 0, total
    while low < high:
        middle = (low + high + 1) // 2
        if len(render(middle)) <= limit:
            low = middle
        else:
            high = middle - 1
    return render(low)


def json_preview(
    value: dict[str, Any] | list[Any],
    limit: int,
    *,
    marker: Callable[[int], dict[str, Any]],
) -> str | None:
    """A valid JSON preview that drops whole elements/keys, never characters.

    An object keeps its leading keys and gains the "_truncated" key; a list
    keeps its leading whole items and gains a {"_truncated": marker} item.
    json.loads(preview) always succeeds, so a consumer never sees a half-written
    string: a field/element may be dropped, but the document stays valid.
    marker(dropped) describes what this preview lost; it is the only part a
    caller supplies. None means even the bare marker is wider than limit.
    """
    if isinstance(value, dict):
        items = list(value.items())
        total = len(items)

        def render_object(kept: int) -> str:
            body = dict(items[:kept])
            body[TRUNCATION_KEY] = marker(total - kept)
            return _dumps(body)

        return _largest_fitting(render_object, total, limit)
    if isinstance(value, list):
        total = len(value)

        def render_list(kept: int) -> str:
            return _dumps([*value[:kept], {TRUNCATION_KEY: marker(total - kept)}])

        return _largest_fitting(render_list, total, limit)
    return None


def _as_json(text: str) -> dict[str, Any] | list[Any] | None:
    """The parsed value when the whole text is one JSON object/array, else None."""
    stripped = text.strip()
    if not stripped or stripped[0] not in "{[":
        return None
    try:
        value = json.loads(stripped)
    except ValueError:
        return None
    return value if isinstance(value, (dict, list)) else None


def text_preview(text: str, limit: int, *, note: Callable[[int], str]) -> str:
    """Cut text at the last line boundary that fits, appending note(dropped).

    A line cut keeps the preview readable as data: a half line made the model
    misread the result. note maps the number of dropped characters to the
    marker line (leading newline included) and is budgeted at its widest (every
    character dropped), so the result never exceeds limit. Text with no newline
    in range has no boundary to cut on and falls back to the character limit.
    """
    widest = note(len(text))
    room = max(0, limit - len(widest))
    cut = text.rfind("\n", 0, room)
    if cut <= 0:
        cut = room
    return text[:cut].rstrip() + note(len(text) - cut)


def _fenced_preview(text: str, limit: int, reference: str) -> str | None:
    """Cut fenced external text to limit while keeping both fence markers.

    A read can be larger than the result budget (a full text at MAX_TEXT_CHARS).
    Cutting its tail would drop the close marker and leave the model unable to
    tell where the data ends, so the cut happens inside the fence: the open
    marker and the close marker stay, and the truncation note travels with the
    body as data (§12.1). Returns None for text that is not one fenced block.
    """
    stripped = text.rstrip()
    if not stripped.startswith("[[source:") or not stripped.endswith(SOURCE_CLOSE):
        return None
    first_newline = stripped.find("\n")
    if first_newline == -1:
        return None
    opening = stripped[:first_newline]
    if not opening.endswith("]]"):
        return None
    body = stripped[first_newline + 1 : -len(SOURCE_CLOSE)].rstrip("\n")
    room = limit - len(opening) - len(SOURCE_CLOSE) - 2  # the two line breaks
    # Budget the note at the widest cut it can report, so the preview never
    # exceeds the limit after the real (never longer) number goes in.
    widest = f"\n... [{len(body)} chars truncated — {_full_output_note(reference)}]"
    keep = room - len(widest)
    if keep < 0:
        return None
    note = f"\n... [{len(body) - keep} chars truncated — {_full_output_note(reference)}]"
    return "\n".join((opening, body[:keep].rstrip() + note, SOURCE_CLOSE))


def _preview(text: str, limit: int, reference: str) -> str:
    """The bounded provider view of one tool output.

    Fenced source text keeps its markers, JSON stays parseable, and everything
    else is cut on a line boundary. Every branch names the artifact holding the
    untruncated text.
    """
    fenced = _fenced_preview(text, limit, reference)
    if fenced is not None:
        return fenced
    parsed = _as_json(text)
    if parsed is not None:
        preview = json_preview(
            parsed,
            limit,
            marker=lambda dropped: {
                "chars": len(text),
                "dropped": dropped,
                "note": _full_output_note(reference),
            },
        )
        if preview is not None:
            return preview
    return text_preview(
        text,
        limit,
        note=lambda dropped: f"\n... [{dropped} chars truncated — {_full_output_note(reference)}]",
    )


def apply_output_budget(
    result: ToolResult,
    tool: str,
    *,
    spill: Callable[[str, str], str],
    default_chars: int = DEFAULT_TOOL_OUTPUT_CHARS,
) -> ToolResult:
    """Replace a huge result with a preview plus a full-output reference.

    The handler's ToolResult is not mutated: the loop receives a new value whose
    observation is bounded. The full text is handed to spill (which writes it
    and returns the reference the model can read) before any truncation, so the
    artifact is always the untruncated output.

    Pinned tools (PINNED_TOOLS, e.g. read_file) are never truncated: the model
    asked for that exact content. The passed default_chars is the cap; a
    per-tool entry may only tighten it, never raise it.

    A JSON object/array becomes a valid JSON preview (whole keys/items dropped,
    with a "_truncated" marker); fenced external text is cut inside its
    markers, so both the open and the close marker survive a truncation (§12.1);
    other text is cut on a line boundary. Each preview names the artifact.
    """
    text = result.output if result.ok else (result.error or result.summary or "")
    if not text or tool in PINNED_TOOLS:
        return result
    limit = min(default_chars, TOOL_OUTPUT_CHARS.get(tool, default_chars))
    if len(text) <= limit:
        return result
    reference = spill(tool, text)
    preview = _preview(text, limit, reference)
    if result.ok:
        return replace(result, summary=preview, full_output=reference)
    return replace(result, error=preview, summary=preview, full_output=reference)


def output_reference(tool: str, text: str) -> str:
    """Stable artifact name for one tool output (content-addressed)."""
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return f"{tool}-{digest}.txt"
