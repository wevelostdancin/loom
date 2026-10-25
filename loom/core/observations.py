"""StageResult contract and the single centralized observation renderer (plan §2.1).

Every stage node (``plan`` / ``params`` / ``run`` / ``interpret``) emits a
:class:`StageResult` and appends it to the message history through
:func:`render_stage_observation` — the only place in the codebase that
formats stage observations. Rendering is deterministic (no LLM call): a
single-line JSON payload wrapped in ``<observation>`` tags, the same channel
the execute node uses, so the bounded-context pruning (plan §1.1,
[loom/core/context.py](loom/core/context.py)) digests it uniformly.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

__all__ = ["STAGES", "STATUSES", "StageResult", "render_stage_observation"]

#: Allowed stage names (plan §2.1).
STAGES = ("plan", "params", "qc_preflight", "run", "interpret")

#: Allowed stage statuses (plan §2.1).
STATUSES = ("ok", "needs_hitl", "failed")


@dataclass
class StageResult:
    """Structured outcome of one graph stage (plan §2.1).

    Args:
        stage: Stage name — one of :data:`STAGES`.
        status: Outcome status — one of :data:`STATUSES`.
        summary: Stage-specific structured payload (e.g. the compact
            pipeline-failure object from plan §1.2 for a failed run).
        artifacts: Path-valued artifact references produced by the stage.
        escalation_hint: HITL escalation hint, when the stage needs one.

    Raises:
        ValueError: ``stage`` or ``status`` is outside the allowed vocabulary.

    """

    stage: str
    status: str
    summary: dict = field(default_factory=dict)
    artifacts: dict[str, str] = field(default_factory=dict)
    escalation_hint: str | None = None

    def __post_init__(self) -> None:
        if self.stage not in STAGES:
            raise ValueError(f"stage must be one of {STAGES}, got {self.stage!r}")
        if self.status not in STATUSES:
            raise ValueError(f"status must be one of {STATUSES}, got {self.status!r}")


def render_stage_observation(result: StageResult) -> str:
    """Render a :class:`StageResult` as the observation for the message history.

    The single centralized renderer (plan §2.1): deterministic, no LLM call.
    The output is one line — ``<observation>{json}</observation>`` — where the
    JSON object carries ``stage``, ``status``, ``summary``, ``artifacts`` and
    ``escalation_hint``. Because the payload is JSON, no raw multi-line log
    text can leak into the history (plan §1.2 guarantee).

    Args:
        result: Structured stage outcome.

    Returns:
        The ``<observation>``-wrapped single-line JSON string.

    """
    payload = {
        "stage": result.stage,
        "status": result.status,
        "summary": result.summary,
        "artifacts": result.artifacts,
        "escalation_hint": result.escalation_hint,
    }
    return f"<observation>{json.dumps(payload, ensure_ascii=False)}</observation>"
