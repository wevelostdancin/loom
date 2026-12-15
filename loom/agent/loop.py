# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from loom.agent.budget import Budget, BudgetExceeded
from loom.agent.guardrails import (
    DEFAULT_GUARDRAILS,
    GuardrailAction,
    GuardrailConfig,
    Guardrails,
    GuardrailVerdict,
)
from loom.agent.output import DEFAULT_TOOL_OUTPUT_CHARS, apply_output_budget
from loom.agent.policy import ApprovalRequired, EffectPolicy, PolicyAction, PolicyDecision
from loom.agent.tools.ask import QuestionRequired
from loom.agent.tools.base import TOOL_ERROR, ToolDispatcher, ToolRegistry, ToolResult, ToolSpec
from loom.agent.transcript import TOOL, USER, TranscriptEntry

__all__ = [
    "MAX_PARALLEL_TOOL_CALLS",
    "PROMPT_PREFIX",
    "AgentRun",
    "AgentStop",
    "LoopState",
    "ModelDecision",
    "ToolCallArgs",
    "run_loop",
]

#: How many parallel_safe calls of one model turn may run at once (DSH-style
#: hybrid batches: parallel group -> exclusive barrier).
MAX_PARALLEL_TOOL_CALLS = 4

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
class ToolCallArgs:
    """One tool call the model declared in its turn."""

    tool: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    tool_call_id: str | None = None


@dataclass(frozen=True)
class ModelDecision:
    """One step: call a batch of tools with arguments, or finish with an answer.

    tool_calls is what the model declared; the loop executes the batch in
    parallel-safe groups with exclusive barriers between them. The single-call
    fields tool/arguments/tool_call_id are the deprecated shorthand a scripted
    decider may still use; when tool_calls is set they describe its first call.

    tool_call_id is the provider id of a declared call. A decider that sets it
    has already persisted the assistant turn (with every call it declared) in
    the durable transcript, so the loop writes each answer under its id and the
    session can reconcile an unanswered call from the RunLedger instead of
    executing it twice.
    """

    thought: str
    #: Provider-side reasoning behind this step, when the model exposes it. The
    #: UI folds it into a collapsed block, separate from what the model said.
    reasoning: str = ""
    tool: str | None = None
    arguments: Mapping[str, Any] = field(default_factory=dict)
    final: str | None = None
    cost_usd: float = 0.0
    tool_call_id: str | None = None
    tool_calls: tuple[ToolCallArgs, ...] = ()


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


def _declared_calls(decision: ModelDecision) -> list[ToolCallArgs]:
    """Every call of the turn: the batch, or the deprecated single call."""
    if decision.tool_calls:
        return list(decision.tool_calls)
    if decision.tool:
        return [
            ToolCallArgs(
                tool=decision.tool,
                arguments=dict(decision.arguments),
                tool_call_id=decision.tool_call_id,
            )
        ]
    return []


def _call_decision(decision: ModelDecision, call: ToolCallArgs) -> ModelDecision:
    """The per-call view hooks (before_tool, on_approval) receive: one call."""
    return ModelDecision(
        thought=decision.thought,
        tool=call.tool,
        arguments=dict(call.arguments),
        tool_call_id=call.tool_call_id,
    )


@dataclass
class _Turn:
    """Per-turn execution state: what is declared, answered, still pending."""

    calls: list[ToolCallArgs]
    thought: str = ""
    thinking: str = ""
    cost_usd: float = 0.0
    answered: set[str] = field(default_factory=set)
    #: A paused call (question/approval) keeps its answer for the resume.
    open_call: str | None = None
    #: parallel_safe calls collected for the next concurrent group.
    pending: list[tuple[ToolCallArgs, ToolSpec]] = field(default_factory=list)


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
    guardrails: GuardrailConfig | None = None,
    skill: str | None = None,
    state: LoopState | None = None,
    pause_before: Callable[[LoopState], bool] | None = None,
    should_stop: Callable[[], bool] | None = None,
    steer: Callable[[], Sequence[str]] | None = None,
    dispatcher: ToolDispatcher | None = None,
    on_message: Callable[[Sequence[TranscriptEntry]], None] | None = None,
    #: The turn's own words before it acts (commentary, not the final answer):
    #: called once per turn, before the first tool of its batch starts.
    on_commentary: Callable[[str], None] | None = None,
    #: Pictures a tool answer drew (ImageRef, workspace-relative). The caller
    #: resolves them and hands them to the provider on the next call.
    on_tool_images: Callable[[str, Sequence[Any]], None] | None = None,
    before_tool: Callable[[ModelDecision], None] | None = None,
    #: A call that is about to execute (call, thought, thinking): the step is
    #: shown while the tool works instead of appearing only when it returns.
    on_tool_start: Callable[[ToolCallArgs, str, str], None] | None = None,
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
    ``steer`` drains operator messages queued while the drive ran: each one is
    persisted as a user turn at the step boundary, before the next model call
    (spec §1.2), so the correction is durable history the model reads next.
    ``dispatcher`` is the single tool invocation point (validated arguments in,
    structured ToolResult out); the loop never touches ``spec.run``.
    ``guardrails`` is the profile's ladder (spec §5.4); None keeps the default.
    """
    # on_message persists a provider-visible message in the durable transcript:
    # a tool answer is written under its call id before the next model call, and
    # a call the loop refuses to execute is answered as not executed, so the
    # history never ends with an unmatched tool_call. before_tool reports the
    # call the loop is about to execute (run_plan records its tool_call_id).
    record = journal or (lambda row: None)
    dispatcher = dispatcher or ToolDispatcher()
    # The one tool invocation point of the whole loop, shared by the exclusive
    # path and the parallel pool. Kept as a lambda so the single dispatcher.run
    # call site stays lexically inside run_loop: the AST guard in
    # tests/test_agent_tool_contract.py counts those call sites.
    invoke = lambda spec, arguments: dispatcher.run(spec, arguments)  # noqa: E731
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
    # Whether the turn being executed produced a new artifact. The idle
    # ladder counts STEPS, so this is set by any fresh call and consumed once
    # per turn (declared here: turn_handle binds it with nonlocal).
    turn_fresh = False
    # One recovery prompt per run: a second no-progress step is terminal.
    nudged = False
    seen_outputs: set[str] = set()
    recent_hashes: deque[str] = deque(maxlen=max(2, 2 * max_repeats + 2))
    # The failure ladder of this run: warn once per class, halt at the
    # configured threshold, and re-arm the counters on a new artifact.
    guard = Guardrails.for_run(
        max_repeats=max_repeats,
        no_progress_window=no_progress_window,
        config=guardrails or DEFAULT_GUARDRAILS,
    )
    # The legacy `repeated > max_repeats` stop predates the ladder and stays the
    # earliest stop under the default thresholds. A profile whose ladder warns
    # later than that stop explicitly tolerates more repeats (free warns at 6),
    # so its floor moves with the ladder's halt instead of cutting the profile
    # off at the default max_repeats. A ladder that warns at the legacy stop
    # (smart/manual: warn_at == max_repeats) keeps the legacy threshold.
    repeat_floor = (
        max_repeats
        if guardrails is None or guardrails.repeated_action.warn_at <= max_repeats
        else max(max_repeats, guardrails.repeated_action.halt_at - 1)
    )
    # Set by a repeated-result halt inside a step; the loop stops at the next
    # boundary after answering every call of the batch.
    halted: GuardrailVerdict | None = None
    # Warnings are appended at the end of the turn: a batch that halts in the
    # same turn must not leave a steering observation behind.
    pending_warnings: list[GuardrailVerdict] = []
    # The last non-empty observation of the current step: the repeated-result
    # ladder counts steps, not calls, so one batch is observed once.
    step_observation = ""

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

    def drain_steer() -> None:
        """Persist the operator turns queued since the last boundary.

        Called at every step boundary and once more when the loop ends: a
        message that arrived during the final model call is still a turn the
        operator wrote, not something the session may forget.
        """
        if steer is None:
            return
        for text in steer():
            message = str(text).strip()
            if message and on_message is not None:
                on_message([TranscriptEntry(role=USER, content=message)])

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

    def turn_answer(turn: _Turn, call: ToolCallArgs, text: str) -> None:
        """Persist one tool answer before the next provider call."""
        if call.tool_call_id:
            turn.answered.add(call.tool_call_id)
        answer(call.tool_call_id, text)

    def turn_unexecuted(turn: _Turn, reason: str, keep: ToolCallArgs | None = None) -> None:
        """Answer every declared call that did not run: the history stays paired."""
        for call in turn.calls:
            if call is keep or not call.tool_call_id or call.tool_call_id in turn.answered:
                continue
            if call.tool_call_id == turn.open_call:
                continue
            turn_answer(turn, call, f"{call.tool}: not executed: {reason}")

    def turn_execute(call: ToolCallArgs, spec: ToolSpec) -> ToolResult | QuestionRequired:
        """One handler invocation; a tool bug is a result, never a crash."""
        try:
            return invoke(spec, call.arguments)
        except QuestionRequired as question:
            return question
        except Exception as exc:  # a tool bug is an observation, not a crash
            return ToolResult(ok=False, error_code=TOOL_ERROR, error=f"{call.tool} failed: {exc}")

    def turn_handle(turn: _Turn, call: ToolCallArgs, result: ToolResult) -> None:
        nonlocal halted, step_observation, turn_fresh
        if spill is not None:
            # A bounded preview travels in the transcript; the full text is an
            # artifact the model can read explicitly (Hermes tool budget).
            result = apply_output_budget(
                result, call.tool, spill=spill, default_chars=tool_result_chars
            )
        budget.charge_tool_call()
        if result.images and on_tool_images is not None and call.tool_call_id:
            # The picture is the observation for a plotting call: the model must
            # see the plot, not only the sentence "1 plot(s)".
            on_tool_images(call.tool_call_id, result.images)
        observation = result.observation
        # Durable before the next provider call: a crash after the side effect
        # leaves an answered call, and a crash before it leaves an unanswered
        # one the session reconciles from the RunLedger.
        turn_answer(turn, call, f"{call.tool}: {observation}")
        record(
            {
                "kind": "tool_call",
                "tool": call.tool,
                "action": call.tool,
                "call_id": call.tool_call_id,
                "inputs_hash": _action_hash(call.tool, call.arguments),
                # The UI shows the chain the way DSH does: why the step ran, what
                # it was given and what came back — not just the tool's name.
                "rationale": turn.thought,
                "thinking": turn.thinking,
                "arguments": dict(call.arguments),
                # Provider-visible text: the summary plus a reference to the
                # full output, never the full dump itself (spec §4.11).
                "observation": observation,
                "summary": result.summary,
                # The tool's structured result (a delegated run's mode, steps
                # and continuation id): the session turns it into the subagent
                # card. The decisions table ignores it (see _JOURNAL_FIELDS).
                "data": dict(result.data),
                "run_id": result.run_id,
                "error_code": result.error_code,
                "full_output": result.full_output,
                # The turn's price is recorded once, on the first call of the batch.
                "cost_usd": turn.cost_usd if call is turn.calls[0] else 0.0,
                "outcome": "ok" if result.ok else "error",
                "artifacts": list(result.artifacts),
                "skill": skill,
            }
        )
        observations.append(f"{call.tool}: {observation}")
        checkpoint()

        fresh_output = bool(result.ok and observation and observation not in seen_outputs)
        if observation:
            seen_outputs.add(observation)
        fresh = bool(result.artifacts or fresh_output)
        if fresh:
            # A new artifact is progress: the ladder re-arms its counters (the
            # once-per-run warning stays spent). The idle counter is a STEP
            # counter (docs/agent-auto.md §9): one fresh call marks the whole
            # turn as progress, and the increment happens once per turn, after
            # the batch, never per call.
            guard.reset(keep_action=_action_hash(call.tool, call.arguments))
            turn_fresh = True
        if observation:
            step_observation = observation

    def turn_flush(turn: _Turn) -> None:
        """Run the collected parallel group together; handle it in call order."""
        if not turn.pending:
            return
        group = list(turn.pending)
        turn.pending.clear()
        if len(group) == 1:
            outcomes = [turn_execute(*group[0])]
        else:
            with ThreadPoolExecutor(max_workers=MAX_PARALLEL_TOOL_CALLS) as pool:
                futures = [pool.submit(turn_execute, call, spec) for call, spec in group]
                outcomes = [future.result() for future in futures]
        question: tuple[ToolCallArgs, QuestionRequired] | None = None
        for (call, _spec), outcome in zip(group, outcomes, strict=True):
            if isinstance(outcome, QuestionRequired):
                if question is None:
                    question = (call, outcome)
                else:
                    # Only one question is resumed; the others are answered.
                    turn_answer(
                        turn,
                        call,
                        f"{call.tool}: not executed: the loop paused for another question",
                    )
                continue
            turn_handle(turn, call, outcome)
        if question is not None:
            call, required = question
            turn.open_call = call.tool_call_id
            turn_unexecuted(turn, "the loop is waiting for the operator's answer")
            raise QuestionRequired(required.questions, call_id=call.tool_call_id) from required

    while True:
        if should_stop is not None and should_stop():
            return stop(AgentStop.CANCELLED, "cancelled by the operator")
        if pause_before is not None and pause_before(snapshot()):
            record(
                {
                    "kind": "stop",
                    "action": "paused",
                    "outcome": "paused",
                    "rationale": "paused at the step boundary: waiting for the operator",
                }
            )
            return AgentRun(
                stop=AgentStop.PAUSED,
                reason="paused at the last step boundary",
                steps=budget.steps,
                observations=tuple(observations),
                state=checkpoint(),
            )
        try:
            budget.check()
        except BudgetExceeded as exc:
            return stop(AgentStop.BUDGET, exc.reason)

        # Steer (spec §1.2): messages the operator queued while the drive ran
        # become user turns here -- at the step boundary, before the next model
        # call -- so the history stays paired and the model reads the
        # correction in the order the operator wrote it.
        drain_steer()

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
            # The closing drain: a message the operator sent while this last
            # call was in flight is history, even though the model never reads
            # it in this turn.
            drain_steer()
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

        calls = _declared_calls(decision)
        if not calls:
            return stop(AgentStop.ERROR, "model asked for neither a tool nor a final answer")
        if on_commentary is not None and decision.thought.strip():
            # The turn's words belong to the conversation, not to the rationale
            # of a step published after its tools return: publish them now, so
            # the streamed text does not vanish when a tool call starts.
            on_commentary(decision.thought)

        # One model turn executes as consecutive parallel groups separated by
        # exclusive barriers (spec §2.1). Every guard applies to every call, and
        # every declared call is answered before the next provider call.
        turn = _Turn(
            calls=calls,
            thought=decision.thought,
            thinking=decision.reasoning,
            cost_usd=decision.cost_usd,
        )
        step_observation = ""
        # Whether any call of this turn produced a new artifact: the idle
        # ladder counts STEPS, so the counter moves once, after the batch.
        turn_fresh = False
        for call in turn.calls:
            if should_stop is not None and should_stop():
                # A stop mid-batch: what did not run is still answered.
                turn_unexecuted(turn, "cancelled by the operator")
                return stop(AgentStop.CANCELLED, "cancelled by the operator")
            # The repeat guard sees EVERY declared action, including one the
            # registry or the policy will refuse: an error path must not switch
            # loop detection off.
            action_hash = _action_hash(call.tool, call.arguments)
            repeats = repeats + 1 if action_hash == previous_hash else 1
            previous_hash = action_hash
            recent_hashes.append(action_hash)
            repeated = recent_hashes.count(action_hash)
            if repeated > repeat_floor:
                # The call is declared but will never run: answer it and the rest
                # of the batch, or the transcript ends with unmatched tool_calls
                # and the next provider request is rejected.
                turn_unexecuted(turn, "the loop stopped after a repeated action", keep=call)
                turn_answer(
                    turn,
                    call,
                    f"{call.tool}: not executed: the same action was repeated {repeated} times",
                )
                return stop(
                    AgentStop.LOOP,
                    f"the same action was repeated {repeated} times",
                    inputs_hash=action_hash,
                )
            # Warn once before the ladder's own halt. The ladder counts steps,
            # not calls: a batch of identical calls is one step, while the
            # legacy stop above still sees every call and stays the earliest
            # one under the default thresholds.
            action_verdict = guard.observe_action(action_hash) if call is turn.calls[0] else None
            if action_verdict is not None:
                if action_verdict.action is GuardrailAction.WARN:
                    pending_warnings.append(action_verdict)
                else:
                    turn_unexecuted(turn, "the loop stopped after a repeated action", keep=call)
                    turn_answer(
                        turn,
                        call,
                        f"{call.tool}: not executed: {action_verdict.reason}",
                    )
                    return stop(
                        AgentStop.LOOP,
                        action_verdict.reason,
                        inputs_hash=action_hash,
                    )
            try:
                spec = registry.get(call.tool)
            except KeyError as exc:
                # A hallucinated name is feedback, not a fatal error: the model can
                # correct itself, and the repeat guard bounds the attempts.
                record(
                    {
                        "kind": "tool_call",
                        "tool": call.tool,
                        "action": call.tool,
                        "call_id": call.tool_call_id,
                        "outcome": "error",
                        "rationale": str(exc),
                    }
                )
                turn_answer(turn, call, f"{call.tool}: error: {exc}")
                observations.append(f"{call.tool}: error: {exc}")
                # An error is no new artifact; the step-level counter is
                # updated once per turn, after the batch.
                continue
            if not spec.parallel_safe:
                # An exclusive call is a barrier: the parallel group before it
                # finishes first, then this call runs alone.
                turn_flush(turn)

            if before_tool is not None:
                before_tool(_call_decision(decision, call))
            if policy is not None:
                verdict = policy.check(spec, call.arguments)
                if verdict.action is PolicyAction.DENY:
                    # A floor is final: answer the call, tell the model why, and
                    # let it choose another action. The tool never runs.
                    text = f"{call.tool}: denied by policy: {'; '.join(verdict.findings)}"
                    turn_answer(turn, call, text)
                    record(
                        {
                            "kind": "tool_call",
                            "tool": call.tool,
                            "action": call.tool,
                            "call_id": call.tool_call_id,
                            "inputs_hash": action_hash,
                            "rationale": turn.thought,
                            "thinking": turn.thinking,
                            "arguments": dict(call.arguments),
                            "observation": text,
                            "error_code": "effect_denied",
                            "outcome": "error",
                            "skill": skill,
                        }
                    )
                    observations.append(text)
                    # A refused action is no new artifact; the step counter is
                    # updated once per turn, after the batch.
                    continue
                if verdict.action is PolicyAction.ASK:
                    if on_approval is None:
                        text = (
                            f"{call.tool}: requires operator approval, but no approval"
                            " channel is configured"
                        )
                        turn_answer(turn, call, text)
                        observations.append(text)
                        # A refused action is no new artifact; the step counter
                        # is updated once per turn, after the batch.
                        continue
                    # The calls declared before this one were collected for the
                    # next parallel group. They need no approval and are ordered
                    # before the pause, so run them now: a gate on one call must
                    # not throw away the work of its siblings (a live run lost
                    # literature/ncbi/glob calls exactly this way).
                    turn_flush(turn)
                    payload = on_approval(_call_decision(decision, call), verdict) or {}
                    # The runner persists the pending gate and catches this to end
                    # the drive without answering the call: the approval resume
                    # executes it once, with the operator's decision recorded.
                    turn.open_call = call.tool_call_id
                    turn_unexecuted(turn, "the step is waiting for operator approval")
                    raise ApprovalRequired(payload)
            if spec.parallel_safe:
                # Collected for the next concurrent group, dispatched at the
                # barrier: a stop before it keeps the calls unexecuted.
                if on_tool_start is not None:
                    # The step is on screen while the group runs, not only when
                    # its results land.
                    on_tool_start(call, turn.thought, turn.thinking)
                turn.pending.append((call, spec))
                continue
            if on_tool_start is not None:
                # A long call (a 47 s bash) shows nothing until it returns
                # unless the start is reported before the handler runs.
                on_tool_start(call, turn.thought, turn.thinking)
            outcome = turn_execute(call, spec)
            if isinstance(outcome, QuestionRequired):
                # Same rule as an approval pause: the parallel calls declared
                # before this one already have their order, so let them run.
                turn_flush(turn)
                # A question is a pause, not a result: the drive persists the
                # gate and answers this exact call on resume.
                turn.open_call = call.tool_call_id
                turn_unexecuted(turn, "the loop is waiting for the operator's answer")
                raise QuestionRequired(outcome.questions, call_id=call.tool_call_id) from outcome
            turn_handle(turn, call, outcome)
        turn_flush(turn)
        # One completed turn is one step: a turn whose every call failed (or
        # was refused) is one idle step, whatever the batch size.
        idle = 0 if turn_fresh else idle + 1
        result_verdict = guard.observe_result(step_observation)
        if result_verdict is not None:
            if result_verdict.action is GuardrailAction.WARN:
                pending_warnings.append(result_verdict)
            else:
                halted = result_verdict
        if halted is None:
            for warning in pending_warnings:
                observations.append(PROMPT_PREFIX + warning.reason)
        pending_warnings.clear()
        if halted is not None:
            return stop(AgentStop.LOOP, halted.reason)

        # The no-progress ladder: warn once before the recovery nudge, then
        # halt at its threshold (the legacy nudge/stop below stays the fallback
        # for a window shorter than the ladder's halt).
        progress_verdict = guard.observe_idle(idle)
        if progress_verdict is not None:
            if progress_verdict.action is GuardrailAction.WARN:
                observations.append(PROMPT_PREFIX + progress_verdict.reason)
            else:
                return stop(AgentStop.NO_PROGRESS, progress_verdict.reason)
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
