"""LLM pipeline classification with self-consistency (tech-spec §7, plan §2 WP1).

The selector classifies a natural-language task against the pipeline registry
(``name + description + analysis_type + input_types``, see
:meth:`loom.registry.index.RegistryIndex.summary_for_llm`). Token economy
(plan §1.3): the **first pass draws 1 sample** — a valid registry pipeline
name is accepted directly (one LLM call for a confident answer). Only an
ambiguous first pass (a ``null`` or invalid answer) escalates to the full
self-consistency vote of **3 independent samples** with 2/3 agreement:

- agreement >= 2/3 → confident choice (:attr:`Selection.pipeline` set);
- agreement < 2/3, an empty registry, or a "no pipeline fits" answer
  (``{"pipeline": null}``) → fallback: ``pipeline=None``, top-3 candidates
  from [loom/selector/fallback.py](loom/selector/fallback.py).

Each sample must answer with STRICT JSON
``{"pipeline": "...", "rationale": "..."}``; parsing is retried once per
sample, and a still-invalid answer counts as a vote *against* (§7).
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

from loom.registry.index import RegistryIndex
from loom.selector.fallback import build_candidates

#: Number of independent LLM samples (self-consistency votes, §7).
NUM_SAMPLES = 3

#: Minimum number of agreeing samples for a confident choice (2 of 3, §7).
MIN_AGREEMENT = 2

#: LLM attempts per sample: the initial call plus one retry on invalid JSON.
MAX_PARSE_ATTEMPTS = 2

#: Tolerance for the threshold comparison: 2/3 = 0.666… must pass the default
#: ``LoomConfig.selector_confidence_threshold = 0.67`` (rounded up 2/3).
_THRESHOLD_TOLERANCE = 0.01

PROMPT_TEMPLATE = """\
You are a bioinformatics pipeline selector. Pick the pipeline from the \
registry that best matches the user task.

Available pipelines (name (analysis_type): description; inputs: input_types):
{registry}

User task:
{task}

Respond with STRICT JSON only — no markdown fences, no extra text:
{{"pipeline": "<name from the registry>", "rationale": "<one short sentence>"}}
If no pipeline fits the task, respond exactly:
{{"pipeline": null, "rationale": "<one short sentence>"}}
"""

_RETRY_SUFFIX = (
    "\n\nYour previous reply was not valid JSON matching the required schema. "
    'Reply again with STRICT JSON only: {"pipeline": "...", "rationale": "..."} '
    '(or {"pipeline": null, "rationale": "..."}).'
)


@dataclass
class Selection:
    """Outcome of the selector (§7).

    Attributes:
        pipeline: Chosen registry name, or ``None`` on fallback.
        confidence: Share of agreeing samples (votes / NUM_SAMPLES).
        candidates: Top-3 candidate names when confidence is low, else empty.
        rationale: Short LLM justification (goes into the session report).

    """

    pipeline: str | None
    confidence: float
    candidates: list[str] = field(default_factory=list)
    rationale: str = ""


def _content_text(response: Any) -> str:
    """Normalize an LLM response into plain text (str or content blocks)."""
    content = getattr(response, "content", response)
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                part = block.get("text") or block.get("content") or ""
                if isinstance(part, str):
                    parts.append(part)
        return "".join(parts)
    return str(content)


def _parse_vote(text: str, valid_names: set[str]) -> tuple[str | None, str]:
    """Parse one sample into ``(pipeline vote, rationale)``.

    Any deviation from the schema — no JSON object, invalid JSON, a name
    outside the registry, or an explicit ``null`` — is a vote against
    (``None``); the rationale is kept when parseable.
    """
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match is None:
        return None, ""
    try:
        payload = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None, ""
    if not isinstance(payload, dict):
        return None, ""
    name = payload.get("pipeline")
    rationale = str(payload.get("rationale", ""))
    if isinstance(name, str) and name in valid_names:
        return name, rationale
    return None, rationale


def _sample(llm: Any, prompt: str, valid_names: set[str]) -> tuple[str | None, str]:
    """Draw one self-consistency sample (with one retry on invalid JSON)."""
    rationale = ""
    for attempt in range(MAX_PARSE_ATTEMPTS):
        response = llm.invoke(prompt)
        name, rationale = _parse_vote(_content_text(response), valid_names)
        if name is not None:
            return name, rationale
        if attempt + 1 < MAX_PARSE_ATTEMPTS:
            prompt = prompt + _RETRY_SUFFIX
    return None, rationale


def _is_confident(agreement: float, threshold: float) -> bool:
    """Compare the agreement share against the configured threshold.

    The default threshold (0.67) is the rounded-up 2/3, so the comparison
    carries a small tolerance (see ``_THRESHOLD_TOLERANCE``).
    """
    return agreement >= threshold or math.isclose(
        agreement, threshold, abs_tol=_THRESHOLD_TOLERANCE
    )


def select_pipeline(
    task: str,
    index: RegistryIndex,
    llm: Any,
    threshold: float = 0.67,
    first_pass_samples: int = 1,
) -> Selection:
    """Classify a natural-language task against the pipeline registry (§7).

    Token economy (plan §1.3): the first pass draws ``first_pass_samples``
    (default **1**) sample(s). If every first-pass sample names the same
    valid registry pipeline, it is accepted directly — one LLM call for a
    confident answer. Only an ambiguous first pass (a ``null`` or invalid
    answer) escalates: further samples are drawn up to ``NUM_SAMPLES`` and
    the existing 2/3 self-consistency agreement + top-3 fallback applies.

    Args:
        task: Natural-language task text.
        index: Registry index (all valid pipelines are shown to the LLM).
        llm: Chat model with an ``invoke(prompt)`` method (injected
            dependency — no global import, §7).
        threshold: Confidence threshold; below it → fallback with top-3
            candidates (``LoomConfig.selector_confidence_threshold``).
        first_pass_samples: Samples drawn before escalation
            (``LoomConfig.selector_first_pass_samples``); capped at
            ``NUM_SAMPLES``.

    Returns:
        :class:`Selection` — a confident pipeline name, or a fallback with
        ``pipeline=None`` and top-3 ``candidates``.

    Raises:
        ValueError: ``first_pass_samples`` is not positive.

    """
    if first_pass_samples < 1:
        raise ValueError(f"first_pass_samples must be >= 1, got {first_pass_samples}")
    first_pass_samples = min(first_pass_samples, NUM_SAMPLES)

    entries = index.entries()
    if not entries:
        return Selection(
            pipeline=None,
            confidence=0.0,
            candidates=[],
            rationale="pipeline registry is empty",
        )

    valid_names = {e.name for e in entries}
    prompt = PROMPT_TEMPLATE.format(registry=index.summary_for_llm(), task=task)

    # First pass (plan §1.3): a unanimous valid answer is accepted directly.
    samples: list[tuple[str | None, str]] = [
        _sample(llm, prompt, valid_names) for _ in range(first_pass_samples)
    ]
    first_pass_votes = [name for name, _rationale in samples if name is not None]
    if len(first_pass_votes) == len(samples) and len(set(first_pass_votes)) == 1:
        top = first_pass_votes[0]
        rationale = next(r for name, r in samples if name == top)
        return Selection(
            pipeline=top,
            confidence=1.0,
            candidates=[],
            rationale=rationale,
        )

    # Ambiguous first pass (null/invalid/split): escalate to the full
    # self-consistency vote (§7) — NUM_SAMPLES samples, 2/3 agreement.
    for _ in range(NUM_SAMPLES - len(samples)):
        samples.append(_sample(llm, prompt, valid_names))
    votes = [name for name, _rationale in samples if name is not None]

    top: str | None = None
    confidence = 0.0
    if votes:
        top = max(set(votes), key=votes.count)
        confidence = votes.count(top) / NUM_SAMPLES

    if (
        top is not None
        and votes.count(top) >= MIN_AGREEMENT
        and _is_confident(confidence, threshold)
    ):
        rationale = next(r for name, r in samples if name == top)
        return Selection(
            pipeline=top,
            confidence=confidence,
            candidates=[],
            rationale=rationale,
        )

    # Fallback (§7): low agreement / negative task → top-3 for HITL. The LLM
    # rationale is kept when any sample produced one (e.g. a "null" verdict).
    candidates = build_candidates(task, index)
    rationale = next((r for _name, r in samples if r), "no pipeline confidently matched the task")
    return Selection(
        pipeline=None,
        confidence=confidence,
        candidates=candidates,
        rationale=rationale,
    )
