"""Per-tool output budgets: preview in the prompt, full text on disk.

A tool result can be megabytes (a grep over a genome, a run log). The model
needs the facts, not the dump: a bounded preview travels in the transcript and
the full text is written to an artifact the model can read explicitly. This is
the Hermes tool-result budget pattern, kept dependency-free.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from loom.agent.tools.base import ToolResult

__all__ = [
    "CHARS_PER_TOKEN",
    "DEFAULT_TOOL_OUTPUT_CHARS",
    "DEFAULT_TURN_CHARS",
    "MIN_RESULT_CHARS",
    "MIN_TURN_CHARS",
    "PINNED_TOOLS",
    "TOOL_OUTPUT_CHARS",
    "apply_output_budget",
    "budget_for_context_window",
    "output_reference",
    "spill_dir",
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
    and returns the reference the model can read).

    Pinned tools (PINNED_TOOLS, e.g. read_file) are never truncated: the model
    asked for that exact content. The passed default_chars is the cap; a
    per-tool entry may only tighten it, never raise it.
    """
    text = result.output if result.ok else (result.error or result.summary or "")
    if not text or tool in PINNED_TOOLS:
        return result
    limit = min(default_chars, TOOL_OUTPUT_CHARS.get(tool, default_chars))
    if len(text) <= limit:
        return result
    reference = spill(tool, text)
    preview = text[:limit].rstrip() + f"\n... [{len(text) - limit} chars truncated]"
    if result.ok:
        return replace(result, summary=preview, full_output=reference)
    return replace(result, error=preview, summary=preview, full_output=reference)


def output_reference(tool: str, text: str) -> str:
    """Stable artifact name for one tool output (content-addressed)."""
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return f"{tool}-{digest}.txt"
