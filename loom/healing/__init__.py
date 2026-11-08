"""Self-healing v0: failure strategies + intervention classification (WP4).

Public API (plan §2 WP4):

- :class:`~loom.healing.strategies.FailureContext` — what went wrong;
- :class:`~loom.healing.strategies.Strategy` — protocol + built-in
  OOM / missing-index / version-mismatch strategies;
- :class:`~loom.healing.interventions.InterventionType` — the single
  classification source (§2.6 product-plan);
- :class:`~loom.healing.interventions.Intervention` — one log record.
"""

from loom.healing.interventions import Intervention, InterventionType, utc_now_iso
from loom.healing.patterns import (
    FAILURE_KIND,
    failure_facts,
    failure_signature,
    recall_failures,
    record_failure,
)
from loom.healing.strategies import (
    DEFAULT_STRATEGIES,
    FailureContext,
    MissingIndexStrategy,
    OOMStrategy,
    Strategy,
    VersionMismatchStrategy,
    build_failure_context,
    describe_request,
    match_strategy,
)

__all__ = [
    "DEFAULT_STRATEGIES",
    "FAILURE_KIND",
    "FailureContext",
    "Intervention",
    "InterventionType",
    "MissingIndexStrategy",
    "OOMStrategy",
    "Strategy",
    "VersionMismatchStrategy",
    "build_failure_context",
    "describe_request",
    "failure_facts",
    "failure_signature",
    "match_strategy",
    "recall_failures",
    "record_failure",
    "utc_now_iso",
]
