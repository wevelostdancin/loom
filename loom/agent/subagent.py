# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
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
import json
import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from pydantic import Field

from loom.agent.budget import Budget, BudgetExceeded
from loom.agent.guardrails import GuardrailConfig
from loom.agent.loop import PROMPT_PREFIX, AgentRun, AgentStop, ModelDecision, run_loop
from loom.agent.model import ChatModelDecider
from loom.agent.policy import EffectPolicy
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
from loom.agent.transcript import ASSISTANT, ROLES, SYSTEM, USER, TranscriptEntry, pending_calls

logger = logging.getLogger(__name__)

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

#: The one session fact the saved delegate transcripts live under: no second
#: database and no workspace file, just bounded session state.
DELEGATE_HISTORY_FACT = "delegate_histories"
#: At most this many child transcripts are kept per session; the oldest goes.
MAX_SAVED_DELEGATES = 3
#: One stored transcript is capped by row count and serialized size.
MAX_HISTORY_ENTRIES = 200
MAX_HISTORY_CHARS = 400_000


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


def _child_sink(
    entries: list[TranscriptEntry], start: int = 1
) -> Callable[[Sequence[TranscriptEntry]], None]:
    """Write one child transcript row, numbered the way compaction must name it.

    The sink both stamps and appends. Stamping: the durable session transcript
    gets its seq from the store, but a delegated child has no store row, so
    every entry would carry seq 0 and compaction would refuse the range ("a
    transcript without durable seqs cannot record a covered range"); a
    monotonic counter keeps the same invariant without pretending those seqs
    are durable. Appending: the loop hands every tool answer to this sink, and
    the child transcript must already contain it when a budget or guardrail
    stop ends the run -- otherwise the last tool call stays unanswered and the
    saved history cannot be continued (audit B2).

    A continued child starts above the seqs already in its loaded history:
    restarting at 1 would make two rows share one seq and compaction could not
    name a covered range at all.
    """
    counter = itertools.count(start)

    def sink(group: Sequence[TranscriptEntry]) -> None:
        for entry in group:
            if not entry.seq:
                object.__setattr__(entry, "seq", next(counter))
            entries.append(entry)

    return sink


def _new_delegate_id(mode: str) -> str:
    """A session-unique id a later delegate(continue_id=...) can name.

    The mode prefix is deliberate: a recon id is recognisable without a stored
    history, so continuing one is refused as "recon" rather than "unknown".
    """
    return f"{mode}-{uuid.uuid4().hex[:12]}"


def _entry_to_dict(entry: TranscriptEntry) -> dict[str, Any]:
    """One transcript row as the JSON-safe mapping the session fact stores."""
    return {
        "role": entry.role,
        "content": entry.content,
        "tool_call_id": entry.tool_call_id,
        "tool_calls": [dict(call) for call in entry.tool_calls],
        "seq": entry.seq,
    }


def _entry_from_dict(raw: Any) -> TranscriptEntry | None:
    """The inverse of _entry_to_dict; None when the stored row is not one."""
    if not isinstance(raw, Mapping):
        return None
    role = raw.get("role")
    content = raw.get("content")
    tool_call_id = raw.get("tool_call_id")
    tool_calls = raw.get("tool_calls") or []
    seq = raw.get("seq") or 0
    if not isinstance(role, str) or role not in ROLES:
        return None
    if not isinstance(content, str):
        return None
    if tool_call_id is not None and not isinstance(tool_call_id, str):
        return None
    if not isinstance(tool_calls, list) or not isinstance(seq, int):
        return None
    calls: list[dict[str, Any]] = []
    for call in tool_calls:
        if not isinstance(call, Mapping):
            return None
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id:
            return None
        calls.append(
            {
                "id": call_id,
                "name": str(call.get("name") or ""),
                "args": dict(call.get("args") or {}),
            }
        )
    try:
        return TranscriptEntry(
            role=role,
            content=content,
            tool_call_id=tool_call_id,
            tool_calls=tuple(calls),
            seq=seq,
        )
    except (TypeError, ValueError):
        return None


def _entries_from_payload(raw: Any) -> list[TranscriptEntry] | None:
    """Decode a stored transcript; None means the payload is corrupt."""
    if not isinstance(raw, list):
        return None
    entries: list[TranscriptEntry] = []
    for item in raw:
        entry = _entry_from_dict(item)
        if entry is None:
            return None
        entries.append(entry)
    return entries


def _entries_chars(entries: Sequence[TranscriptEntry]) -> int:
    """Serialized size of a transcript, the bound the session fact is held to."""
    return sum(len(json.dumps(_entry_to_dict(entry), ensure_ascii=False)) for entry in entries)


def _trim_entries(entries: Sequence[TranscriptEntry]) -> list[TranscriptEntry]:
    """Bound one stored transcript without breaking provider validity.

    The oldest complete turns go first; the leading SYSTEM row (if any) and the
    most recent tail starting at a USER turn are kept, so every tool call that
    survives still has its answer. A single turn larger than the character cap
    cannot be cut without losing that pairing, so it is kept whole rather than
    stored in an invalid shape.
    """
    kept = list(entries)
    while len(kept) > MAX_HISTORY_ENTRIES or _entries_chars(kept) > MAX_HISTORY_CHARS:
        start = 1 if kept and kept[0].role == SYSTEM else 0
        cut = next(
            (index for index in range(start + 1, len(kept)) if kept[index].role == USER),
            None,
        )
        if cut is None:
            break
        kept = kept[:start] + kept[cut:]
    return kept


def _continuation_entries(
    history: Sequence[TranscriptEntry] | None, task: str
) -> tuple[list[TranscriptEntry], int]:
    """The decider's starting history and the seq its new rows start at.

    A fresh child gets an empty list: the decider seeds system+task itself and
    the sink numbers them from 1. A continued child gets the stored rows plus
    the new task as a USER turn, numbered above every stored seq so the two
    histories never collide.
    """
    if history is None:
        return [], 1
    entries = _trim_entries(history)
    start_seq = max((entry.seq for entry in entries), default=0) + 1
    entries.append(TranscriptEntry(role=USER, content=task, seq=start_seq))
    return entries, start_seq + 1


class DelegateHistoryStore:
    """The session-fact seam the saved child transcripts travel through.

    The driver wires load/save to SessionStore.get_fact/set_fact under one
    session fact; tests wire them to a dict. There is deliberately no second
    database and no file in the workspace: a delegated transcript is session
    state like any other fact.
    """

    def __init__(self, load: Callable[[], Any], save: Callable[[Any], None]) -> None:
        self._load = load
        self._save = save

    def load(self) -> Any:
        return self._load()

    def save(self, payload: Mapping[str, Any]) -> None:
        self._save(payload)


def _with_delegate_id(result: ToolResult) -> ToolResult:
    """Put the continuation id into the text the model actually reads.

    ToolResult.data is a journal fact: the provider sees output/error only, so
    an id that lives solely in data is invisible and the child could never be
    continued. A recon id is not continuable and stays out of the text, and so
    does an id whose transcript was never saved ("resumable": False): promising
    a continuation that _continue must refuse is worse than not offering one.

    The note leads the text on purpose. An oversized observation is bounded by
    apply_output_budget, which keeps its head; a trailing note was cut off
    exactly when the child's answer was long, so the id disappeared with it.
    """
    data = result.data if isinstance(result.data, dict) else {}
    delegate_id = data.get("delegate_id")
    if not isinstance(delegate_id, str) or not delegate_id or delegate_id.startswith("recon-"):
        return result
    if data.get("resumable") is False:
        return result
    note = (
        f"[delegate_id: {delegate_id} — pass it back as continue_id with the same "
        "mode to resume this child from its transcript]\n"
    )
    if result.ok:
        return replace(result, output=f"{note}{result.output or result.summary}")
    return replace(result, error=f"{note}{result.error or result.summary or ''}")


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
    journal: Callable[[dict[str, Any]], None] | None = None,
    policy: EffectPolicy | None = None,
    guardrails: GuardrailConfig | None = None,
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
    prune only. journal, policy and guardrails are the parent's: a delegated
    step is audited and gated like the parent's own (audit B3), and an Explore
    child keeps the preset's ladder instead of the default one (audit B4).
    """
    run: AgentRun = run_loop(
        decide=decide,
        registry=registry,
        budget=budget or Budget(max_steps=max(1, min(int(max_steps), MAX_STEPS_CAP))),
        journal=journal,
        guardrails=guardrails,
        policy=policy,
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
    #: A saved research/critic delegate id: resume that child with this task as
    #: a new USER turn instead of starting from zero.
    continue_id: str = ""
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
        history_store: DelegateHistoryStore | None = None,
        journal: Callable[[dict[str, Any]], None] | None = None,
        policy_source: Callable[[], EffectPolicy | None] | None = None,
        guardrails: GuardrailConfig | None = None,
        summarizer: Callable[[str], str] | None = None,
        fallback_models: Sequence[str] = (),
        fallback_factory: Callable[[str], Any] | None = None,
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
        #: Where the saved child transcripts live. The driver wires it to one
        #: session fact; without it a run still answers, it just cannot be
        #: continued.
        self._history_store = history_store
        #: The session journal the child's own steps go to. A delegated call is
        #: an operator-auditable step like any other; without this seam the
        #: child's traffic was invisible in the decisions table (audit B3).
        self._journal = journal
        #: The session effect policy, read lazily: the tool is registered before
        #: the drive builds it. The deny floors and the manual preset's NETWORK
        #: gate then apply to the child too (audit B3). Known limitation: a
        #: child has no operator channel, so an ASK is answered as "requires
        #: approval, but no approval channel is configured" and the call is not
        #: run -- safe, but a manual-preset research child cannot fetch a paper.
        #: Routing the gate through the parent's HITL resume is a larger change.
        self._policy_source = policy_source
        #: The preset's failure ladder, not DEFAULT_GUARDRAILS: an Explore child
        #: was cut off at the smart thresholds long before its parent (audit B4).
        self._guardrails = guardrails
        #: Compaction and the provider fallback chain of the parent (audit B5):
        #: without them a long child sweep compacted deterministically and lost
        #: the facts a model-written summary keeps, and a provider failure killed
        #: the child with no fallback.
        self._summarizer = summarizer
        self._fallback_models = tuple(fallback_models)
        self._fallback_factory = fallback_factory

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
                    "cannot run plans, write files or ask the operator. sources "
                    "(research/critic only) narrows the child to those tool names. "
                    "A research/critic result carries data.delegate_id: pass it back "
                    "as continue_id with the same mode to resume that child from its "
                    "saved transcript. A recon run keeps no transcript and cannot "
                    "be continued."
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
        continue_id = str(args.get("continue_id") or "").strip()
        if continue_id:
            if mode not in {"recon", "research", "critic"}:
                return ToolResult(
                    ok=False,
                    error='delegate: mode must be "recon", "research" or "critic"',
                    error_code="invalid_mode",
                )
            return self._continue(task, mode, continue_id, args)
        if mode == "recon":
            return self._run_recon(task, args)
        if mode == "research":
            return _with_delegate_id(self._run_research(task, args))
        if mode == "critic":
            return _with_delegate_id(self._run_critic(task, args))
        return ToolResult(
            ok=False,
            error='delegate: mode must be "recon", "research" or "critic"',
            error_code="invalid_mode",
        )

    # -- recon: a read-only subset of the parent registry ------------------------

    def _run_recon(self, task: str, args: Mapping[str, Any]) -> ToolResult:
        if args.get("sources"):
            # Silently ignoring a narrowing argument makes the model believe it
            # scoped a run it did not: recon has no allowed-list of its own.
            return ToolResult(
                ok=False,
                error_code="unsupported_argument",
                error=(
                    "delegate: recon does not narrow by sources; use mode=research "
                    "or mode=critic to pick a child's tools"
                ),
            )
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
        delegate_id = _new_delegate_id("recon")
        parent = self._budget_source() if self._budget_source is not None else None
        try:
            result = run_subagent(
                registry=registry,
                decide=decide,
                max_steps=max_steps,
                budget=budget,
                should_stop=self._should_stop,
                spill=self._spill,
                journal=self._journal,
                policy=self._child_policy(),
                guardrails=self._guardrails,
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
                        "delegate_id": delegate_id,
                    },
                )
            return ToolResult(
                ok=False,
                error=result.error or "the delegated run failed",
                summary=summary,
                data={
                    "steps": result.steps,
                    "stop": result.stop,
                    "mode": "recon",
                    "delegate_id": delegate_id,
                },
            )
        return ToolResult(
            ok=True,
            output=result.final or "",
            summary=summary,
            data={
                "steps": result.steps,
                "stop": result.stop,
                "mode": "recon",
                "delegate_id": delegate_id,
            },
        )

    # -- research: the literature/database envelope ------------------------------

    def _child_decider(
        self,
        model: Any,
        *,
        task: str,
        tools: Sequence[Mapping[str, Any]],
        system: str,
        transcript: Sequence[TranscriptEntry] | None = None,
        start_seq: int = 1,
        on_message: Callable[[Sequence[TranscriptEntry]], None] | None = None,
    ) -> ChatModelDecider:
        """The decider of one delegated child, with the deployment's limits.

        A child runs the same loop as the parent, so it must compact and prune
        with the same settings: a research sweep that reads twenty pages has to
        fit the provider window. Without the config the child decider had no
        compaction trigger at all and the provider call failed mid-run. The
        summarizer and the fallback chain are the parent's too: a compaction
        without a model-written summary and a provider failure without a
        fallback both end a long sweep early (audit B5).

        A fresh child gets no transcript (the decider seeds system+task and the
        sink numbers them from 1). A continued child gets its stored history and
        a counter above every stored seq, so the two never collide. on_message
        is the loop's answer sink: when the caller runs the loop it must pass
        the same sink, so a stopped run still ends with every call answered.
        """
        history = transcript if isinstance(transcript, list) else list(transcript or ())
        options: dict[str, Any] = {
            "summarizer": self._summarizer,
            "fallback_models": self._fallback_models,
            "model_factory": self._fallback_factory,
        }
        config = self._config
        if config is not None:
            options |= {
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
            transcript=history,
            # No store row backs this transcript, so the sink stamps synthetic
            # seqs: without them compaction refuses to name the range it covers.
            on_message=on_message or _child_sink(history, start_seq),
            **options,
        )

    def _child_policy(self) -> EffectPolicy | None:
        """The session policy of one child call, read lazily (the drive builds it)."""
        return self._policy_source() if self._policy_source is not None else None

    def _run_research(
        self,
        task: str,
        args: Mapping[str, Any],
        *,
        history: Sequence[TranscriptEntry] | None = None,
        delegate_id: str | None = None,
    ) -> ToolResult:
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
        delegate_id = delegate_id or _new_delegate_id("research")
        entries, start_seq = _continuation_entries(history, task)
        # The loop persists every tool answer through this sink as it happens;
        # a run stopped before its next decide call still ends with a complete
        # transcript (audit B2).
        sink = _child_sink(entries, start_seq)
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
                transcript=entries,
                start_seq=start_seq,
                on_message=sink,
            )
            run = run_loop(
                decide=decider.decide,
                registry=child,
                budget=budget,
                journal=self._journal,
                guardrails=self._guardrails,
                policy=self._child_policy(),
                should_stop=self._should_stop,
                spill=self._spill,
                on_message=sink,
            )
        except Exception as exc:
            saved = self._remember(delegate_id, "research", entries)
            return ToolResult(
                ok=False,
                error_code="delegate_failed",
                error=f"delegate(research) could not run: {exc}",
                data={"delegate_id": delegate_id, "resumable": saved},
            )
        finally:
            # The child's usage is the session's usage: a delegation must not
            # hand the parent a fresh ceiling (spec §9).
            _charge(parent, budget)
        saved = self._remember(delegate_id, "research", entries)
        # The driver always wires a history store; a tool built without one has
        # nowhere to save, so its id is not evidence of a failed write.
        resumable = saved or self._history_store is None
        if run.stop.value != "final" or not run.final:
            return self._stopped(
                run,
                mode="research",
                label="delegate",
                delegate_id=delegate_id,
                resumable=resumable,
            )
        return ToolResult(
            ok=True,
            output=run.final,
            summary=f"delegate(research): {run.steps} steps",
            data={
                "steps": run.steps,
                "tools": sorted(child.all()),
                "mode": "research",
                "delegate_id": delegate_id,
                "resumable": resumable,
                # The same key a stopped run reports: the chain's subagent card
                # reads one shape, whether the child answered or was cut off.
                "stop": run.stop.value,
            },
        )

    # -- critic: a cold-context statistical review --------------------------------

    def _run_critic(
        self,
        task: str,
        args: Mapping[str, Any],
        *,
        history: Sequence[TranscriptEntry] | None = None,
        delegate_id: str | None = None,
    ) -> ToolResult:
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
        delegate_id = delegate_id or _new_delegate_id("critic")
        entries, start_seq = _continuation_entries(history, task)
        sink = _child_sink(entries, start_seq)
        parent = self._budget_source() if self._budget_source is not None else None
        try:
            decider = self._child_decider(
                self._model_factory(),
                task=task,
                tools=child.specs(),
                system=CRITIC_SYSTEM,
                transcript=entries,
                start_seq=start_seq,
                on_message=sink,
            )
            run = run_loop(
                decide=decider.decide,
                registry=child,
                budget=budget,
                journal=self._journal,
                guardrails=self._guardrails,
                policy=self._child_policy(),
                should_stop=self._should_stop,
                spill=self._spill,
                on_message=sink,
            )
        except Exception as exc:
            saved = self._remember(delegate_id, "critic", entries)
            return ToolResult(
                ok=False,
                error_code="delegate_failed",
                error=f"delegate(critic) could not run: {exc}",
                data={"delegate_id": delegate_id, "resumable": saved},
            )
        finally:
            _charge(parent, budget)
        saved = self._remember(delegate_id, "critic", entries)
        resumable = saved or self._history_store is None
        if run.stop.value != "final" or not run.final:
            return self._stopped(
                run,
                mode="critic",
                label="delegate(critic)",
                delegate_id=delegate_id,
                resumable=resumable,
            )
        if self._on_review is not None:
            self._on_review(run.final)
        return ToolResult(
            ok=True,
            output=run.final,
            summary=f"delegate(critic): {run.steps} steps",
            data={
                "steps": run.steps,
                "mode": "critic",
                "tools": sorted(child.all()),
                "delegate_id": delegate_id,
                "resumable": resumable,
                "stop": run.stop.value,
            },
        )

    # -- saved child transcripts: continuation -----------------------------------

    def _histories(self) -> list[Mapping[str, Any]]:
        """The saved transcripts of this session, oldest first (never raises)."""
        store = self._history_store
        if store is None:
            return []
        try:
            payload = store.load()
        except Exception:
            logger.exception("delegate: saved transcripts could not be read")
            return []
        if not isinstance(payload, Mapping):
            return []
        histories = payload.get("histories")
        if not isinstance(histories, list):
            return []
        return [item for item in histories if isinstance(item, Mapping)]

    def _remember(self, delegate_id: str, mode: str, entries: Sequence[TranscriptEntry]) -> bool:
        """Save one child transcript, bounded and with the oldest evicted.

        A store that fails costs the continuation, never the answer: the caller
        has already run the child, and a session-fact write is not worth an
        exception in the parent turn.

        The fact is append-only, so a write is skipped when it would add no
        information (audit B8): a transcript that never got an answer has
        nothing to continue, and a payload identical to the stored one is pure
        growth of a revision that already holds every kept transcript.

        Returns:
            True when a new revision was written, False when there was nothing
            to write.
        """
        store = self._history_store
        if store is None or not entries:
            return False
        if not any(entry.role == ASSISTANT for entry in entries):
            return False
        try:
            record = {
                "delegate_id": delegate_id,
                "mode": mode,
                "entries": [_entry_to_dict(entry) for entry in _trim_entries(entries)],
            }
            histories = [
                item for item in self._histories() if item.get("delegate_id") != delegate_id
            ]
            histories.append(record)
            while len(histories) > MAX_SAVED_DELEGATES:
                histories.pop(0)
            payload = {"version": 1, "histories": histories}
            try:
                unchanged = store.load() == payload
            except Exception:  # an unreadable store is not a reason to skip the write
                unchanged = False
            if unchanged:
                return False
            store.save(payload)
        except Exception:
            logger.exception("delegate: transcript %s was not saved", delegate_id)
            return False
        return True

    def _continue(
        self, task: str, mode: str, continue_id: str, args: Mapping[str, Any]
    ) -> ToolResult:
        """Resume a saved research/critic child with the new task as a USER turn.

        Every refusal is explicit and happens before a model call: an unknown id,
        a recon id (recon keeps no transcript), a mode that does not match the
        stored one, a corrupt payload, or a history that ends with unanswered
        tool calls. Continuing any of those would mean guessing what the child
        had already done.
        """
        if continue_id.startswith("recon-"):
            return ToolResult(
                ok=False,
                error_code="not_continuable",
                error="delegate: recon runs keep no saved transcript; start a new recon task",
                data={"delegate_id": continue_id},
            )
        record = next(
            (item for item in self._histories() if item.get("delegate_id") == continue_id),
            None,
        )
        if record is None:
            return ToolResult(
                ok=False,
                error_code="unknown_delegate",
                error=f"delegate: no saved transcript for continue_id {continue_id!r}",
                data={"delegate_id": continue_id},
            )
        stored_mode = str(record.get("mode") or "")
        if stored_mode != mode:
            return ToolResult(
                ok=False,
                error_code="mode_mismatch",
                error=(
                    f"delegate: {continue_id!r} is a {stored_mode!r} run; "
                    f"continue it with mode={stored_mode!r}"
                ),
                data={"delegate_id": continue_id, "mode": stored_mode},
            )
        stored = _entries_from_payload(record.get("entries"))
        if stored is None:
            return ToolResult(
                ok=False,
                error_code="invalid_history",
                error=f"delegate: the saved transcript {continue_id!r} is unreadable",
                data={"delegate_id": continue_id},
            )
        try:
            pending = pending_calls(stored)
        except Exception as exc:
            return ToolResult(
                ok=False,
                error_code="invalid_history",
                error=f"delegate: the saved transcript {continue_id!r} is invalid: {exc}",
                data={"delegate_id": continue_id},
            )
        if pending:
            names = ", ".join(f"{call.name} ({call.call_id})" for call in pending)
            return ToolResult(
                ok=False,
                error_code="pending_calls",
                error=(
                    f"delegate: the saved transcript {continue_id!r} ends with unanswered "
                    f"tool calls: {names}; refusing to continue from an invalid history"
                ),
                data={
                    "delegate_id": continue_id,
                    "pending": [call.call_id for call in pending],
                },
            )
        if mode == "research":
            return _with_delegate_id(
                self._run_research(task, args, history=stored, delegate_id=continue_id)
            )
        return _with_delegate_id(
            self._run_critic(task, args, history=stored, delegate_id=continue_id)
        )

    def _stopped(
        self,
        run: AgentRun,
        *,
        mode: str,
        label: str,
        delegate_id: str | None = None,
        resumable: bool = True,
    ) -> ToolResult:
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
                    "delegate_id": delegate_id,
                    "resumable": resumable,
                },
            )
        return ToolResult(
            ok=False,
            error=f"{label} stopped: {run.stop.value} ({run.reason})",
            data={
                "steps": run.steps,
                "stop": run.stop.value,
                "mode": mode,
                "delegate_id": delegate_id,
                "resumable": resumable,
            },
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
            history_store=self._history_store,
            journal=self._journal,
            policy_source=self._policy_source,
            guardrails=self._guardrails,
            summarizer=self._summarizer,
            fallback_models=self._fallback_models,
            fallback_factory=self._fallback_factory,
        )
