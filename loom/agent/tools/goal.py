# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
"""manage_goal: the agent's handle on the multi-round goal driver (spec §2.4).

The driver itself lives in :mod:`loom.agent.goals` and
``runner_service._maybe_drive_goal``: a terminal drive of a session with an
active goal re-submits a continue turn until the round budget or the goal's
phase stops the loop. Without this tool the model can never say "I am done" or
"I need a human", so every long investigation either burns its whole budget or
stalls. The tool is the only seam the model has on that state machine, and it
never raises: a refused action is a ToolResult the loop can observe.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from typing import Any, Literal

from pydantic import Field

from loom.agent import goals
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec

__all__ = ["GoalArgs", "GoalTools"]

logger = logging.getLogger(__name__)


class GoalArgs(ToolArgs):
    """One manage_goal call: the action plus the field that action consumes."""

    action: Literal["set", "checkpoint", "complete", "blocked", "status"]
    objective: str = Field(
        default="",
        max_length=2000,
        description="action='set': what to achieve, in one sentence.",
    )
    criteria: list[str] = Field(
        default_factory=list,
        max_length=50,
        description="action='set': observable conditions that make the goal done.",
    )
    checkpoint: str = Field(
        default="",
        max_length=2000,
        description="action='checkpoint': what the last round settled and what is still open.",
    )
    blocked_reason: str = Field(
        default="",
        max_length=2000,
        description="action='blocked': the decision or access only a human can provide.",
    )
    max_rounds: int | None = Field(
        default=None,
        ge=1,
        le=1000,
        description="action='set': round budget override (default LOOM_AGENT_GOAL_ROUNDS).",
    )


class GoalTools:
    """``manage_goal`` bound to one session's store row.

    The constructor takes store and session_id positionally or by keyword: the
    runner builds every tool the same way, and tests bind a throwaway store.
    """

    def __init__(
        self,
        store: Any,
        session_id: str,
        require_critic: Callable[[], str | None] | None = None,
    ) -> None:
        self._store = store
        self._session_id = session_id
        #: Called before action="complete": returns a refusal message when the
        #: investigation has not faced an independent critic yet. None means
        #: this deployment does not gate completion (tests, delivery presets).
        self._require_critic = require_critic

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="manage_goal",
                description=(
                    "Steer this session's multi-round goal driver. "
                    "action='set' starts (or re-arms) the goal: objective plus "
                    "criteria, the observable conditions that will make it done. "
                    "Use it for multi-round research — a question that needs "
                    "several rounds of hypotheses, checks and evidence — not for "
                    "a single answer. "
                    "action='checkpoint' records one line between rounds: what is "
                    "settled and what is still open, so the next round does not "
                    "redo finished work. "
                    "action='status' returns the goal, its criteria, the rounds "
                    "already spent and every checkpoint. "
                    "action='complete' when every hypothesis is closed and the "
                    "criteria are met; the driver stops. "
                    "action='blocked' when only a human can decide (a credential, "
                    "a scientific choice, a risky action): the driver stops and "
                    "the reason is shown to the operator. "
                    "One goal per session; a new 'set' re-arms the objective and "
                    "criteria but keeps the spent rounds and the checkpoints."
                ),
                # Goal bookkeeping, not a workspace write: the state lives in
                # the goal_state fact, and the mutation semantics live in
                # parallel_safe=False (an exclusive barrier).
                effect=ToolEffect.COMPUTE,
                args_model=GoalArgs,
                run=self.manage_goal,
                parallel_safe=False,
            )
        )

    def manage_goal(self, args: Mapping[str, Any]) -> ToolResult:
        """Dispatch one action; a refusal is a result, never an exception."""
        action = str(args.get("action") or "").strip()
        try:
            if action == "set":
                goal = goals.set_active(
                    self._store,
                    self._session_id,
                    str(args.get("objective") or ""),
                    criteria=[str(item) for item in args.get("criteria") or ()],
                    max_rounds=args.get("max_rounds"),
                )
                return ToolResult(
                    ok=True,
                    output=json.dumps(goal, ensure_ascii=False),
                    summary=(
                        f"manage_goal: goal {goal['id']} set "
                        f"({len(goal['criteria'])} criteria, {goal['max_rounds']} rounds)"
                    ),
                    data=goal,
                )
            if action == "checkpoint":
                entries = goals.checkpoint(
                    self._store,
                    self._session_id,
                    str(args.get("checkpoint") or ""),
                )
                return ToolResult(
                    ok=True,
                    output=json.dumps(entries, ensure_ascii=False),
                    summary=f"manage_goal: checkpoint {len(entries)} recorded",
                    data={"checkpoints": entries},
                )
            if action == "complete":
                refusal = self._require_critic() if self._require_critic is not None else None
                if refusal:
                    return ToolResult(
                        ok=False,
                        error_code="critic_required",
                        error=f"manage_goal: {refusal}",
                    )
                goal = goals.close(self._store, self._session_id)
                return ToolResult(
                    ok=True,
                    output=json.dumps(goal, ensure_ascii=False),
                    summary="manage_goal: goal complete, the driver stops",
                    data=goal,
                )
            if action == "blocked":
                goal = goals.block(
                    self._store,
                    self._session_id,
                    str(args.get("blocked_reason") or ""),
                )
                return ToolResult(
                    ok=True,
                    output=json.dumps(goal, ensure_ascii=False),
                    summary="manage_goal: goal blocked, waiting for a human",
                    data=goal,
                )
            if action == "status":
                return self._status()
        except ValueError as exc:
            return ToolResult(
                ok=False,
                error_code="invalid_goal",
                error=f"manage_goal: {exc}",
            )
        except Exception:  # a handler never raises: the loop needs an observation
            logger.exception("session %s: manage_goal failed", self._session_id)
            return ToolResult(
                ok=False,
                error_code="goal_failed",
                error="manage_goal: the goal change could not be recorded",
            )
        return ToolResult(
            ok=False,
            error_code="invalid_goal",
            error=f"manage_goal: unknown action {action!r}",
        )

    def _status(self) -> ToolResult:
        """The whole goal picture: state, criteria, spent rounds, checkpoints."""
        goal = goals.get_goal(self._store, self._session_id)
        if goal is None:
            return ToolResult(
                ok=False,
                error_code="invalid_goal",
                error="manage_goal: this session has no goal",
            )
        checkpoints = list(goal.get("checkpoints") or [])
        data = {
            "goal": goal,
            "criteria": list(goal.get("criteria") or []),
            "rounds": int(goal.get("rounds") or 0),
            "max_rounds": int(goal.get("max_rounds") or 0),
            "checkpoints": checkpoints,
        }
        return ToolResult(
            ok=True,
            output=json.dumps(data, ensure_ascii=False),
            summary=(
                f"manage_goal: {goal.get('phase')} goal, "
                f"{data['rounds']}/{data['max_rounds']} rounds, "
                f"{len(checkpoints)} checkpoints"
            ),
            data=data,
        )
