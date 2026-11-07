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

__all__ = [
    "InteractionType",
    "interaction_type_for",
    "interaction_type_of",
    "pending_payload",
]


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
    # An open run needs a decision (continue after a confirmed death, or stop it).
    "interrupted_run": InteractionType.CORRECTION,
    # A verified run whose exit code was lost: accept it explicitly, or cancel.
    "verified_without_exit_code": InteractionType.APPROVAL,
    # The agent needs a decision or a missing fact from the operator.
    "agent_question": InteractionType.CHOICE,
}


def interaction_type_for(hitl_type: str) -> InteractionType:
    """Interaction kind of one HITL type; unknown types default to approval."""
    return _BY_TYPE.get(hitl_type, InteractionType.APPROVAL)


def interaction_type_of(hitl_type: str, content: Any) -> InteractionType:
    """Kind of an existing pending row: the stored content wins over the type.

    One HITL type can ask for different things (admission may be a choice or a
    correction), so the kind is part of the stored content.
    """
    if isinstance(content, dict):
        stored = content.get("interaction_type")
        if isinstance(stored, str):
            try:
                return InteractionType(stored)
            except ValueError:
                pass
    return interaction_type_for(hitl_type)


def pending_payload(
    hitl_type: str,
    content: dict[str, Any] | None,
    *,
    interaction_type: InteractionType | str | None = None,
) -> dict[str, Any]:
    """Payload of a HITL point: its type, interaction kind and content."""
    kind = (
        InteractionType(interaction_type)
        if interaction_type is not None
        else interaction_type_for(hitl_type)
    )
    return {
        "type": hitl_type,
        "interaction_type": kind.value,
        "content": content or {},
    }
