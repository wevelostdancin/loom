"""Pipeline selector: LLM classification + fallback (tech-spec §7, plan §2 WP1).

Public API:

- :func:`select_pipeline` — self-consistency LLM classification of a
  natural-language task against the registry;
- :class:`Selection` — its outcome (pipeline / confidence / candidates /
  rationale);
- :func:`build_candidates`, :func:`build_fallback` — top-3 shortlist and the
  ``hitl_pending`` structure for the human pipeline choice.
"""

from loom.selector.classifier import NUM_SAMPLES, Selection, select_pipeline
from loom.selector.fallback import (
    FALLBACK_LIMIT,
    build_candidates,
    build_fallback,
    candidate_details,
)

__all__ = [
    "FALLBACK_LIMIT",
    "NUM_SAMPLES",
    "Selection",
    "build_candidates",
    "build_fallback",
    "candidate_details",
    "select_pipeline",
]
