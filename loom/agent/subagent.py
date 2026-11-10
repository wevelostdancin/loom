"""Delegated exploration: one isolated loop that returns only its answer.

Reconnaissance is the work that ruins a main transcript: forty FASTQ files,
three metadata tables with broken headers, a reference of unknown build. The
parent needs the conclusion, not the forty reads that produced it.

A subagent runs the same bounded loop as the parent, on a narrower registry,
with its own budget and its own transcript, and returns the final answer plus
a step count. The parent keeps a clean context and a small bill; the durable
transcript of the session never grows by the delegated reads.

The subset is built from the parent registry: read-only effects only, and a
deny-list for the tools a delegated run must never reach (compute, another
subagent, an operator question nobody is waiting for, and the write-shaped
tools that declare a read effect).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import Field

from loom.agent.budget import Budget
from loom.agent.loop import AgentRun, AgentStop, ModelDecision, run_loop
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.agent.tools.research import NEVER_DELEGATED

__all__ = [
    "FORBIDDEN_TOOLS",
    "SubagentArgs",
    "SubagentResult",
    "SubagentTool",
    "run_subagent",
    "subagent_registry",
]

#: Tools a delegated run may never call.
#:
#: The shared part is literally the research deny-list (``NEVER_DELEGATED``),
#: so the two cannot drift: a name added there is forbidden here too. On top of
#: it, this registry keeps what a plain subagent cannot bound or must not do:
#: run_plan/run_python spend compute or run code, delegate_research would be
#: copied from the ROOT registry without a depth of its own (unbounded nesting),
#: and write_file/edit_file mutate the workspace while declaring a read effect.
FORBIDDEN_TOOLS = frozenset(
    {
        *NEVER_DELEGATED,
        "run_plan",
        "run_python",
        # Research delegation carries a depth counter; a plain subagent's child
        # registry is built from the root registry and carries none.
        "delegate_research",
        # corpus_add writes durable entities/audit facts: a plain subagent is a
        # read-only recon run and must not mutate the corpus.
        "corpus_add",
        "write_file",
        "edit_file",
    }
)

#: Characters of the delegated answer kept in the parent observation.
MAX_ANSWER_CHARS = 8_000
#: Hard ceiling of one delegated run, whatever the model asked for.
MAX_STEPS_CAP = 12


@dataclass(frozen=True)
class SubagentResult:
    """What one delegated run produced."""

    ok: bool
    final: str | None
    steps: int
    stop: str
    error: str | None = None


def subagent_registry(parent: ToolRegistry) -> ToolRegistry:
    """A read-only subset of ``parent`` for one delegated run.

    The subset is a copy: registering into it never touches the parent, and
    the parent keeps seeing the tools it registered.
    """
    subset = ToolRegistry()
    for name, spec in parent.all().items():
        if name in FORBIDDEN_TOOLS or spec.effect is not ToolEffect.READ:
            continue
        subset.register(spec)
    return subset


def run_subagent(
    *,
    registry: ToolRegistry,
    decide: Callable[[list[str]], ModelDecision],
    max_steps: int = 8,
    budget: Budget | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> SubagentResult:
    """Run one delegated loop to its answer and map it to a result.

    The budget is the subagent's own object — the loop rewrites the counters of
    the budget it is given, so sharing the parent's would reset them — but it
    is derived FROM the parent: the caller passes a child budget holding the
    remaining steps, the remaining dollars and the same wall-clock deadline.
    should_stop is the parent's cancellation: a delegated run must not outlive
    the session that started it.
    """
    run: AgentRun = run_loop(
        decide=decide,
        registry=registry,
        budget=budget or Budget(max_steps=max(1, min(int(max_steps), MAX_STEPS_CAP))),
        should_stop=should_stop,
    )
    final = (run.final or "").strip()
    if len(final) > MAX_ANSWER_CHARS:
        # A silently shortened report reads as a complete one.
        final = final[:MAX_ANSWER_CHARS] + "\n[… truncated]"
    ok = run.stop is AgentStop.FINAL and bool(final)
    return SubagentResult(
        ok=ok,
        final=final or None,
        steps=run.steps,
        stop=run.stop.value,
        error=None if ok else (run.reason or "the delegated run produced no answer"),
    )


class SubagentArgs(ToolArgs):
    task: str
    #: The model may ask for a longer run, but never an unbounded one: an
    #: argument without a ceiling lets a delegation spend the whole session.
    max_steps: int = Field(default=8, ge=1, le=12)


#: A decider factory: task + the subset registry -> the loop's decide callable.
DeciderFactory = Callable[[str, ToolRegistry], Callable[[list[str]], ModelDecision]]


class SubagentTool:
    """The ``subagent`` tool: delegate reconnaissance, get a summary back."""

    def __init__(
        self,
        *,
        parent: ToolRegistry,
        factory: DeciderFactory,
        budget_source: Callable[[], Budget | None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> None:
        self._parent = parent
        self._factory = factory
        # The session budget, read lazily: the tool is registered before the
        # drive builds its budget, and the child spends from what is left of
        # it rather than from a fresh copy of the ceiling.
        self._budget_source = budget_source
        self._should_stop = should_stop

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="subagent",
                description=(
                    "Delegate reconnaissance to an isolated read-only agent and get "
                    "only its conclusion back. Use it to inspect a large or messy "
                    "dataset (many files, unknown headers) without spending this "
                    "transcript on the reads; it cannot run pipelines or code."
                ),
                # A delegation reads data and returns text: it never mutates the
                # workspace, and it must not run in parallel with a mutating call.
                effect=ToolEffect.READ,
                args_model=SubagentArgs,
                run=self.run,
                parallel_safe=False,
            )
        )

    def _child_budget(self, max_steps: int) -> Budget:
        """The delegated run's budget: what is LEFT of the session's.

        The child gets its own Budget object (the loop rewrites counters of
        the one it is given), but its limits are the parent's remainder, so a
        delegation cannot multiply the ceiling by calling itself twice.
        """
        limit = max(1, min(int(max_steps), MAX_STEPS_CAP))
        parent = self._budget_source() if self._budget_source is not None else None
        if parent is None:
            return Budget(max_steps=limit)
        if parent.max_steps > 0:
            limit = max(1, min(limit, parent.max_steps - parent.steps))
        remaining_usd = 0.0
        if parent.max_usd > 0:
            remaining_usd = max(0.0, parent.max_usd - parent.spent_usd)
        return Budget(
            max_steps=limit,
            max_usd=remaining_usd,
            max_wall_minutes=parent.max_wall_minutes,
            absolute_deadline_epoch=parent.absolute_deadline_epoch,
        )

    def run(self, args: Any) -> ToolResult:
        task = str(args.get("task") or "").strip()
        if not task:
            return ToolResult(ok=False, error="task is required")
        registry = subagent_registry(self._parent)
        if not registry.all():
            return ToolResult(
                ok=False,
                error="no read-only tools are available for a delegated run",
            )
        try:
            decide = self._factory(task, registry)
        except Exception as exc:  # a factory that cannot build costs the hint
            return ToolResult(ok=False, error=f"cannot start a subagent: {exc}")
        result = run_subagent(
            registry=registry,
            decide=decide,
            max_steps=int(args.get("max_steps") or 8),
            budget=self._child_budget(int(args.get("max_steps") or 8)),
            should_stop=self._should_stop,
        )
        summary = f"subagent: {result.steps} step(s), {result.stop}"
        if not result.ok:
            return ToolResult(
                ok=False,
                error=result.error or "the delegated run failed",
                summary=summary,
            )
        return ToolResult(
            ok=True,
            output=result.final or "",
            summary=summary,
            data={"steps": result.steps, "stop": result.stop},
        )
