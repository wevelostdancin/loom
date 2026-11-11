"""Task tools: the todo card and background job polling (Task 6a).

``todo_write(items)`` keeps the session's todo list in the todo_state fact
(the GET /sessions/{id}/todos projection reads the same fact), and
``read_job(id)`` reports one background job of the process-local registry
([loom/agent/jobs.py](loom/agent/jobs.py)).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import Field

from loom.agent.jobs import JobRegistry
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec

__all__ = ["ReadJobArgs", "TaskTools", "TodoItem", "TodoWriteArgs"]


class TodoItem(ToolArgs):
    text: str = Field(min_length=1, max_length=2000)
    #: in_progress is the item the agent is on right now; only done counts as closed.
    status: Literal["pending", "in_progress", "done"]


class TodoWriteArgs(ToolArgs):
    items: list[TodoItem] = Field(max_length=100)


class ReadJobArgs(ToolArgs):
    id: str = Field(min_length=1)


class TaskTools:
    """todo_write + read_job, bound to one session's store row and job registry."""

    def __init__(self, *, store: Any, session_id: str, jobs: JobRegistry) -> None:
        self._store = store
        self._session_id = session_id
        self._jobs = jobs

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="todo_write",
                description=(
                    "Replace the session's todo list. Each item: text and status "
                    "('pending', 'in_progress' or 'done'). The list is shown to the "
                    "operator as a card."
                ),
                # Store bookkeeping, not a filesystem write: the policy's WRITE
                # rule is path-based (the ask_user precedent). The mutation
                # semantics live in parallel_safe=False (exclusive barrier).
                effect=ToolEffect.READ,
                args_model=TodoWriteArgs,
                run=self.write_todos,
                parallel_safe=False,
            )
        )
        registry.register(
            ToolSpec(
                name="read_job",
                description=(
                    "Poll one background job started by bash(background=true): "
                    "status ('running'|'done'|'failed'), exit_code and the output tail."
                ),
                effect=ToolEffect.READ,
                args_model=ReadJobArgs,
                run=self.read_job,
                parallel_safe=True,
            )
        )

    def write_todos(self, args: Mapping[str, Any]) -> ToolResult:
        """Persist the whole list as one todo_state fact revision."""
        items = [
            {"text": str(item["text"]).strip(), "status": str(item["status"])}
            for item in args.get("items") or []
        ]
        self._store.set_fact(self._session_id, "todo_state", {"items": items})
        done = sum(1 for item in items if item["status"] == "done")
        return ToolResult(
            ok=True,
            summary=f"todo_write: {len(items)} items ({done} done)",
            data={"items": items},
        )

    def read_job(self, args: Mapping[str, Any]) -> ToolResult:
        """One job's structured status as JSON for the model."""
        job_id = str(args.get("id") or "").strip()
        status = self._jobs.status(job_id)
        if status is None:
            return ToolResult(ok=False, error=f"read_job: unknown job {job_id!r}")
        return ToolResult(
            ok=True,
            output=json.dumps(status, ensure_ascii=False),
            data=status,
        )
