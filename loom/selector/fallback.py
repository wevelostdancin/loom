"""Top-3 candidate fallback for uncertain pipeline selection (§7, plan §2 WP1).

When the LLM classifier cannot agree on a pipeline (see
[loom/selector/classifier.py](loom/selector/classifier.py)), the human chooses
from a shortlist. The shortlist is ranked by a simple keyword heuristic over
``input_types`` / ``analysis_type`` / description tokens mentioned in the
task; ties fall back to the registry order (``RegistryIndex.entries()`` is
sorted by name).

The :func:`build_fallback` structure is what goes into
``AgentState.hitl_pending`` and the ``hitl_pending`` store table (§11) —
compatible with how [loom/server/runner_service.py](loom/server/runner_service.py)
records pending points and how the API exposes them (§4).
"""

from __future__ import annotations

import re

from loom.registry.index import PipelineSummary, RegistryIndex

#: Number of candidates offered to the human on fallback (§7).
FALLBACK_LIMIT = 3

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _keywords(entry: PipelineSummary) -> set[str]:
    """Lowercase keyword set of one pipeline (analysis_type, inputs, description)."""
    tokens: set[str] = set(entry.analysis_type.value.split("_"))
    for input_type in entry.input_types:
        tokens.update(_TOKEN_RE.findall(input_type.lower()))
    tokens.update(_TOKEN_RE.findall(entry.description.lower()))
    return tokens


def build_candidates(task: str, index: RegistryIndex, limit: int = FALLBACK_LIMIT) -> list[str]:
    """Rank registry pipelines against the task and return the top ``limit``.

    Scoring: the number of distinct task tokens that appear in the pipeline's
    ``input_types`` / ``analysis_type`` / description keywords; ties keep the
    registry order (§7).

    Args:
        task: Natural-language task text.
        index: Registry index.
        limit: Shortlist size (default 3).

    Returns:
        Up to ``limit`` pipeline names, best match first.

    """
    task_tokens = set(_TOKEN_RE.findall(task.lower()))
    scored: list[tuple[int, int, str]] = []
    for position, entry in enumerate(index.entries()):
        score = len(task_tokens & _keywords(entry))
        scored.append((-score, position, entry.name))
    scored.sort()
    return [name for _neg_score, _position, name in scored[:limit]]


def build_fallback(task: str, index: RegistryIndex) -> dict:
    """Build the ``hitl_pending`` structure for a human pipeline choice (§4, §7).

    Returns:
        ``{"type": "pipeline_choice", "content": {"candidates": [...],
        "task": ...}}`` — the same shape the runner service persists into the
        ``hitl_pending`` table and the API exposes via ``GET .../pending``.

    """
    return {
        "type": "pipeline_choice",
        "content": {"candidates": build_candidates(task, index), "task": task},
    }
