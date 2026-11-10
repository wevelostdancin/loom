"""Research delegation policy: what a literature/database child may call.

The `delegate` tool (`loom/agent/subagent.py`) owns the one child loop; this
module owns the research mode's envelope. The parent conversation never sees the
child's raw tool traffic: only the synthesis comes back. A literature sweep or a
database lookup therefore does not grow the main context, and the child cannot
write files, run plans or ask the operator — its registry is built from
READ/NETWORK tools, plus the corpus attachment tool and (in Explore) the
sandboxed `run_python`.

Nesting is allowed, with a depth counter: a research child may delegate once
more (spec §9, depth ≤ 2), and the third level is refused with
`error_code="max_depth"` instead of running unbounded. A delegation from a
parent with no budget left is refused with `error_code="budget_exhausted"`
rather than started with an open cost gate (Budget's `0` means "unlimited").
"""

from __future__ import annotations

from collections.abc import Callable

from loom.agent.budget import Budget
from loom.agent.tools.base import ToolEffect, ToolRegistry

__all__ = [
    "CHILD_COMPUTE_TOOLS",
    "MAX_DEPTH",
    "MAX_STEPS_CAP",
    "NEVER_DELEGATED",
    "READ_ONLY_EFFECTS",
    "RESEARCH_SYSTEM",
    "child_budget",
    "research_registry",
]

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
#: "delegate" is here because a recon child's registry is built from the ROOT
#: registry, so it carries no depth of its own: letting it recurse would put no
#: bound on the nesting. Research delegation is different — its child registry
#: gets a depth-scoped instance (see `research_registry`) — and the rest mutate
#: durable state (memory, skills, todos) or block on an operator nobody is
#: waiting for while the parent believes it only read. "promote" declares READ
#: but records a HITL proposal: a recon child that inherited it could queue
#: human decisions the parent never asked for.
NEVER_DELEGATED = frozenset(
    {"delegate", "ask_user", "todo_write", "skill_write", "memory_add", "promote"}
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


def research_registry(
    parent: ToolRegistry,
    *,
    allowed: frozenset[str] | None = None,
    sources: list[str] | None = None,
    allow_compute: bool = False,
    nested: Callable[[ToolRegistry], None] | None = None,
) -> ToolRegistry:
    """The subset the research child may call (sources narrows it further).

    `nested` registers the depth-scoped delegation the child itself may use:
    a research child is allowed one more level, a plain one none at all.
    """
    child = ToolRegistry()
    wanted = set(sources) if sources else None
    for name, spec in parent.all().items():
        if name in NEVER_DELEGATED:
            continue
        if spec.effect not in READ_ONLY_EFFECTS and not (
            allow_compute and name in CHILD_COMPUTE_TOOLS
        ):
            continue
        if allowed is not None and name not in allowed:
            continue
        if wanted is not None and name not in wanted:
            continue
        child.register(spec)
    if nested is not None:
        nested(child)
    return child


def child_budget(budget_source: Callable[[], Budget | None] | None, max_steps: int) -> Budget:
    """The child's limits: what is LEFT of the parent budget.

    The child gets its own Budget object (the loop rewrites the counters of the
    one it is given), but its limits are the parent's remainder, so a delegation
    cannot multiply the ceiling by calling itself twice.

    Raises:
        BudgetExceeded: The parent has no room left. Budget reads a zero
            `max_usd` as "unlimited", so passing an exhausted remainder down
            would hand the child an open cost gate exactly when the session ran
            out of money; the delegation is refused instead.
    """
    limit = max(1, min(int(max_steps), MAX_STEPS_CAP))
    parent = budget_source() if budget_source is not None else None
    if parent is None:
        return Budget(max_steps=limit)
    # The parent's own gate decides whether anything is left (money, steps, tool
    # calls, wall clock). Raising here keeps the arithmetic below away from the
    # 0.0-means-unlimited sentinel.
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
