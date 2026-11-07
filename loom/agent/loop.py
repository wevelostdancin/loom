"""Bounded tool-calling loop: plan -> act -> observe (docs/agent-auto.md §5).

The model is injected, so the loop is deterministic in tests and the S3
LangChain adapter is a thin wrapper rather than a second implementation.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from loom.agent.budget import Budget, BudgetExceeded
from loom.agent.output import DEFAULT_TOOL_OUTPUT_CHARS, apply_output_budget
from loom.agent.policy import ApprovalRequired, EffectPolicy, PolicyAction, PolicyDecision
from loom.agent.tools.ask import QuestionRequired
from loom.agent.tools.base import TOOL_ERROR, ToolDispatcher, ToolRegistry, ToolResult
from loom.agent.transcript import TOOL, TranscriptEntry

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
    """One step: call a tool with arguments, or finish with an answer.

    tool_call_id is the provider id of the call the loop is about to execute. A
    decider that sets it has already persisted the assistant turn (with every
    call it declared) in the durable transcript, so the loop can write the
    answer under the same id and the session can reconcile an unanswered call
    from the RunLedger instead of executing it twice.
    """

    thought: str
    tool: str | None = None
    arguments: Mapping[str, Any] = field(default_factory=dict)
    final: str | None = None
    cost_usd: float = 0.0
    tool_call_id: str | None = None


@dataclass
class LoopState:
    """The counters a resumed drive continues from.

    Observations are deliberately absent: the provider history is the durable
    transcript, and replaying an observation would send the model a turn it has
    already answered. absolute_deadline_epoch is wall-clock epoch seconds, so a
    restart continues the original budget instead of granting a fresh one.
    """

    steps: int = 0
    spent_usd: float = 0.0
    tool_calls: int = 0
    previous_hash: str | None = None
    repeats: int = 0
    idle: int = 0
    absolute_deadline_epoch: float | None = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any] | None) -> LoopState:
        """Load a stored state, ignoring keys this version does not know.

        An older release stored observations next to the counters; they are
        ignored (never replayed), so the transcript stays the only history.
        """
        if not isinstance(payload, Mapping):
            return cls()
        known = {item.name for item in dataclasses.fields(cls)}
        return cls(**{key: value for key, value in payload.items() if key in known})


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
    on_message: Callable[[Sequence[TranscriptEntry]], None] | None = None,
    before_tool: Callable[[ModelDecision], None] | None = None,
    on_state: Callable[[LoopState], None] | None = None,
    spill: Callable[[str, str], str] | None = None,
    tool_result_chars: int = DEFAULT_TOOL_OUTPUT_CHARS,
    policy: EffectPolicy | None = None,
    on_approval: Callable[[ModelDecision, PolicyDecision], dict[str, Any] | None] | None = None,
    estimate_cost: Callable[[], float] | None = None,
) -> AgentRun:
    """Run until the model finishes, the budget is spent, or progress stalls.

    ``state`` resumes a paused run; ``pause_before`` asks whether to stop before
    the next model call (manual mode pauses after every executed step).
    ``dispatcher`` is the single tool invocation point (validated arguments in,
    structured ToolResult out); the loop never touches ``spec.run``.
    """
    # on_message persists a provider-visible message in the durable transcript:
    # a tool answer is written under its call id before the next model call, and
    # a call the loop refuses to execute is answered as not executed, so the
    # history never ends with an unmatched tool_call. before_tool reports the
    # call the loop is about to execute (run_plan records its tool_call_id).
    record = journal or (lambda row: None)
    dispatcher = dispatcher or ToolDispatcher()
    state = state or LoopState()
    budget.steps = state.steps
    budget.spent_usd = state.spent_usd
    budget.tool_calls = state.tool_calls
    # Observations are never replayed: the transcript is the provider history,
    # and a resumed drive starts a new run of the loop.
    observations: list[str] = []
    previous_hash: str | None = state.previous_hash
    repeats = state.repeats
    idle = state.idle
    # One recovery prompt per run: a second no-progress step is terminal.
    nudged = False
    seen_outputs: set[str] = set()
    recent_hashes: deque[str] = deque(maxlen=max(2, 2 * max_repeats + 2))

    def answer(call_id: str | None, text: str) -> None:
        """Persist one tool answer before the next provider call."""
        if on_message is None or not call_id:
            return
        on_message([TranscriptEntry(role=TOOL, content=text, tool_call_id=call_id)])

    def snapshot() -> LoopState:
        state.steps = budget.steps
        state.spent_usd = budget.spent_usd
        state.tool_calls = budget.tool_calls
        state.previous_hash = previous_hash
        state.repeats = repeats
        state.idle = idle
        # A copy: a consumer (the drive's state sink, the run result) must not
        # observe later mutations of the live counters.
        return dataclasses.replace(state)

    def checkpoint() -> LoopState:
        """Persist the counters at a boundary (a crash keeps the budget spent)."""
        current = snapshot()
        if on_state is not None:
            on_state(current)
        return current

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
            state=checkpoint(),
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
                state=checkpoint(),
            )
        try:
            budget.check()
        except BudgetExceeded as exc:
            return stop(AgentStop.BUDGET, exc.reason)

        reserved = 0.0
        if estimate_cost is not None:
            # Reservation before the call: a second call cannot spend money the
            # first one may still consume. The actual cost settles below.
            try:
                reserved = budget.reserve(estimate_cost())
            except BudgetExceeded as exc:
                return stop(AgentStop.BUDGET, exc.reason)
        try:
            decision = decide(list(observations))
        except Exception as exc:  # a provider error must not lose the stop reason
            budget.settle(reserved, 0.0)
            return stop(AgentStop.ERROR, f"model call failed: {exc}")
        budget.settle(reserved, decision.cost_usd)
        budget.steps += 1

        if decision.final is not None:
            record(
                {
                    "kind": "step",
                    "action": "final",
                    "outcome": "ok",
                    "rationale": decision.thought,
                    "final": decision.final,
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
                state=checkpoint(),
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
            answer(decision.tool_call_id, f"{tool}: error: {exc}")
            observations.append(f"{tool}: error: {exc}")
            idle = 0
            continue

        action_hash = _action_hash(tool, decision.arguments)
        repeats = repeats + 1 if action_hash == previous_hash else 1
        previous_hash = action_hash
        recent_hashes.append(action_hash)
        repeated = recent_hashes.count(action_hash)
        if repeated > max_repeats:
            # The call is declared but will never run: answer it, or the
            # transcript ends with an unmatched tool_call and the next provider
            # request is rejected.
            answer(
                decision.tool_call_id,
                f"{tool}: not executed: the same action was repeated {repeated} times",
            )
            return stop(
                AgentStop.LOOP,
                f"the same action was repeated {repeated} times",
                inputs_hash=action_hash,
            )

        if before_tool is not None:
            before_tool(decision)
        if policy is not None:
            verdict = policy.check(spec, decision.arguments)
            if verdict.action is PolicyAction.DENY:
                # A floor is final: answer the call, tell the model why, and
                # let it choose another action. The tool never runs.
                text = f"{tool}: denied by policy: {'; '.join(verdict.findings)}"
                answer(decision.tool_call_id, text)
                record(
                    {
                        "kind": "tool_call",
                        "tool": tool,
                        "action": tool,
                        "inputs_hash": action_hash,
                        "rationale": decision.thought,
                        "arguments": dict(decision.arguments),
                        "observation": text,
                        "error_code": "effect_denied",
                        "outcome": "error",
                        "skill": skill,
                    }
                )
                observations.append(text)
                idle = 0
                continue
            if verdict.action is PolicyAction.ASK:
                if on_approval is None:
                    text = (
                        f"{tool}: requires operator approval, but no approval channel is configured"
                    )
                    answer(decision.tool_call_id, text)
                    observations.append(text)
                    idle = 0
                    continue
                payload = on_approval(decision, verdict) or {}
                # The runner persists the pending gate and catches this to end
                # the drive without answering the call: the approval resume
                # executes it once, with the operator's decision recorded.
                raise ApprovalRequired(payload)
        try:
            result = dispatcher.run(spec, decision.arguments)
        except QuestionRequired as question:
            # A question is a pause, not a result: the drive persists the gate
            # and answers this exact call on resume.
            raise QuestionRequired(question.questions, call_id=decision.tool_call_id) from question
        except Exception as exc:  # a tool bug is an observation, not a crash
            result = ToolResult(ok=False, error_code=TOOL_ERROR, error=f"{tool} failed: {exc}")
        if spill is not None:
            # A bounded preview travels in the transcript; the full text is an
            # artifact the model can read explicitly (Hermes tool budget).
            result = apply_output_budget(result, tool, spill=spill, default_chars=tool_result_chars)
        budget.charge_tool_call()
        observation = result.observation
        # Durable before the next provider call: a crash after the side effect
        # leaves an answered call, and a crash before it leaves an unanswered
        # one the session reconciles from the RunLedger.
        answer(decision.tool_call_id, f"{tool}: {observation}")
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
        checkpoint()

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
