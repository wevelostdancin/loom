"""delegate_research: a read-only child loop with an isolated context (audit A7).

The parent conversation never sees the subagent's raw tool traffic: only the
synthesis comes back. A literature sweep or a data reconnaissance therefore does
not grow the main context, and the child cannot write files, run plans or ask
the operator — its registry is built from READ/NETWORK tools only.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from pydantic import Field

from loom.agent.budget import Budget
from loom.agent.loop import run_loop
from loom.agent.model import ChatModelDecider
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec

__all__ = ["RESEARCH_SYSTEM", "DelegateResearchArgs", "ResearchTools"]

#: Effects a research subagent may use: read-only sources and files.
READ_ONLY_EFFECTS = frozenset({ToolEffect.READ, ToolEffect.NETWORK})
#: Tools that are never delegated even when their effect looks read-only.
#:
#: "subagent" and "memory_add" are here for the same reason as
#: "delegate_research": a delegated run must not delegate again (the depth
#: would be unbounded, every level with its own budget), and it must not write
#: durable memories while the parent believes it only read. "promote" declares
#: READ but records a proposal that waits for the operator: a recon child that
#: inherited it could queue human decisions the parent never asked for.
NEVER_DELEGATED = frozenset(
    {
        "delegate_research",
        "subagent",
        "ask_user",
        "todo_write",
        "skill_write",
        "memory_add",
        "promote",
    }
)

RESEARCH_SYSTEM = (
    "You are a read-only research subagent. Use the available tools to answer "
    "the task with evidence. Never write files, never run a plan, never ask the "
    "user. An abstract rarely carries the numbers a design decision needs: when "
    "the task asks how a study was done, read the full text "
    "(literature action=fulltext with the PMC id) and report the concrete "
    "parameters -- library preparation, sequencing depth, replicates, "
    "thresholds, software versions -- each next to the section it came from. "
    "Finish with a compact synthesis: the answer, the key facts and numbers, "
    "and the source identifiers (accessions, DOIs, PMC ids) you used."
)


class DelegateResearchArgs(ToolArgs):
    """One delegated research task."""

    task: str = Field(min_length=1, max_length=8000)
    sources: list[str] | None = None
    max_steps: int = Field(default=6, ge=1, le=12)


class ResearchTools:
    """The delegate_research tool bound to one parent registry and model factory."""

    def __init__(
        self,
        *,
        model_factory: Callable[[], Any],
        registry: ToolRegistry,
        cost_of: Callable[[Mapping[str, Any] | None], float] | None = None,
        on_usage: Callable[[Mapping[str, Any] | None], None] | None = None,
        max_steps: int = 6,
        allowed: frozenset[str] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> None:
        self._model_factory = model_factory
        self._registry = registry
        self._cost_of = cost_of
        self._on_usage = on_usage
        self._max_steps = max_steps
        self._allowed = allowed
        # The session's cancellation: a research child must not outlive the
        # session that started it, the same guarantee the general subagent has.
        self._should_stop = should_stop

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="delegate_research",
                description=(
                    "Delegate a read-only research task (literature, database lookups, "
                    "file inspection) to an isolated subagent. Its raw tool traffic "
                    "never enters this conversation: only the synthesis comes back."
                ),
                effect=ToolEffect.READ,
                args_model=DelegateResearchArgs,
                run=self.delegate,
                # One child loop at a time: never nest research runs in parallel.
                parallel_safe=False,
            )
        )

    def _child_registry(self, sources: list[str] | None) -> ToolRegistry:
        """The read-only subset the child may call (sources narrows it further)."""
        child = ToolRegistry()
        wanted = set(sources) if sources else None
        for name, spec in self._registry.all().items():
            if name in NEVER_DELEGATED or spec.effect not in READ_ONLY_EFFECTS:
                continue
            if self._allowed is not None and name not in self._allowed:
                continue
            if wanted is not None and name not in wanted:
                continue
            child.register(spec)
        return child

    def delegate(self, args: Mapping[str, Any]) -> ToolResult:
        """Run the child loop and return its synthesis as one observation."""
        task = str(args.get("task") or "").strip()
        if not task:
            return ToolResult(ok=False, error="delegate_research: task is required")
        sources = args.get("sources")
        child = self._child_registry(list(sources) if isinstance(sources, list) else None)
        if not child.all():
            return ToolResult(
                ok=False, error="delegate_research: no read-only tools are available to delegate"
            )
        max_steps = min(int(args.get("max_steps") or self._max_steps), 12)
        decider = ChatModelDecider(
            self._model_factory(),
            task=task,
            tools=child.specs(),
            system=RESEARCH_SYSTEM,
            cost_of=self._cost_of,
            on_usage=self._on_usage,
        )
        run = run_loop(
            decide=decider.decide,
            registry=child,
            budget=Budget(max_steps=max_steps),
            should_stop=self._should_stop,
        )
        if run.stop.value != "final" or not run.final:
            return ToolResult(
                ok=False,
                error=f"delegate_research stopped: {run.stop.value} ({run.reason})",
                data={"steps": run.steps},
            )
        return ToolResult(
            ok=True,
            output=run.final,
            summary=f"research: {run.steps} steps",
            data={"steps": run.steps, "tools": sorted(child.all())},
        )
