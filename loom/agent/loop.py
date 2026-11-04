"""Bounded tool-calling loop: plan -> act -> observe (docs/agent-auto.md §5).

The model is injected, so the loop is deterministic in tests and the S3
LangChain adapter is a thin wrapper rather than a second implementation.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from loom.agent.budget import Budget, BudgetExceeded
from loom.agent.tools.base import ToolRegistry

__all__ = ["AgentRun", "AgentStop", "ModelDecision", "run_loop"]


class AgentStop(StrEnum):
    """Why the loop returned."""

    FINAL = "final"
    BUDGET = "budget"
    LOOP = "loop"
    NO_PROGRESS = "no_progress"
    ERROR = "error"


@dataclass(frozen=True)
class ModelDecision:
    """One step: call a tool with arguments, or finish with an answer."""

    thought: str
    tool: str | None = None
    arguments: Mapping[str, Any] = field(default_factory=dict)
    final: str | None = None
    cost_usd: float = 0.0


@dataclass(frozen=True)
class AgentRun:
    """Outcome of one loop: why it stopped, what it saw, what it answered."""

    stop: AgentStop
    reason: str
    steps: int
    final: str | None = None
    observations: tuple[str, ...] = ()


def _action_hash(tool: str, arguments: Mapping[str, Any]) -> str:
    payload = json.dumps(
        {"tool": tool, "arguments": dict(arguments)},
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def run_loop(
    *,
    decide: Callable[[list[str]], ModelDecision],
    registry: ToolRegistry,
    budget: Budget,
    journal: Callable[[dict[str, Any]], None] | None = None,
    max_repeats: int = 2,
    no_progress_window: int = 3,
    skill: str | None = None,
) -> AgentRun:
    """Run until the model finishes, the budget is spent, or progress stalls."""
    record = journal or (lambda row: None)
    observations: list[str] = []
    previous_hash: str | None = None
    repeats = 0
    idle = 0

    def stop(kind: AgentStop, reason: str, **extra: Any) -> AgentRun:
        record(
            {
                "kind": "stop",
                "action": kind.value,
                "outcome": kind.value,
                "rationale": reason,
                **extra,
            }
        )
        return AgentRun(
            stop=kind, reason=reason, steps=budget.steps, observations=tuple(observations)
        )

    while True:
        try:
            budget.check()
        except BudgetExceeded as exc:
            return stop(AgentStop.BUDGET, exc.reason)

        decision = decide(list(observations))
        budget.charge_step(decision.cost_usd)

        if decision.final is not None:
            record(
                {
                    "kind": "step",
                    "action": "final",
                    "outcome": "ok",
                    "rationale": decision.thought,
                    "cost_usd": decision.cost_usd,
                    "skill": skill,
                }
            )
            return AgentRun(
                stop=AgentStop.FINAL,
                reason="model finished",
                steps=budget.steps,
                final=decision.final,
                observations=tuple(observations),
            )

        if not decision.tool:
            return stop(AgentStop.ERROR, "model asked for neither a tool nor a final answer")

        tool = decision.tool
        try:
            spec = registry.get(tool)
        except KeyError as exc:
            return stop(AgentStop.ERROR, str(exc))

        action_hash = _action_hash(tool, decision.arguments)
        repeats = repeats + 1 if action_hash == previous_hash else 1
        previous_hash = action_hash
        if repeats > max_repeats:
            return stop(
                AgentStop.LOOP,
                f"the same action was repeated {repeats} times without a decision",
                inputs_hash=action_hash,
            )

        result = spec.run(decision.arguments)
        budget.charge_tool_call()
        record(
            {
                "kind": "tool_call",
                "tool": tool,
                "action": tool,
                "inputs_hash": action_hash,
                "rationale": decision.thought,
                "cost_usd": decision.cost_usd,
                "outcome": "ok" if result.ok else "error",
                "artifacts": list(result.artifacts),
                "skill": skill,
            }
        )
        observations.append(f"{tool}: {result.output if result.ok else result.error}")

        idle = 0 if result.artifacts else idle + 1
        if idle >= no_progress_window:
            return stop(
                AgentStop.NO_PROGRESS,
                f"{idle} steps in a row produced no new artifacts",
            )
