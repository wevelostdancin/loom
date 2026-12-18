"""Drive one session through the agent loop (docs/agent-auto.md §4).

This is the seam between the runtime (loop, tools, budget) and the durable
session (journal, SSE): the loop itself knows nothing about sqlite.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from loom.agent.budget import Budget
from loom.agent.guardrails import GuardrailConfig
from loom.agent.loop import AgentRun, LoopState, ModelDecision, ToolCallArgs, run_loop
from loom.agent.output import DEFAULT_TOOL_OUTPUT_CHARS, output_reference, spill_dir
from loom.agent.policy import EffectPolicy, PolicyDecision
from loom.agent.tools.base import ToolEffect, ToolRegistry
from loom.agent.tools.files import WorkspaceFiles
from loom.agent.transcript import MessageSink
from loom.events import EventBus
from loom.store import SessionStore

__all__ = ["Decider", "run_agent_session"]

#: The model (or a test double) the loop asks for its next step.
Decider = Callable[[list[str]], ModelDecision]

_JOURNAL_FIELDS = (
    "kind",
    "tool",
    "action",
    "inputs_hash",
    "rationale",
    "cost_usd",
    "outcome",
    "artifacts",
    "skill",
)

#: A tool output can be megabytes (a log tail); the live chain shows an excerpt,
#: while the model receives the budgeted observation (full text on disk).
_OBSERVATION_CHARS = 4_000

#: Effects whose calls are audited by their exact command: mutating or shell.
_AUDITED_EFFECTS = frozenset({ToolEffect.WRITE, ToolEffect.SHELL})

#: A mutating/shell call must leave its command in the durable journal: the
#: journal drops ``arguments``/``summary`` (see _JOURNAL_FIELDS), so the command
#: rides in the rationale as this structured line (journal_ptc precedent).
#: Keep the prefix in sync with loom.provenance.report, which renders these
#: lines in the Journal section.
_JOURNAL_COMMAND_PREFIX = "command: "

#: The structured facts a delegated run reports in ToolResult.data. The live
#: chain draws the subagent card (mode, step count, partial stop, the id a
#: continuation names) from them; anything else in data stays a journal fact.
_DELEGATE_FIELDS = ("delegate_id", "mode", "steps", "resumable", "partial", "stop")


def _delegate_facts(data: object) -> dict[str, Any] | None:
    """The subagent card's facts, or None for an ordinary tool call."""
    if not isinstance(data, Mapping):
        return None
    facts = {key: data[key] for key in _DELEGATE_FIELDS if key in data}
    return facts or None


def _clip(text: str) -> str:
    return text if len(text) <= _OBSERVATION_CHARS else text[:_OBSERVATION_CHARS] + "\n…"


def run_agent_session(
    *,
    store: SessionStore,
    events: EventBus,
    session_id: str,
    workspace: str | Path,
    budget: Budget,
    decider: Decider,
    registry: ToolRegistry | None = None,
    skill: str | None = None,
    state: LoopState | None = None,
    pause_before: Callable[[LoopState], bool] | None = None,
    should_stop: Callable[[], bool] | None = None,
    steer: Callable[[], Sequence[str]] | None = None,
    on_message: MessageSink | None = None,
    #: The turn's commentary before it acts. None publishes it on this
    #: session's event bus (the SPA renders it as the assistant's message).
    on_commentary: Callable[[str], None] | None = None,
    on_state: Callable[[LoopState], None] | None = None,
    before_tool: Callable[[ModelDecision], None] | None = None,
    tool_result_chars: int = DEFAULT_TOOL_OUTPUT_CHARS,
    guardrails: GuardrailConfig | None = None,
    policy: EffectPolicy | None = None,
    on_approval: Callable[[ModelDecision, PolicyDecision], dict[str, Any] | None] | None = None,
    estimate_cost: Callable[[], float] | None = None,
) -> AgentRun:
    """Run the loop for one session, journaling every decision as it happens.

    on_message is the durable transcript sink: the loop writes every tool answer
    through it before the next model call. on_state persists the counters and
    the deadline at each boundary; before_tool reports the call about to run.
    """
    workspace = Path(workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    tools = registry or ToolRegistry()
    if registry is None:
        WorkspaceFiles(workspace).register(tools)

    def spill(tool: str, text: str) -> str:
        """Write a full tool output into the workspace and return its reference.

        The artifact is the untruncated text: only the provider view is bounded,
        so a preview can always point back here.
        """
        directory = spill_dir(workspace)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / output_reference(tool, text)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(path)
        return path.relative_to(workspace).as_posix()

    def journal(row: dict[str, Any]) -> None:
        payload = {key: row[key] for key in _JOURNAL_FIELDS if key in row}
        tool = row.get("tool")
        effect = tools.effects().get(tool) if isinstance(tool, str) else None
        if effect in _AUDITED_EFFECTS:
            # The audit trail needs the exact command, not just the outcome.
            arguments = row.get("arguments") or {}
            command = (
                json.dumps(arguments, ensure_ascii=False)
                if arguments
                else str(row.get("summary") or "")
            )
            rationale = str(payload.get("rationale") or "").strip()
            payload["rationale"] = f"{rationale}\n{_JOURNAL_COMMAND_PREFIX}{command}".strip()
        store.record_decision(session_id, **payload)
        if row.get("kind") == "stop":
            # A stop is a gate or a terminal state, not a tool step: the
            # transcript already renders it as a HITL card / done / error, and a
            # phantom "step" row with no tool would add noise to the chain.
            return
        reasoning = row.get("rationale")
        events.publish(
            session_id,
            "agent_step",
            {
                "node": row.get("tool") or row.get("action"),
                "tool": row.get("tool"),
                "action": row.get("action"),
                "outcome": row.get("outcome"),
                "artifacts": row.get("artifacts", []),
                # The call this result answers: the SPA settles the row the
                # matching tool_started event opened, instead of adding a second.
                "call_id": row.get("call_id"),
                # The live chain (docs/agent-auto.md §11): the operator reads
                # the reasoning, the arguments and the observation of each step.
                "rationale": reasoning if isinstance(reasoning, str) else "",
                # Provider-side reasoning: the UI folds it into a collapsed
                # block, separate from what the model said before the call.
                "thinking": row.get("thinking") or "",
                "arguments": row.get("arguments") or {},
                "observation": _clip(row.get("observation") or ""),
                # Structured tool result (spec §4.11): the live chain shows the
                # same run/summary/error facts the journal and the model saw.
                # The decisions table stays unchanged; durable execution facts
                # belong to the RunLedger.
                "summary": row.get("summary") or "",
                # A delegated run's structured result: the chain renders a
                # subagent card (mode, steps, partial stop, continuation id)
                # instead of a slug row with a clipped task. Bounded on purpose:
                # no other tool's data can bloat the stream.
                "delegate": _delegate_facts(row.get("data")),
                "run_id": row.get("run_id"),
                "error_code": row.get("error_code"),
                "full_output": row.get("full_output"),
                # The final answer is a chat message, not a tool observation:
                # the transcript renders it as the assistant turn.
                "final": row.get("final"),
            },
        )

    def publish_commentary(text: str) -> None:
        """Publish the turn's words before its tools start (chat liveness).

        A model turn that calls tools speaks first ("посмотрю данные") and only
        then acts. Publishing that text as an assistant event keeps it on screen
        when the tool starts, instead of showing it after the batch returns.
        """
        events.publish(session_id, "assistant", {"text": text})

    def publish_tool_start(call: ToolCallArgs, thought: str, thinking: str) -> None:
        """Announce a call that is about to execute: its step shows while it runs."""
        events.publish(
            session_id,
            "tool_started",
            {
                "call_id": call.tool_call_id,
                "tool": call.tool,
                "arguments": dict(call.arguments),
                "rationale": thought,
                "thinking": thinking,
            },
        )

    def report_images(call_id: str, images: Sequence[Any]) -> None:
        """Hand the plots a tool drew to the decider, resolved against the workspace.

        The loop reports workspace-relative paths (that is what the files tool
        reads); the provider needs a real file, so the session resolves them
        here. A decider that cannot carry images (a test double, a scripted one)
        simply does not implement remember_images.
        """
        remember = getattr(decider, "remember_images", None)
        if remember is None:
            return
        resolved = tuple(
            (str((workspace / str(image.path)).resolve()), str(image.media_type))
            for image in images
        )
        remember(call_id, resolved)

    return run_loop(
        decide=decider,
        registry=tools,
        budget=budget,
        journal=journal,
        skill=skill,
        state=state,
        pause_before=pause_before,
        should_stop=should_stop,
        steer=steer,
        on_message=on_message,
        on_commentary=on_commentary or publish_commentary,
        on_tool_images=report_images,
        on_tool_start=publish_tool_start,
        on_state=on_state,
        before_tool=before_tool,
        spill=spill,
        tool_result_chars=tool_result_chars,
        guardrails=guardrails,
        policy=policy,
        on_approval=on_approval,
        estimate_cost=estimate_cost,
    )
