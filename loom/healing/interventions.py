"""Intervention classification for self-healing (WP4; §2.6 product-plan).

Every automatic intervention applied to a failing pipeline run is classified
by :class:`InterventionType` — the single source of the classification used
later by WP5 to compute the verdict (§12):

- ``infrastructural`` / ``cosmetic`` do not lower the verdict;
- ``parametric`` lowers it to ``reproduced_with_interventions``;
- ``structural`` requires human confirmation.

WP4 only *accumulates* the intervention log (``AgentState.interventions`` —
a list of dicts); the verdict lowering itself is WP5.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

__all__ = ["Intervention", "InterventionType", "utc_now_iso"]


class InterventionType(str, Enum):
    """Classification of a self-healing intervention (§2.6 product-plan)."""

    INFRASTRUCTURAL = "infrastructural"  # does not lower the verdict
    COSMETIC = "cosmetic"  # does not lower the verdict
    PARAMETRIC = "parametric"  # lowers to reproduced_with_interventions
    STRUCTURAL = "structural"  # requires human confirmation


def utc_now_iso() -> str:
    """Current UTC time as an ISO-8601 string (intervention log timestamp)."""
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Intervention:
    """One logged self-healing intervention (WP4 → WP5 verdict / RO-Crate).

    Attributes:
        type: Classification (§2.6) declared by the strategy.
        strategy: Name of the strategy that produced the intervention.
        before: Snapshot of the run request before the change.
        after: Snapshot of the run request after the change.
        timestamp: ISO-8601 UTC moment of the intervention.

    """

    type: InterventionType
    strategy: str
    before: dict
    after: dict
    timestamp: str = field(default_factory=utc_now_iso)

    def as_dict(self) -> dict[str, Any]:
        """JSON-serializable form stored in ``AgentState.interventions``."""
        return {
            "type": self.type.value,
            "strategy": self.strategy,
            "before": self.before,
            "after": self.after,
            "timestamp": self.timestamp,
        }
