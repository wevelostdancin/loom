"""delegate_research: a bounded child loop with an isolated context (audit A7).

The parent conversation never sees the subagent's raw tool traffic: only the
synthesis comes back. A literature sweep or a data reconnaissance therefore does
not grow the main context, and the child cannot write files, run plans or ask
the operator — its registry is built from READ/NETWORK tools, plus the corpus
attachment tool and (in Explore) the sandboxed ``run_python``.

Nesting is allowed, with a depth counter: a research child may delegate once
more (spec §9, depth ≤ 2), and the third level is refused with
``error_code="max_depth"`` instead of running unbounded. A delegation from a
parent with no budget left is refused with ``error_code="budget_exhausted"``
rather than started with an open cost gate (Budget's ``0`` means "unlimited").
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from pydantic import Field

from loom.agent.budget import Budget, BudgetExceeded
from loom.agent.loop import run_loop
from loom.agent.model import ChatModelDecider
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec

__all__ = ["MAX_DEPTH", "RESEARCH_SYSTEM", "DelegateResearchArgs", "ResearchTools"]

#: Effects a research subagent may use: read-only sources and files.
READ_ONLY_EFFECTS = frozenset({ToolEffect.READ, ToolEffect.NETWORK})
#: Compute tools the Explore child may call although their effect is not read.
#:
#: "run_python" is the sandboxed REPL: it writes nothing outside the session
#: workspace, and §9 gives it to the Explore research child. "run_plan" stays
#: out — it is a plan execution, not a computation.
CHILD_COMPUTE_TOOLS = frozenset({"run_python"})
#: Tools that are never delegated even when their effect looks read-only.
#:
#: "subagent" is here because a plain subagent's child registry is built from
#: the ROOT registry, so it carries no depth of its own: letting it recurse
#: would put no bound on the nesting. Research delegation is different — its
#: child registry gets a depth-scoped instance (see ``_child_registry``) — and
#: the rest mutate durable state (memory, skills, todos) or block on an
#: operator nobody is waiting for while the parent believes it only read.
#: "promote" declares READ but records a HITL proposal: a recon child that
#: inherited it could queue human decisions the parent never asked for.
NEVER_DELEGATED = frozenset(
    {"subagent", "ask_user", "todo_write", "skill_write", "memory_add", "promote"}
)
#: Deepest allowed delegation: the root plus two nested research levels.
MAX_DEPTH = 2
#: Hard ceiling of one research run, whatever the model asked for.
MAX_STEPS_CAP = 12

RESEARCH_SYSTEM = (
    "You are a read-only research subagent. Use the available tools to answer "
    "the task with evidence. Never write files, never run a plan, never ask the "
    "user. An abstract rarely carries the numbers a design decision needs: when "
    "the task asks how a study was done, read the full text "
    "(literature action=fulltext with the PMC id) and report the concrete "
    "parameters -- library preparation, sequencing depth, replicates, "
    "thresholds, software versions -- each next to the section it came from. "
    "Before you answer, record what you found in the corpus with corpus_add: a "
    "claim always names the paper and the locator of its quote. "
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
        budget_source: Callable[[], Budget | None] | None = None,
        depth: int = 0,
        allow_compute: bool = False,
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
        # The session budget, read lazily: the child spends what is LEFT of it
        # and charges its steps and dollars back into the same counters.
        self._budget_source = budget_source
        # How many delegations separate this tool from the root drive.
        self._depth = max(0, int(depth))
        # Explore (the free preset) hands the child the sandboxed run_python;
        # the asking presets keep the read-only registry they always had.
        self._allow_compute = allow_compute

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

    def _child_registry(
        self, sources: list[str] | None, *, budget: Budget | None = None
    ) -> ToolRegistry:
        """The subset the child may call (sources narrows it further).

        ``budget`` is the budget of the run this registry belongs to: a nested
        delegation spends from it and charges back into it.
        """
        child = ToolRegistry()
        wanted = set(sources) if sources else None
        available = self._registry.all()
        for name, spec in available.items():
            if name in NEVER_DELEGATED or name == "delegate_research":
                continue
            if spec.effect not in READ_ONLY_EFFECTS and not (
                self._allow_compute and name in CHILD_COMPUTE_TOOLS
            ):
                continue
            if self._allowed is not None and name not in self._allowed:
                continue
            if wanted is not None and name not in wanted:
                continue
            child.register(spec)
        # Nesting: the child sees a delegate_research one level deeper, not the
        # instance this drive holds. Only when this drive actually exposes the
        # tool and the caller did not narrow it away.
        exposes = "delegate_research" in available
        selected = (wanted is None or "delegate_research" in wanted) and (
            self._allowed is None or "delegate_research" in self._allowed
        )
        if exposes and selected:
            self._nested(child, budget).register(child)
        return child

    def _nested(self, registry: ToolRegistry, budget: Budget | None) -> ResearchTools:
        """The same tool one level deeper, bound to the child's own registry."""
        return ResearchTools(
            model_factory=self._model_factory,
            registry=registry,
            cost_of=self._cost_of,
            on_usage=self._on_usage,
            max_steps=self._max_steps,
            allowed=self._allowed,
            should_stop=self._should_stop,
            # A nested run spends what is LEFT of this run's budget and charges
            # back into it; this run then charges the session.
            budget_source=(lambda: budget) if budget is not None else self._budget_source,
            depth=self._depth + 1,
            allow_compute=self._allow_compute,
        )

    def _child_budget(self, max_steps: int) -> Budget:
        """The child's limits: what is LEFT of the parent budget.

        The child gets its own Budget object (the loop rewrites the counters of
        the one it is given), but its limits are the parent's remainder, so a
        delegation cannot multiply the ceiling by calling itself twice.

        Raises:
            BudgetExceeded: The parent has no room left. Budget reads a zero
                ``max_usd`` as "unlimited", so passing an exhausted remainder
                down would hand the child an open cost gate exactly when the
                session ran out of money; the delegation is refused instead.

        """
        limit = max(1, min(int(max_steps), MAX_STEPS_CAP))
        parent = self._budget_source() if self._budget_source is not None else None
        if parent is None:
            return Budget(max_steps=limit)
        # The parent's own gate decides whether anything is left (money, steps,
        # tool calls, wall clock). Raising here keeps the arithmetic below
        # away from the 0.0-means-unlimited sentinel.
        parent.check()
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

    def delegate(self, args: Mapping[str, Any]) -> ToolResult:
        """Run the child loop and return its synthesis as one observation."""
        task = str(args.get("task") or "").strip()
        if not task:
            return ToolResult(ok=False, error="delegate_research: task is required")
        if self._depth >= MAX_DEPTH:
            return ToolResult(
                ok=False,
                error_code="max_depth",
                error=(
                    "delegate_research: nesting is limited to "
                    f"{MAX_DEPTH} levels; this run is already at level {self._depth}"
                ),
                data={"depth": self._depth},
            )
        max_steps = min(int(args.get("max_steps") or self._max_steps), MAX_STEPS_CAP)
        try:
            budget = self._child_budget(max_steps)
        except BudgetExceeded as exc:
            # An exhausted parent refuses the delegation: the child would run
            # with no cost gate otherwise (Budget's 0.0 is "unlimited").
            return ToolResult(
                ok=False,
                error_code="budget_exhausted",
                error=f"delegate_research refused: {exc.reason}",
            )
        sources = args.get("sources")
        child = self._child_registry(
            list(sources) if isinstance(sources, list) else None, budget=budget
        )
        if not child.all():
            return ToolResult(
                ok=False, error="delegate_research: no read-only tools are available to delegate"
            )
        decider = ChatModelDecider(
            self._model_factory(),
            task=task,
            tools=child.specs(),
            system=RESEARCH_SYSTEM,
            cost_of=self._cost_of,
            on_usage=self._on_usage,
        )
        parent = self._budget_source() if self._budget_source is not None else None
        try:
            run = run_loop(
                decide=decider.decide,
                registry=child,
                budget=budget,
                should_stop=self._should_stop,
            )
        finally:
            # The child's usage is the session's usage: a delegation must not
            # hand the parent a fresh ceiling (spec §9).
            if parent is not None:
                parent.steps += budget.steps
                parent.spent_usd += budget.spent_usd
                parent.tool_calls += budget.tool_calls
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
