"""HITL interaction kinds (docs/pilot.md D10, B6).

There is one lifecycle status for every human stop — `waiting_hitl` — and the
kind of interaction travels in the payload:

- approval: confirm an already chosen plan or its parameters;
- choice: pick one option (pipeline, sample, reference);
- correction: fix data, a reference or parameters before continuing.

A separate "needs decision" status is deliberately not introduced.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

__all__ = ["InteractionType", "interaction_type_for", "pending_payload"]


class InteractionType(StrEnum):
    """What a human is asked to do at a HITL stop."""

    APPROVAL = "approval"
    CHOICE = "choice"
    CORRECTION = "correction"


_BY_TYPE: dict[str, InteractionType] = {
    "pipeline_choice": InteractionType.CHOICE,
    "admission": InteractionType.APPROVAL,
    "plan": InteractionType.APPROVAL,
    "params": InteractionType.APPROVAL,
    "conclusion": InteractionType.APPROVAL,
    "qc_gate": InteractionType.CORRECTION,
    "manual_review": InteractionType.CORRECTION,
}


def interaction_type_for(hitl_type: str) -> InteractionType:
    """Interaction kind of one HITL type; unknown types default to approval."""
    return _BY_TYPE.get(hitl_type, InteractionType.APPROVAL)


def pending_payload(hitl_type: str, content: dict[str, Any] | None) -> dict[str, Any]:
    """Payload of a HITL point: its type, interaction kind and content."""
    return {
        "type": hitl_type,
        "interaction_type": interaction_type_for(hitl_type).value,
        "content": content or {},
    }
