"""Pipeline selector: deterministic keyword ranking and the HITL shortlist (§7).

Public API:

- :func:`build_candidates` — top-3 keyword shortlist of registry pipelines for
  a natural-language task;
- :func:`build_fallback` — the ``hitl_pending`` structure for the human
  pipeline choice;
- :func:`candidate_details` — per-candidate readiness warnings for that card.
"""

from loom.selector.fallback import (
    FALLBACK_LIMIT,
    build_candidates,
    build_fallback,
    candidate_details,
)

__all__ = [
    "FALLBACK_LIMIT",
    "build_candidates",
    "build_fallback",
    "candidate_details",
]
