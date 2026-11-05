"""Bounded tool-calling loop: plan -> act -> observe (docs/agent-auto.md §5).

The model is injected, so the loop is deterministic in tests and the S3
LangChain adapter is a thin wrapper rather than a second implementation.
"""

from __future__ import annotations

import hashlib
import json
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from loom.agent.budget import Budget, BudgetExceeded
from loom.agent.tools.base import TOOL_ERROR, ToolDispatcher, ToolRegistry, ToolResult

__all__ = [
    "PROMPT_PREFIX",
    "AgentRun",
    "AgentStop",
    "LoopState",
    "ModelDecision",
    "run_loop",
]

#: Marks an observation that is a prompt for the model, not a tool result.
#: The adapter sends it as a user turn: reusing the last tool-call id twice is
#: rejected by providers, and a recovery prompt is not a tool answer.
PROMPT_PREFIX = "[[prompt]] "

#: One explicit chance to answer with the evidence already gathered (the
#: no-progress guard otherwise kills a session that is about to report).
NO_PROGRESS_NUDGE = (
    "Нет новых данных уже несколько шагов. Не вызывай инструменты: "
    "верни финальный ответ по уже собранным наблюдениям."
)


class AgentStop(StrEnum):
    """Why the loop returned."""

    FINAL = "final"
    BUDGET = "budget"
    LOOP = "loop"
    NO_PROGRESS = "no_progress"
    ERROR = "error"
    PAUSED = "paused"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class ModelDecision:
    """One step: call a tool with arguments, or finish with an answer."""

    thought: str
    tool: str | None = None
    arguments: Mapping[str, Any] = field(default_factory=dict)
    final: str | None = None
    cost_usd: float = 0.0


@dataclass
class LoopState:
    """Everything needed to resume a paused manual run exactly where it stopped."""

    observations: list[str] = field(default_factory=list)
    steps: int = 0
    spent_usd: float = 0.0
    tool_calls: int = 0
    previous_hash: str | None = None
    repeats: int = 0
    idle: int = 0


@dataclass(frozen=True)
class AgentRun:
    """Outcome of one loop: why it stopped, what it saw, what it answered."""

    stop: AgentStop
    reason: str
    steps: int
    final: str | None = None
    observations: tuple[str, ...] = ()
    state: LoopState | None = None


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
    state: LoopState | None = None,
    pause_before: Callable[[LoopState], bool] | None = None,
    should_stop: Callable[[], bool] | None = None,
    dispatcher: ToolDispatcher | None = None,
) -> AgentRun:
    """Run until the model finishes, the budget is spent, or progress stalls.

    ``state`` resumes a paused run; ``pause_before`` asks whether to stop before
    the next model call (manual mode pauses after every executed step).
    ``dispatcher`` is the single tool invocation point (validated arguments in,
    structured ToolResult out); the loop never touches ``spec.run``.
    """
    record = journal or (lambda row: None)
    dispatcher = dispatcher or ToolDispatcher()
    state = state or LoopState()
    budget.steps = state.steps
    budget.spent_usd = state.spent_usd
    budget.tool_calls = state.tool_calls
    observations: list[str] = list(state.observations)
    previous_hash: str | None = state.previous_hash
    repeats = state.repeats
    idle = state.idle
    # One recovery prompt per run: a second no-progress step is terminal.
    nudged = False
    seen_outputs: set[str] = set()
    recent_hashes: deque[str] = deque(maxlen=max(2, 2 * max_repeats + 2))

    def snapshot() -> LoopState:
        state.observations = list(observations)
        state.steps = budget.steps
        state.spent_usd = budget.spent_usd
        state.tool_calls = budget.tool_calls
        state.previous_hash = previous_hash
        state.repeats = repeats
        state.idle = idle
        return state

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
            stop=kind,
            reason=reason,
            steps=budget.steps,
            observations=tuple(observations),
            state=snapshot(),
        )

    while True:
        if should_stop is not None and should_stop():
            return stop(AgentStop.CANCELLED, "cancelled by the operator")
        if pause_before is not None and pause_before(snapshot()):
            record(
                {
                    "kind": "stop",
                    "action": "paused",
                    "outcome": "paused",
                    "rationale": "manual mode: waiting for the human",
                }
            )
            return AgentRun(
                stop=AgentStop.PAUSED,
                reason="manual mode paused after the last step",
                steps=budget.steps,
                observations=tuple(observations),
                state=snapshot(),
            )
        try:
            budget.check()
        except BudgetExceeded as exc:
            return stop(AgentStop.BUDGET, exc.reason)

        try:
            decision = decide(list(observations))
        except Exception as exc:  # a provider error must not lose the stop reason
            return stop(AgentStop.ERROR, f"model call failed: {exc}")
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
                state=snapshot(),
            )

        if not decision.tool:
            return stop(AgentStop.ERROR, "model asked for neither a tool nor a final answer")

        tool = decision.tool
        try:
            spec = registry.get(tool)
        except KeyError as exc:
            # A hallucinated name is feedback, not a fatal error: the model can
            # correct itself, and the repeat guard bounds the attempts.
            record(
                {
                    "kind": "tool_call",
                    "tool": tool,
                    "action": tool,
                    "outcome": "error",
                    "rationale": str(exc),
                }
            )
            observations.append(f"{tool}: error: {exc}")
            idle = 0
            continue

        action_hash = _action_hash(tool, decision.arguments)
        repeats = repeats + 1 if action_hash == previous_hash else 1
        previous_hash = action_hash
        recent_hashes.append(action_hash)
        if recent_hashes.count(action_hash) > max_repeats:
            return stop(
                AgentStop.LOOP,
                f"the same action was repeated {recent_hashes.count(action_hash)} times",
                inputs_hash=action_hash,
            )

        try:
            result = dispatcher.run(spec, decision.arguments)
        except Exception as exc:  # a tool bug is an observation, not a crash
            result = ToolResult(ok=False, error_code=TOOL_ERROR, error=f"{tool} failed: {exc}")
        budget.charge_tool_call()
        observation = result.observation
        record(
            {
                "kind": "tool_call",
                "tool": tool,
                "action": tool,
                "inputs_hash": action_hash,
                # The UI shows the chain the way DSH does: why the step ran, what
                # it was given and what came back — not just the tool's name.
                "rationale": decision.thought,
                "arguments": dict(decision.arguments),
                # Provider-visible text: the summary plus a reference to the
                # full output, never the full dump itself (spec §4.11).
                "observation": observation,
                "summary": result.summary,
                "run_id": result.run_id,
                "error_code": result.error_code,
                "full_output": result.full_output,
                "cost_usd": decision.cost_usd,
                "outcome": "ok" if result.ok else "error",
                "artifacts": list(result.artifacts),
                "skill": skill,
            }
        )
        observations.append(f"{tool}: {observation}")

        fresh_output = bool(result.ok and observation and observation not in seen_outputs)
        if observation:
            seen_outputs.add(observation)
        idle = 0 if (result.artifacts or fresh_output) else idle + 1
        if idle >= no_progress_window:
            if not nudged:
                # Recovery first (docs/agent-auto.md §9): a stuck loop is told
                # to report what it already has, and only a second no-progress
                # step is terminal. Ported from the DSH loop's step-recovery
                # contract: never drop a turn that could still answer.
                nudged = True
                observations.append(PROMPT_PREFIX + NO_PROGRESS_NUDGE)
                continue
            return stop(
                AgentStop.NO_PROGRESS,
                f"{idle} steps in a row produced no new artifacts",
            )
