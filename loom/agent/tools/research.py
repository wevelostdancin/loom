# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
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
    "CRITIC_ALLOWED",
    "CRITIC_SYSTEM",
    "MAX_DEPTH",
    "MAX_STEPS_CAP",
    "NEVER_DELEGATED",
    "READ_ONLY_EFFECTS",
    "RESEARCH_SYSTEM",
    "child_budget",
    "critic_registry",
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
#: Hard ceiling of one research run, whatever the model asked for. 12 steps
#: could not read one paper's full text and record its claims (search + 2-3
#: section reads + 2 corpus writes already exhausts it), so a real literature
#: sweep needs room; the per-run budget and the wall clock still bound it.
MAX_STEPS_CAP = 24

#: Tools a cold-context critic may use: read the evidence, recompute a number,
#: look up the test — never write files, run plans, close hypotheses or ask a
#: human. run_python is here because a critic that cannot recompute a p-value
#: can only repeat what the author said.
CRITIC_ALLOWED = frozenset(
    {
        "read_file",
        "list_dir",
        "glob",
        "grep",
        "notebook_read",
        "read_run",
        "read_job",
        "corpus_list",
        "literature",
        "ncbi",
        "uniprot",
        "ensembl",
        "pdb",
        "kegg",
        "data_sources",
        "enrichment",
        "gene_identity",
        "memory_search",
        "skill",
        "run_python",
    }
)

CRITIC_SYSTEM = (
    "You are an independent statistical reviewer with a cold context. You did "
    "not run this analysis and you owe its author nothing. You receive a "
    "hypothesis, the code that tested it and the numbers it produced. Your one "
    "job is to find what would make the claim false or unsupported. Check, in "
    "this order: (1) is the contrast what the claim says (baseline group, sign "
    "of log2FC, treated vs control); (2) is the test appropriate and is n the "
    "number of independent units (pseudoreplication, paired vs unpaired); (3) "
    "is there multiplicity correction (FDR/padj) and what survives it; (4) was "
    "a confounder or batch effect checked, and could it explain the effect; "
    "(5) is there a negative control or null model; (6) does the code leak "
    "information across train/test or filter on the outcome. Recompute what "
    "you can with run_python: a p-value you did not check is a claim you "
    "repeat. Then write FINDINGS (each with what is wrong and the concrete "
    "fix), then the checks you ran and the ones you could not run, and end "
    "with one final line: VERDICT: PASS when the statistics and the code "
    "support the claim, VERDICT: FAIL when they do not. Never invent a "
    "number; say what is missing instead."
)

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


def critic_registry(
    parent: ToolRegistry,
    *,
    nested: Callable[[ToolRegistry], None] | None = None,
) -> ToolRegistry:
    """The cold-context critic's envelope: read the evidence and recompute it.

    The critic is deliberately not the research child: it gets no corpus
    writes and no plan execution, so it cannot "fix" the analysis it reviews.
    run_python is allowed because a reviewer that cannot recompute a p-value
    can only restate the author's claim.
    """
    return research_registry(parent, allowed=CRITIC_ALLOWED, allow_compute=True, nested=nested)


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
