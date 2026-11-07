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
    "DEFAULT_TOOL_OUTPUT_CHARS",
    "TOOL_OUTPUT_CHARS",
    "apply_output_budget",
    "output_reference",
    "spill_dir",
]

#: Per-tool preview limits (characters). A tool absent here uses the default.
TOOL_OUTPUT_CHARS: dict[str, int] = {
    "read_file": 20_000,
    "grep": 12_000,
    "list_dir": 8_000,
    "glob": 8_000,
    "run_plan": 8_000,
    "read_run": 8_000,
}
DEFAULT_TOOL_OUTPUT_CHARS = 12_000


def spill_dir(workspace: str | Path) -> Path:
    """Where full outputs live inside the session workspace."""
    return Path(workspace) / ".loom" / "observations"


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
    """
    text = result.output if result.ok else (result.error or result.summary or "")
    if not text:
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
