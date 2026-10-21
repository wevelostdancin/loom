"""LLM pipeline classification with self-consistency (tech-spec §7, plan §2 WP1).

The selector classifies a natural-language task against the pipeline registry
(``name + description + analysis_type + input_types``, see
:meth:`loom.registry.index.RegistryIndex.summary_for_llm`).

Confidence is **agreement over the full sample budget** (``NUM_SAMPLES``), never
over "however many samples were drawn so far". That is the core of the fix in
the post-review hardening pass (P1-8): the previous implementation accepted a
single valid first-pass answer at ``confidence=1.0``, so a confidently wrong
pick skipped the low-confidence → top-3 HITL path entirely and
``selector_confidence_threshold`` had no effect on the common path.

Sampling now stops early only when the answer is *already provable*:

- at least :data:`MIN_AGREEMENT` samples agree, **and**
- their agreement share (``agreeing / NUM_SAMPLES``) meets the configured
  threshold.

With the defaults (3 samples, 2/3 agreement, threshold 0.67) a confident answer
costs **two** LLM calls (2/3 = 0.666… meets 0.67 within
:data:`_THRESHOLD_TOLERANCE`); a third sample is only drawn when the first two
disagree. Raising the threshold to 1.0 asks for all three samples. The
``first_pass_samples`` knob sets the minimum number of samples drawn before an
acceptance check may fire (it can never make a one-sample answer confident).

Outcomes:

- confident → :attr:`Selection.pipeline` set, ``candidates == []``;
- agreement below the bar, an empty registry, or a "no pipeline fits" answer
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
        reason: ``"confident"`` for a chosen pipeline; on fallback either
            ``"no_pipeline"`` (every sample explicitly answered
            ``{"pipeline": null}`` — the task is outside the pipeline
            contour) or ``"ambiguous"`` (a split/unparseable vote → human
            choice). The graph routes ``no_pipeline`` to the agent-only
            answer path (see ``LoomConfig.agent_fallback_enabled``).

    """

    pipeline: str | None
    confidence: float
    candidates: list[str] = field(default_factory=list)
    rationale: str = ""
    reason: str = "ambiguous"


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


def _parse_vote(text: str, valid_names: set[str]) -> tuple[str | None, str, bool]:
    """Parse one sample into ``(pipeline vote, rationale, explicit_null)``.

    Any deviation from the schema — no JSON object, invalid JSON, a name
    outside the registry, or an explicit ``null`` — is a vote against
    (``None``); the rationale is kept when parseable. ``explicit_null`` is
    ``True`` only for a valid ``{"pipeline": null}`` answer, letting the
    caller tell "no pipeline fits the task" apart from an unparseable reply.
    """
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match is None:
        return None, "", False
    try:
        payload = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None, "", False
    if not isinstance(payload, dict):
        return None, "", False
    name = payload.get("pipeline")
    rationale = str(payload.get("rationale", ""))
    if isinstance(name, str) and name in valid_names:
        return name, rationale, False
    return None, rationale, name is None


def _sample(llm: Any, prompt: str, valid_names: set[str]) -> tuple[str | None, str, bool]:
    """Draw one self-consistency sample (with one retry on invalid JSON)."""
    rationale = ""
    explicit_null = False
    for attempt in range(MAX_PARSE_ATTEMPTS):
        response = llm.invoke(prompt)
        name, rationale, explicit_null = _parse_vote(_content_text(response), valid_names)
        if name is not None:
            return name, rationale, False
        if attempt + 1 < MAX_PARSE_ATTEMPTS:
            prompt = prompt + _RETRY_SUFFIX
    return None, rationale, explicit_null


def _is_confident(agreement: float, threshold: float) -> bool:
    """Compare the agreement share against the configured threshold.

    The default threshold (0.67) is the rounded-up 2/3, so the comparison
    carries a small tolerance (see ``_THRESHOLD_TOLERANCE``).
    """
    return agreement >= threshold or math.isclose(
        agreement, threshold, abs_tol=_THRESHOLD_TOLERANCE
    )


def _tally(samples: list[tuple[str | None, str, bool]]) -> tuple[str | None, float, int]:
    """Return ``(leading pipeline, agreement share, agreeing votes)``.

    Abstentions (``null``/invalid names) count against: the agreement share is
    always divided by :data:`NUM_SAMPLES`, not by the number of samples drawn,
    so an early sample can never look unanimous.
    """
    votes = [name for name, _rationale, _nullable in samples if name is not None]
    if not votes:
        return None, 0.0, 0
    top = max(set(votes), key=votes.count)
    agreeing = votes.count(top)
    return top, agreeing / NUM_SAMPLES, agreeing


def select_pipeline(
    task: str,
    index: RegistryIndex,
    llm: Any,
    threshold: float = 0.67,
    first_pass_samples: int = 1,
) -> Selection:
    """Classify a natural-language task against the pipeline registry (§7).

    Sampling is sequential with an early exit that only fires when the answer is
    already provable (P1-8): at least :data:`MIN_AGREEMENT` samples agree **and**
    their share of the full :data:`NUM_SAMPLES` budget meets ``threshold``. A
    single valid answer is therefore never reported as ``confidence=1.0`` — it
    has to be confirmed by a second agreeing sample (2 of 3 = 0.67 by default)
    before the run continues without a human pipeline choice.

    Args:
        task: Natural-language task text.
        index: Registry index (all valid pipelines are shown to the LLM).
        llm: Chat model with an ``invoke(prompt)`` method (injected
            dependency — no global import, §7).
        threshold: Confidence threshold; below it → fallback with top-3
            candidates (``LoomConfig.selector_confidence_threshold``).
        first_pass_samples: Minimum number of samples drawn before an
            acceptance check may fire (``LoomConfig.selector_first_pass_samples``);
            capped at ``NUM_SAMPLES``. It cannot lower the agreement bar.

    Returns:
        :class:`Selection` — a confident pipeline name, or a fallback with
        ``pipeline=None`` and top-3 ``candidates``.

    Raises:
        ValueError: ``first_pass_samples`` is not positive.

    """
    if first_pass_samples < 1:
        raise ValueError(f"first_pass_samples must be >= 1, got {first_pass_samples}")
    min_samples_before_accept = min(first_pass_samples, NUM_SAMPLES)

    entries = index.entries()
    if not entries:
        return Selection(
            pipeline=None,
            confidence=0.0,
            candidates=[],
            rationale="pipeline registry is empty",
            reason="no_pipeline",
        )

    valid_names = {e.name for e in entries}
    prompt = PROMPT_TEMPLATE.format(registry=index.summary_for_llm(), task=task)

    samples: list[tuple[str | None, str, bool]] = []
    top: str | None = None
    confidence = 0.0
    while len(samples) < NUM_SAMPLES:
        samples.append(_sample(llm, prompt, valid_names))
        if len(samples) < min_samples_before_accept:
            continue
        candidate, share, agreeing = _tally(samples)
        if agreeing >= MIN_AGREEMENT and candidate is not None and _is_confident(share, threshold):
            top, confidence = candidate, share
            break

    if top is not None:
        rationale = next(r for name, r, _nullable in samples if name == top)
        return Selection(
            pipeline=top,
            confidence=confidence,
            candidates=[],
            rationale=rationale,
            reason="confident",
        )

    # Not provable within the budget: the full vote is already drawn (the loop
    # above only exits early on acceptance), so report the leading share and
    # fall through to the top-3 candidate list.
    _top, confidence, _agreeing = _tally(samples)

    # Fallback (§7): no valid pipeline vote at all plus an explicit
    # ``{"pipeline": null}`` answer means "no pipeline fits the task" → the
    # agent-only answer path (``LoomConfig.agent_fallback_enabled``). A split
    # vote is genuinely ambiguous → top-3 for HITL. The LLM rationale is kept
    # when any sample produced one.
    candidates = build_candidates(task, index)
    rationale = next(
        (r for _name, r, _nullable in samples if r), "no pipeline confidently matched the task"
    )
    explicit_null = any(nullable for _name, _rationale, nullable in samples)
    has_votes = any(name is not None for name, _r, _n in samples)
    reason = "no_pipeline" if (not has_votes and explicit_null) else "ambiguous"
    return Selection(
        pipeline=None,
        confidence=confidence,
        candidates=candidates,
        rationale=rationale,
        reason=reason,
    )
