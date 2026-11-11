"""Delegated exploration: one isolated loop that returns only its answer.

Reconnaissance is the work that ruins a main transcript: forty FASTQ files,
three metadata tables with broken headers, a reference of unknown build. The
parent needs the conclusion, not the forty reads that produced it. Literature
and database sweeps are the same shape: the parent wants the synthesis, not
the page fetch.

`delegate(task, mode)` is the one tool for both:

- `recon` — a read-only subset of the parent registry (read/network effects
  only) and the session model bound to its own history;
- `research` — the literature/database envelope of
  `loom/agent/tools/research.py`: the corpus attachment tool, the sandboxed
  `run_python` in Explore, the research prompt and one more nesting level.

Either way the child runs the same bounded loop as the parent, with its own
budget and its own transcript, and returns the final answer plus a step count.
The parent keeps a clean context and a small bill; the durable transcript of
the session never grows by the delegated reads.

A child cut off by its own budget, its guardrails or its repeat limit did work
the parent paid for: such a run returns the last observations it gathered,
loudly labelled partial, instead of a bare "stopped" line with nothing in it.

The recon subset carries a deny-list for the tools a delegated run must never
reach (compute, another delegation, an operator question nobody is waiting
for, and the write-shaped tools that declare a read effect).
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import Field

from loom.agent.budget import Budget, BudgetExceeded
from loom.agent.loop import PROMPT_PREFIX, AgentRun, AgentStop, ModelDecision, run_loop
from loom.agent.model import ChatModelDecider
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.agent.tools.research import (
    CRITIC_SYSTEM,
    MAX_DEPTH,
    MAX_STEPS_CAP,
    NEVER_DELEGATED,
    RESEARCH_SYSTEM,
    child_budget,
    critic_registry,
    research_registry,
)
from loom.agent.transcript import TranscriptEntry

__all__ = [
    "FORBIDDEN_TOOLS",
    "PARTIAL_STOPS",
    "DelegateArgs",
    "DelegateTool",
    "SubagentResult",
    "partial_report",
    "run_subagent",
    "subagent_registry",
]

#: Tools a delegated recon run may never call.
#:
#: The shared part is literally the research deny-list (`NEVER_DELEGATED`), so
#: the two modes cannot drift: a name added there is forbidden here too. On top
#: of it, this registry keeps what a recon child cannot bound or must not do:
#: run_plan/run_python spend compute or run code, corpus_add writes durable
#: entities/audit facts, and write_file/edit_file mutate the workspace while
#: declaring a read effect.
FORBIDDEN_TOOLS = frozenset(
    {
        *NEVER_DELEGATED,
        "run_plan",
        "corpus_add",
        "write_file",
        "edit_file",
    }
)

#: Compute a recon child may use although its effect is not READ.
#:
#: "Inspect the dirty data" without pandas/duckdb/pysam is reading raw headers
#: blind: run_python is the sandboxed REPL (read-only data roots, writes only
#: inside the session workspace, no network, no subprocesses), so it cannot
#: widen the recon envelope beyond the workspace the parent already owns.
RECON_COMPUTE_TOOLS = frozenset({"run_python"})

#: Characters of the delegated answer kept in the parent observation.
MAX_ANSWER_CHARS = 8_000

#: Stops that mean "cut off", not "failed": the child gathered evidence and the
#: parent gets it, labelled partial. An error or a cancellation stays a plain
#: failure -- there is nothing to hand over.
PARTIAL_STOPS = frozenset({AgentStop.BUDGET, AgentStop.NO_PROGRESS, AgentStop.LOOP})

#: A partial result carries the last observations, each clipped: enough for the
#: parent to act on, never the whole child transcript.
PARTIAL_OBSERVATIONS = 5
PARTIAL_OBSERVATION_CHARS = 400


@dataclass(frozen=True)
class SubagentResult:
    """What one delegated run produced."""

    ok: bool
    final: str | None
    steps: int
    stop: str
    error: str | None = None
    #: The run was cut off (budget, guardrails, repeat limit), not failed: the
    #: findings below are what it gathered before the stop.
    partial: bool = False
    #: The bounded excerpt a partial result carries (empty for a clean answer).
    findings: str = ""


def _stamping_sink() -> Callable[[Sequence[TranscriptEntry]], None]:
    """Give an in-memory child transcript the seqs compaction must be able to name.

    The durable session transcript gets its seq from the store; a delegated
    child has no store row, so every entry would carry seq 0 and compaction
    would refuse the range ("a transcript without durable seqs cannot record a
    covered range"). A monotonic counter keeps the same invariant for the
    child's provider view without pretending those seqs are durable.
    """
    counter = itertools.count(1)

    def sink(group: Sequence[TranscriptEntry]) -> None:
        for entry in group:
            if not entry.seq:
                object.__setattr__(entry, "seq", next(counter))

    return sink


def _clip(text: str, limit: int) -> str:
    """One observation, stripped and cut on a character boundary."""
    body = text.strip()
    return body if len(body) <= limit else body[:limit].rstrip() + "…"


def partial_report(run: AgentRun) -> tuple[str, str]:
    """The loud partial-result message and the bare findings it carries.

    A stop is not a reason to hide what the child already read: the parent paid
    for those observations and can still reason over them. The message names the
    stop, the step count and the last observations (each clipped); a run that
    gathered nothing says that explicitly instead of looking like an empty
    success.

    Args:
        run: The child loop's outcome (observations, steps, stop, reason).

    Returns:
        (message, findings): the message is what the parent model reads, the
        findings are the same evidence without the header.
    """
    header = (
        "⚠ ЧАСТИЧНЫЙ РЕЗУЛЬТАТ: делегированный прогон остановлен "
        f"({run.stop.value}: {run.reason or 'причина не указана'})"
    )
    # Loop steering (the no-progress nudge, guardrail warnings) rides in the
    # observations but is not evidence: the parent gets what the tools returned.
    observations = [
        _clip(text, PARTIAL_OBSERVATION_CHARS)
        for text in run.observations
        if text.strip() and not text.startswith(PROMPT_PREFIX)
    ]
    if not observations:
        findings = "наблюдений нет: прогон не успел собрать ни одного результата"
        return f"{header}\nшагов: {run.steps}\n{findings}", findings
    tail = observations[-PARTIAL_OBSERVATIONS:]
    findings = "\n".join(f"- {text}" for text in tail)
    message = (
        f"{header}\n"
        f"шагов: {run.steps}; последние наблюдения ({len(tail)} из {len(observations)}):\n"
        f"{findings}"
    )
    return message, findings


def subagent_registry(parent: ToolRegistry, *, allow_compute: bool = True) -> ToolRegistry:
    """A read-only subset of `parent` for one delegated recon run.

    The subset is a copy: registering into it never touches the parent, and
    the parent keeps seeing the tools it registered. `allow_compute` adds the
    sandboxed run_python: a recon child that cannot read a parquet or a BAM
    header is guessing, and the REPL stays inside the session workspace.
    """
    subset = ToolRegistry()
    for name, spec in parent.all().items():
        if name in FORBIDDEN_TOOLS:
            continue
        if spec.effect is not ToolEffect.READ and not (
            allow_compute and name in RECON_COMPUTE_TOOLS
        ):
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
    spill: Callable[[str, str], str] | None = None,
) -> SubagentResult:
    """Run one delegated loop to its answer and map it to a result.

    The budget is the subagent's own object — the loop rewrites the counters of
    the budget it is given, so sharing the parent's would reset them — but it
    is derived FROM the parent: the caller passes a child budget holding the
    remaining steps, the remaining dollars and the same wall-clock deadline.
    should_stop is the parent's cancellation: a delegated run must not outlive
    the session that started it. spill writes an oversized tool output into the
    session workspace and returns the reference the child reads; the workspace
    belongs to the driver, so a run that receives none keeps the provider-side
    prune only.
    """
    run: AgentRun = run_loop(
        decide=decide,
        registry=registry,
        budget=budget or Budget(max_steps=max(1, min(int(max_steps), MAX_STEPS_CAP))),
        should_stop=should_stop,
        spill=spill,
    )
    final = (run.final or "").strip()
    if len(final) > MAX_ANSWER_CHARS:
        # A silently shortened report reads as a complete one.
        final = final[:MAX_ANSWER_CHARS] + "\n[… truncated]"
    ok = run.stop is AgentStop.FINAL and bool(final)
    partial = not ok and run.stop in PARTIAL_STOPS
    message = run.reason or "the delegated run produced no answer"
    findings = ""
    if partial:
        message, findings = partial_report(run)
    return SubagentResult(
        ok=ok,
        final=final or None,
        steps=run.steps,
        stop=run.stop.value,
        error=None if ok else message,
        partial=partial,
        findings=findings,
    )


class DelegateArgs(ToolArgs):
    """One delegated task: what to do and which envelope it runs in."""

    task: str = Field(min_length=1)
    #: recon — data reconnaissance; research — literature/databases;
    #: critic — a cold-context statistical review of one claim and its evidence.
    mode: Literal["recon", "research", "critic"]
    #: research/critic only: narrow the child registry to these tool names.
    sources: list[str] | None = None
    #: The model may ask for a longer run, but never an unbounded one: an
    #: argument without a ceiling lets a delegation spend the whole session.
    max_steps: int = Field(default=8, ge=1, le=24)


#: A recon decider factory: task + the subset registry -> the loop's decide callable.
DeciderFactory = Callable[[str, ToolRegistry], Callable[[list[str]], ModelDecision]]


def _charge(parent: Budget | None, child: Budget) -> None:
    """The child's usage is the session's usage: no fresh ceiling per call."""
    if parent is None:
        return
    parent.steps += child.steps
    parent.spent_usd += child.spent_usd
    parent.tool_calls += child.tool_calls


class DelegateTool:
    """The `delegate` tool: one bounded child loop, two envelopes."""

    def __init__(
        self,
        *,
        parent: ToolRegistry,
        recon_factory: DeciderFactory | None = None,
        model_factory: Callable[[], Any] | None = None,
        cost_of: Callable[[Mapping[str, Any] | None], float] | None = None,
        on_usage: Callable[[Mapping[str, Any] | None], None] | None = None,
        max_steps: int = 8,
        allowed: frozenset[str] | None = None,
        budget_source: Callable[[], Budget | None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        depth: int = 0,
        allow_compute: bool = False,
        on_review: Callable[[str], None] | None = None,
        spill: Callable[[str, str], str] | None = None,
        config: Any | None = None,
    ) -> None:
        self._parent = parent
        self._recon_factory = recon_factory
        self._model_factory = model_factory
        self._cost_of = cost_of
        self._on_usage = on_usage
        self._max_steps = max_steps
        self._allowed = allowed
        # The session budget, read lazily: the tool is registered before the
        # drive builds its budget, and the child spends from what is left of it
        # rather than from a fresh copy of the ceiling.
        self._budget_source = budget_source
        self._should_stop = should_stop
        # How many delegations separate this tool from the root drive.
        self._depth = max(0, int(depth))
        # Explore (the free preset) hands the research child the sandboxed
        # run_python; the asking presets keep the read-only registry.
        self._allow_compute = allow_compute
        #: Called with the critic's verdict text. The runner records it as the
        #: session's critic_review fact, which is what the goal driver checks
        #: before it lets an investigation close.
        self._on_review = on_review
        #: Writes one oversized tool output into the session workspace and
        #: returns the reference the child can read. The workspace belongs to
        #: the driver, so it passes this seam; without it the child still gets
        #: the provider-side prune (ChatModelDecider), never a dump.
        self._spill = spill
        #: The deployment config, so a child decider gets the same compaction
        #: trigger, prune budget and context window as the parent. Without it a
        #: long research child had no compaction at all and hit the provider
        #: window mid-sweep -- a delegation that could not finish, not a task
        #: that was too large.
        self._config = config

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="delegate",
                description=(
                    "Delegate one bounded task to an isolated subagent and get only "
                    'its conclusion back. mode="recon" is data reconnaissance '
                    '(many files, unknown headers); mode="research" is a '
                    'literature/database sweep; mode="critic" is a cold-context '
                    "statistical review of a claim, its code and its numbers. The "
                    "child's raw tool traffic never enters this conversation; it "
                    "cannot run plans, write files or ask the operator."
                ),
                # A delegation reads data and returns text: it never mutates the
                # workspace, and it must not run in parallel with a mutating call.
                effect=ToolEffect.READ,
                args_model=DelegateArgs,
                run=self.run,
                parallel_safe=False,
            )
        )

    def run(self, args: Mapping[str, Any]) -> ToolResult:
        task = str(args.get("task") or "").strip()
        if not task:
            return ToolResult(ok=False, error="delegate: task is required")
        mode = str(args.get("mode") or "")
        if mode == "recon":
            return self._run_recon(task, args)
        if mode == "research":
            return self._run_research(task, args)
        if mode == "critic":
            return self._run_critic(task, args)
        return ToolResult(
            ok=False,
            error='delegate: mode must be "recon", "research" or "critic"',
            error_code="invalid_mode",
        )

    # -- recon: a read-only subset of the parent registry ------------------------

    def _run_recon(self, task: str, args: Mapping[str, Any]) -> ToolResult:
        if self._recon_factory is None:
            return ToolResult(ok=False, error="delegate: recon mode is not configured")
        # The preset decides whether a recon child may run the sandboxed REPL:
        # Explore hands it over, the asking presets keep the read-only core.
        registry = subagent_registry(self._parent, allow_compute=self._allow_compute)
        if not registry.all():
            return ToolResult(
                ok=False, error="delegate: no read-only tools are available for a recon run"
            )
        try:
            decide = self._recon_factory(task, registry)
        except Exception as exc:  # a factory that cannot build costs the hint
            return ToolResult(ok=False, error=f"cannot start a delegated run: {exc}")
        max_steps = min(int(args.get("max_steps") or self._max_steps), MAX_STEPS_CAP)
        try:
            budget = child_budget(self._budget_source, max_steps)
        except BudgetExceeded as exc:
            # An exhausted parent refuses the delegation: the child would run
            # with no cost gate otherwise (Budget's 0.0 is "unlimited").
            return ToolResult(
                ok=False,
                error_code="budget_exhausted",
                error=f"delegate refused: {exc.reason}",
            )
        parent = self._budget_source() if self._budget_source is not None else None
        try:
            result = run_subagent(
                registry=registry,
                decide=decide,
                max_steps=max_steps,
                budget=budget,
                should_stop=self._should_stop,
                spill=self._spill,
            )
        except Exception as exc:
            return ToolResult(
                ok=False,
                error_code="delegate_failed",
                error=f"delegate(recon) could not run: {exc}",
            )
        finally:
            _charge(parent, budget)
        summary = f"delegate(recon): {result.steps} step(s), {result.stop}"
        if not result.ok:
            if result.partial:
                # The child read things before it was cut off: hand them over,
                # loudly labelled partial, instead of a bare stop line.
                return ToolResult(
                    ok=False,
                    output=result.findings,
                    error=result.error,
                    summary=summary + " (partial)",
                    data={
                        "partial": True,
                        "steps": result.steps,
                        "stop": result.stop,
                        "mode": "recon",
                    },
                )
            return ToolResult(
                ok=False,
                error=result.error or "the delegated run failed",
                summary=summary,
            )
        return ToolResult(
            ok=True,
            output=result.final or "",
            summary=summary,
            data={"steps": result.steps, "stop": result.stop, "mode": "recon"},
        )

    # -- research: the literature/database envelope ------------------------------

    def _child_decider(
        self,
        model: Any,
        *,
        task: str,
        tools: Sequence[Mapping[str, Any]],
        system: str,
    ) -> ChatModelDecider:
        """The decider of one delegated child, with the deployment's limits.

        A child runs the same loop as the parent, so it must compact and prune
        with the same settings: a research sweep that reads twenty pages has to
        fit the provider window. Without the config the child decider had no
        compaction trigger at all and the provider call failed mid-run.
        """
        options: dict[str, Any] = {}
        config = self._config
        if config is not None:
            options = {
                "compact_tokens": int(config.agent_compact_tokens),
                "compact_tail_tokens": int(config.agent_compact_tail_tokens),
                "prune_tool_chars": int(config.agent_prune_tool_chars),
                "config": config,
            }
        return ChatModelDecider(
            model,
            task=task,
            tools=tools,
            system=system,
            cost_of=self._cost_of,
            on_usage=self._on_usage,
            # No store row backs this transcript, so the sink stamps synthetic
            # seqs: without them compaction refuses to name the range it covers.
            on_message=_stamping_sink(),
            **options,
        )

    def _run_research(self, task: str, args: Mapping[str, Any]) -> ToolResult:
        if self._depth >= MAX_DEPTH:
            return ToolResult(
                ok=False,
                error_code="max_depth",
                error=(
                    f"delegate: nesting is limited to {MAX_DEPTH} levels; "
                    f"this run is already at level {self._depth}"
                ),
                data={"depth": self._depth},
            )
        if self._model_factory is None:
            return ToolResult(ok=False, error="delegate: research mode is not configured")
        max_steps = min(int(args.get("max_steps") or self._max_steps), MAX_STEPS_CAP)
        try:
            budget = child_budget(self._budget_source, max_steps)
        except BudgetExceeded as exc:
            return ToolResult(
                ok=False,
                error_code="budget_exhausted",
                error=f"delegate refused: {exc.reason}",
            )
        sources = args.get("sources")
        child = research_registry(
            self._parent,
            allowed=self._allowed,
            sources=list(sources) if isinstance(sources, list) else None,
            allow_compute=self._allow_compute,
            nested=self._nested_registrar(sources, budget),
        )
        if not child.all():
            return ToolResult(
                ok=False, error="delegate: no read-only tools are available to delegate"
            )
        parent = self._budget_source() if self._budget_source is not None else None
        try:
            # A model that cannot be built (a bad provider config, a missing
            # key) is a delegation that never started: report it, never let it
            # escape as an unhandled crash of the parent turn.
            decider = self._child_decider(
                self._model_factory(),
                task=task,
                tools=child.specs(),
                system=RESEARCH_SYSTEM,
            )
            run = run_loop(
                decide=decider.decide,
                registry=child,
                budget=budget,
                should_stop=self._should_stop,
                spill=self._spill,
            )
        except Exception as exc:
            return ToolResult(
                ok=False,
                error_code="delegate_failed",
                error=f"delegate(research) could not run: {exc}",
            )
        finally:
            # The child's usage is the session's usage: a delegation must not
            # hand the parent a fresh ceiling (spec §9).
            _charge(parent, budget)
        if run.stop.value != "final" or not run.final:
            return self._stopped(run, mode="research", label="delegate")
        return ToolResult(
            ok=True,
            output=run.final,
            summary=f"delegate(research): {run.steps} steps",
            data={"steps": run.steps, "tools": sorted(child.all()), "mode": "research"},
        )

    # -- critic: a cold-context statistical review --------------------------------

    def _run_critic(self, task: str, args: Mapping[str, Any]) -> ToolResult:
        """One independent review: same loop, a reviewer's envelope and prompt.

        The critic is a fresh child with no parent history, so it cannot be
        anchored by the author's reasoning. It gets no corpus writes and no
        plan execution: it reviews the evidence, it does not repair it.
        """
        if self._depth >= MAX_DEPTH:
            return ToolResult(
                ok=False,
                error_code="max_depth",
                error=(
                    f"delegate: nesting is limited to {MAX_DEPTH} levels; "
                    f"this run is already at level {self._depth}"
                ),
                data={"depth": self._depth},
            )
        if self._model_factory is None:
            return ToolResult(ok=False, error="delegate: critic mode is not configured")
        max_steps = min(int(args.get("max_steps") or self._max_steps), MAX_STEPS_CAP)
        try:
            budget = child_budget(self._budget_source, max_steps)
        except BudgetExceeded as exc:
            return ToolResult(
                ok=False,
                error_code="budget_exhausted",
                error=f"delegate refused: {exc.reason}",
            )
        sources = args.get("sources")
        child = critic_registry(
            self._parent,
            nested=self._nested_registrar(sources, budget),
        )
        if not child.all():
            return ToolResult(ok=False, error="delegate: no tools are available to the critic")
        parent = self._budget_source() if self._budget_source is not None else None
        try:
            decider = self._child_decider(
                self._model_factory(),
                task=task,
                tools=child.specs(),
                system=CRITIC_SYSTEM,
            )
            run = run_loop(
                decide=decider.decide,
                registry=child,
                budget=budget,
                should_stop=self._should_stop,
                spill=self._spill,
            )
        except Exception as exc:
            return ToolResult(
                ok=False,
                error_code="delegate_failed",
                error=f"delegate(critic) could not run: {exc}",
            )
        finally:
            _charge(parent, budget)
        if run.stop.value != "final" or not run.final:
            return self._stopped(run, mode="critic", label="delegate(critic)")
        if self._on_review is not None:
            self._on_review(run.final)
        return ToolResult(
            ok=True,
            output=run.final,
            summary=f"delegate(critic): {run.steps} steps",
            data={"steps": run.steps, "mode": "critic", "tools": sorted(child.all())},
        )

    def _stopped(self, run: AgentRun, *, mode: str, label: str) -> ToolResult:
        """A run with no final answer: partial evidence when it was cut off.

        Budget, no-progress and repeat stops are not failures of the work: the
        child read pages, tables and files before it ran out. The parent gets
        them as a bounded excerpt, with the stop and the step count, and the
        result stays ok=False so nobody reads a truncated run as a success.
        """
        if run.stop in PARTIAL_STOPS:
            message, findings = partial_report(run)
            return ToolResult(
                ok=False,
                output=findings,
                error=message,
                summary=f"{label}({mode}): {run.steps} step(s), {run.stop.value} (partial)",
                data={
                    "partial": True,
                    "steps": run.steps,
                    "stop": run.stop.value,
                    "mode": mode,
                },
            )
        return ToolResult(
            ok=False,
            error=f"{label} stopped: {run.stop.value} ({run.reason})",
            data={"steps": run.steps, "stop": run.stop.value, "mode": mode},
        )

    def _nested_registrar(
        self, sources: object, budget: Budget
    ) -> Callable[[ToolRegistry], None] | None:
        """The depth-scoped delegation a research child may itself use.

        Only when this drive actually exposes the tool and the caller did not
        narrow it away: a child that was denied delegation must not get it back.
        """
        if "delegate" not in self._parent.all():
            return None
        wanted = set(sources) if isinstance(sources, list) and sources else None
        if wanted is not None and "delegate" not in wanted:
            return None
        if self._allowed is not None and "delegate" not in self._allowed:
            return None
        return lambda registry: self._nested(registry, budget).register(registry)

    def _nested(self, registry: ToolRegistry, budget: Budget) -> DelegateTool:
        """The same tool one level deeper, bound to the child's own registry."""
        return DelegateTool(
            parent=registry,
            recon_factory=self._recon_factory,
            model_factory=self._model_factory,
            cost_of=self._cost_of,
            on_usage=self._on_usage,
            max_steps=self._max_steps,
            allowed=self._allowed,
            # A nested run spends what is LEFT of this run's budget and charges
            # back into it; this run then charges the session.
            budget_source=lambda: budget,
            should_stop=self._should_stop,
            depth=self._depth + 1,
            allow_compute=self._allow_compute,
            on_review=self._on_review,
            spill=self._spill,
            config=self._config,
        )
