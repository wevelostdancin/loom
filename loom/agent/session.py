"""Drive one session through the agent loop (docs/agent-auto.md §4).

This is the seam between the runtime (loop, tools, budget) and the durable
session (journal, SSE): the loop itself knows nothing about sqlite.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from loom.agent.budget import Budget
from loom.agent.loop import AgentRun, LoopState, ModelDecision, run_loop
from loom.agent.tools.base import ToolRegistry
from loom.agent.tools.files import WorkspaceFiles
from loom.server.events import EventBus
from loom.server.store import SessionStore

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
) -> AgentRun:
    """Run the loop for one session, journaling every decision as it happens."""
    workspace = Path(workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    tools = registry or ToolRegistry()
    if registry is None:
        WorkspaceFiles(workspace).register(tools)

    def journal(row: dict[str, Any]) -> None:
        payload = {key: row[key] for key in _JOURNAL_FIELDS if key in row}
        store.record_decision(session_id, **payload)
        events.publish(
            session_id,
            "agent_step",
            {
                "node": row.get("tool") or row.get("action"),
                "tool": row.get("tool"),
                "action": row.get("action"),
                "outcome": row.get("outcome"),
                "artifacts": row.get("artifacts", []),
            },
        )

    return run_loop(
        decide=decider,
        registry=tools,
        budget=budget,
        journal=journal,
        skill=skill,
        state=state,
        pause_before=pause_before,
        should_stop=should_stop,
    )
