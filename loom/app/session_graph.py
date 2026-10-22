"""Session graph assembly: stage nodes + graph build (WP1/WP2, T14).

Extracted from [loom/server/runner_service.py](loom/server/runner_service.py):
the graph-building code has no server dependencies (store/events live in the
service), so it belongs to the application layer consumed by both the CLI
and the HTTP API.
"""

from __future__ import annotations

import csv
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage

from loom.core.agent_graph import AgentState, HitlConfig, build_graph
from loom.core.config import LoomConfig, NextflowConfig
from loom.core.observations import StageResult, render_stage_observation
from loom.core.prompts.system import SYSTEM_PROMPT
from loom.core.prompts.templates import INTERPRET_TEMPLATE, PLAN_TEMPLATE
from loom.healing.orchestration import heal_with_strategies
from loom.healing.strategies import build_failure_context, build_failure_payload
from loom.provenance.report import render_interpretation_report
from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec, PipelineSpec
from loom.registry.references import ReferenceEntry
from loom.runner.nextflow import PipelineRunRequest, detect_run_state
from loom.selector import build_fallback
from loom.selector import select_pipeline as classify_pipeline
from loom.selector.classifier import REASON_REGISTRY_EMPTY, _content_text

logger = logging.getLogger(__name__)

__all__ = ["RunResult", "StageNodes", "build_session_graph", "make_stage_nodes"]


@dataclass
class RunResult:
    """Outcome of one pipeline run as reported to the graph state (WP2)."""

    run_id: str
    work_dir: Path
    exit_code: int


@dataclass
class StageNodes:
    """Stage node functions handed to :func:`build_session_graph`."""

    select_pipeline_fn: Callable[..., Any]
    plan_fn: Callable[[AgentState], AgentState]
    prepare_params_fn: Callable[[AgentState], AgentState]
    prepare_run_fn: Callable[..., Any]
    run_pipeline_fn: Callable[..., Any]
    interpret_fn: Callable[[AgentState], AgentState]


#: Suffixes stripped from an expected-output name to obtain the metric key
#: (``de_genes_table`` → ``de_genes``, §12 placeholder metrics).
_OUTPUT_NAME_SUFFIXES = ("_table", "_report")

#: Numeric per-label TSV columns mapped into ``outputs`` (header, lowercased
#: → metric key), §12 placeholder metrics.
_VALUE_COLUMNS = {"log2fc": "log2fc", "log2_fc": "log2fc"}

#: Marker in the ``check_reference`` ValueError raised when a pipeline requires
#: a reference whose ``sha256`` is still ``PLACEHOLDER`` (see
#: [loom/runner/params.py](loom/runner/params.py) ``check_reference``). Only
#: this specific ValueError is converted into a manual-review HITL pause; the
#: other runner ValueErrors (parameter validation, reference mixing) still fail
#: the session as before.
_UNPINNED_REFERENCE_MARKER = "reference hash not pinned"

#: Message surfaced to the API/UI when a run pauses for manual review because
#: the reference is unpinned (``sha256 == PLACEHOLDER``).
_UNPINNED_REFERENCE_MESSAGE = "reference unpinned — заполните sha256 или выберите agent-only путь"


def _extract_metric_outputs(pipeline: PipelineSpec, work_dir: str | Path) -> dict[str, Any]:
    """Extract metric outputs from the produced expected-output files (T9.1, §12).

    For every TSV expected output resolved (glob) under the run work dir the
    first column supplies the label set (e.g. ``de_genes``/``taxa_genus``)
    and a numeric ``log2fc`` column supplies a gene → log2FC mapping. The
    output key is the expected-output name without the ``_table``/
    ``_report`` suffix. Missing or malformed files are logged and skipped —
    the verdict treats absent entries as "not computable" (§12).
    """
    outputs: dict[str, Any] = {}
    base = Path(work_dir)
    for entry in pipeline.expected_outputs:
        if entry.format != "tsv":
            continue
        matches = sorted(base.glob(entry.path))
        if not matches:
            logger.warning(
                "expected output %r (%s): no file produced under %s",
                entry.name,
                entry.path,
                base,
            )
            continue
        key = entry.name
        for suffix in _OUTPUT_NAME_SUFFIXES:
            if key.endswith(suffix):
                key = key[: -len(suffix)]
                break
        try:
            with matches[0].open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle, delimiter="\t"))
            if rows:
                label_field = next(iter(rows[0]))
                outputs[key] = [str(row[label_field]) for row in rows if row.get(label_field)]
                for column, metric_key in _VALUE_COLUMNS.items():
                    value_field = next(
                        (name for name in rows[0] if name.strip().lower() == column), None
                    )
                    if value_field is not None:
                        outputs[metric_key] = {
                            str(row[label_field]): float(row[value_field])
                            for row in rows
                            if row.get(label_field) and row.get(value_field)
                        }
        except (OSError, ValueError) as exc:
            logger.warning("expected output %r not parsed: %s", entry.name, exc)
    return outputs


# --- Phase 3 helpers: strict-JSON LLM output for plan/interpret (plan §3) -----


def _extract_json_object(text: str) -> dict | None:
    """First JSON object in an LLM reply, or ``None`` (deterministic parsing).

    The same lenient extraction the selector uses (one object, fences and
    prose tolerated); anything unparseable or not an object is ``None``.
    """
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match is None:
        return None
    try:
        payload = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _invoke_llm_json(llm: Any, prompt: str) -> dict | None:
    """One stage LLM call parsed as a strict-JSON object.

    Returns ``None`` on any failure (LLM error, unparseable reply) — the
    caller applies its deterministic fallback (plan §3.1/§3.2). The failure
    is logged; the stage never fails the session because of the LLM.
    """
    try:
        response = llm.invoke([HumanMessage(content=prompt)])
    except Exception:
        # Best-effort enhancement with a deterministic fallback (same policy
        # as the metric-output extraction below): an LLM outage must not fail
        # the stage — the fallback plan/interpretation keeps the session alive.
        logger.warning("stage LLM call failed — using the deterministic fallback", exc_info=True)
        return None
    return _extract_json_object(_content_text(response))


def _valid_plan(payload: dict) -> dict | None:
    """Validate the plan JSON schema ``{"steps": [...], "rationale": str}``.

    Each step must be ``{"name": str, "tool": str, "params": dict}``; the
    normalized payload is returned, or ``None`` on any deviation.
    """
    steps = payload.get("steps")
    rationale = payload.get("rationale")
    if not isinstance(steps, list) or not steps or not isinstance(rationale, str):
        return None
    for step in steps:
        if not isinstance(step, dict):
            return None
        if not isinstance(step.get("name"), str) or not isinstance(step.get("tool"), str):
            return None
        if not isinstance(step.get("params"), dict):
            return None
    return {"steps": steps, "rationale": rationale}


def _valid_interpretation(payload: dict) -> dict | None:
    """Validate the interpretation JSON schema (plan §3.2).

    ``{"verdict_hint": str, "key_findings": [str], "caveats": [str]}`` — the
    normalized payload is returned, or ``None`` on any deviation.
    """
    hint = payload.get("verdict_hint")
    findings = payload.get("key_findings")
    caveats = payload.get("caveats")
    if not isinstance(hint, str) or not hint.strip():
        return None
    if not isinstance(findings, list) or not all(isinstance(f, str) for f in findings):
        return None
    if not isinstance(caveats, list) or not all(isinstance(c, str) for c in caveats):
        return None
    return {"verdict_hint": hint, "key_findings": findings, "caveats": caveats}


def _last_agent_solution(state: AgentState) -> str:
    """Final ``<solution>`` text produced by the agent loop, else ``""``.

    The agent-only answer path (no pipeline, see
    ``LoomConfig.agent_fallback_enabled``) has no pipeline run to interpret:
    the generate node appends the raw LLM message — including the
    ``<solution>`` tag — to the history, so the last such block is the
    session's answer.
    """
    for message in reversed(state.get("messages") or []):
        text = str(getattr(message, "content", message))
        match = re.search(r"<solution>(.*?)</solution>", text, re.DOTALL | re.IGNORECASE)
        if match:
            return match.group(1).strip()
    return ""


def make_stage_nodes(
    analysis: AnalysisSpec,
    pipeline: PipelineSpec | None,
    reference: ReferenceEntry | None,
    nextflow_config: NextflowConfig,
    runner_fn: Callable[..., RunResult],
    session_id: str,
    *,
    registry: RegistryIndex | None = None,
    selector_llm: Any = None,
    selector_threshold: float = 0.67,
    on_intervention: Callable[[dict], None] | None = None,
    max_agent_retries: int = 1,
    selector_first_pass_samples: int = 1,
    stage_llm: Any = None,
    agent_fallback: bool = True,
) -> StageNodes:
    """Create the real stage nodes for one session (WP2, plan §2 WP1/WP2).

    The nodes carry the run context through the checkpointed
    :class:`~loom.core.agent_graph.AgentState` extension fields (``pipeline``,
    ``plan``, ``params``, ``run_id``, ``work_dir``, ``run_result``,
    ``report``). The graph is built per session, so ``session_id`` is bound
    at build time (``thread_id = session_id``, §4).

    Two paths (§2 WP1):

    - explicit pipeline (WP2): ``analysis.pipeline`` is set — the select node
      simply forwards it (behaviour unchanged);
    - selector (WP1): ``analysis.pipeline`` is ``None`` — the select node
      classifies ``task_text`` against the registry via
      [loom/selector/classifier.py](loom/selector/classifier.py); on low
      confidence it fills ``hitl_pending`` with the top-3 fallback structure.
      The other nodes resolve the pipeline from the graph state.

    Args:
        analysis: Validated analysis.yaml.
        pipeline: Resolved pipeline spec, or ``None`` in the selector path.
        reference: Resolved reference entry, or ``None``.
        nextflow_config: Nextflow execution settings.
        runner_fn: ``(request, config, *, run_id, work_dir, resume)
            -> RunResult`` — the single launch path (§5).
        session_id: Session identifier (checkpointer thread_id).
        registry: Registry index (selector path); ``None`` → explicit path.
        selector_llm: Chat model for the selector — the same LLM dependency
            as the graph, no global import (§7).
        selector_threshold: Confidence threshold
            (``LoomConfig.selector_confidence_threshold``).
        on_intervention: WP4 callback publishing one intervention record
            (dict) — wired to the event bus (SSE kind ``intervention``).
        max_agent_retries: WP4 agent retries after the strategy loop is
            exhausted (``LoomConfig.max_agent_retries``, §13.1).
        selector_first_pass_samples: Selector first-pass samples before
            escalation (plan §1.3, ``LoomConfig.selector_first_pass_samples``).
        stage_llm: Chat model for the ``plan``/``interpret`` stages (plan
            §3.1/§3.2 — STRICT JSON output only); ``None`` → the deterministic
            fallback paths are used directly.
        agent_fallback: When the selector concludes that NO pipeline fits the
            task (an explicit ``{"pipeline": null}`` answer), answer via the
            agent loop instead of pausing for HITL
            (``LoomConfig.agent_fallback_enabled``). A split/ambiguous vote
            still falls back to HITL.

    Returns:
        Stage node functions for :func:`build_session_graph`.

    """

    def _pipeline_of(state: AgentState) -> PipelineSpec:
        """Pipeline for this stage: the explicit spec or the selector's choice."""
        if pipeline is not None:
            return pipeline
        name = state.get("pipeline")
        if not name:
            raise ValueError("no pipeline in state: the selector must choose one first")
        assert registry is not None  # selector path always carries a registry
        return registry.get(name)

    def _selector_task(state: AgentState) -> str:
        """Natural-language task: the opening prompt plus any reject feedback."""
        humans = [str(m.content) for m in state["messages"] if isinstance(m, HumanMessage)]
        if not humans:
            return ""
        task = humans[0]
        feedback = [h for h in humans[1:] if h != task]
        if feedback:
            task = f"{task}\nUser feedback: {' | '.join(feedback)}"
        return task

    def select_pipeline(state: AgentState) -> AgentState:
        if analysis.pipeline is not None:
            state["pipeline"] = analysis.pipeline
            state["messages"].append(
                AIMessage(
                    content=f"Selected pipeline: {analysis.pipeline} (explicit in analysis.yaml)"
                )
            )
            return state
        if registry is None or selector_llm is None:
            raise ValueError(
                "no explicit pipeline in analysis.yaml: the selector (WP1) "
                "requires a registry index and an LLM"
            )
        task = _selector_task(state)
        selection = classify_pipeline(
            task,
            registry,
            selector_llm,
            selector_threshold,
            first_pass_samples=selector_first_pass_samples,
        )
        if selection.pipeline is not None:
            state["pipeline"] = selection.pipeline
            state["messages"].append(
                AIMessage(
                    content=(
                        f"Selected pipeline: {selection.pipeline} "
                        f"(selector confidence {selection.confidence:.2f}; "
                        f"rationale: {selection.rationale})"
                    )
                )
            )
            return state
        if selection.reason == REASON_REGISTRY_EMPTY:
            # Hard configuration error (typo'd --registry-path, a container
            # without ``pipelines/``): routing to the agent-only answer path
            # would silently run code with no registry, so fail visibly. The
            # runner service catches the raised error, publishes the message
            # and marks the session ``failed`` — the same pattern as the
            # missing-selector-dependency error above.
            raise ValueError("pipeline registry is empty — check LOOM_REGISTRY_PATH")
        if agent_fallback and selection.reason == "no_pipeline":
            # The selector concluded that no registered pipeline fits the task
            # (an explicit ``{"pipeline": null}`` answer): answer via the
            # agent loop. TRUST/SAFETY escape hatch — see
            # ``LoomConfig.agent_fallback_enabled``; intended to be
            # RESTRICTED. No pipeline is set, so the graph routes
            # ``select_pipeline → generate`` (``interpret`` renders the report).
            state["messages"].append(
                AIMessage(
                    content=(
                        "No registered pipeline fits this task "
                        f"(selector confidence {selection.confidence:.2f}; "
                        f"rationale: {selection.rationale}). "
                        "Answering directly via the agent."
                    )
                )
            )
            return state
        # Ambiguous selection (§7): top-3 candidates → HITL pipeline_choice.
        state["hitl_pending"] = build_fallback(task, registry)
        state["messages"].append(
            AIMessage(
                content=(
                    "Pipeline selection is uncertain "
                    f"(confidence {selection.confidence:.2f}; "
                    f"rationale: {selection.rationale}) — candidates proposed "
                    "for human choice."
                )
            )
        )
        return state

    def plan(state: AgentState) -> AgentState:
        spec = _pipeline_of(state)
        plan_data: dict | None = None
        if stage_llm is not None:
            # Plan §3.1: the LLM drafts the plan as STRICT JSON via
            # PLAN_TEMPLATE; Markdown is never requested from the LLM.
            prompt = PLAN_TEMPLATE.format(
                task=_selector_task(state),
                pipeline_name=spec.name,
                pipeline_version=spec.version,
            )
            plan_data = _valid_plan(_invoke_llm_json(stage_llm, prompt) or {})
        if plan_data is not None:
            state["plan"] = json.dumps(plan_data, ensure_ascii=False)
            summary = {
                "pipeline": spec.name,
                "version": spec.version,
                "plan": plan_data,
                "source": "llm",
            }
        else:
            # Deterministic fallback (plan §3.1): the LLM is unavailable or
            # returned invalid JSON — the fixed 3-step plan keeps the session
            # alive (HITL approve_plan content stays a plain string).
            plan_text = (
                f"Plan for pipeline '{spec.name}' {spec.version}:\n"
                f"1. Validate inputs and parameters against the pipeline schema.\n"
                f"2. Launch {spec.nextflow.pipeline}@{spec.nextflow.revision} "
                f"via the runner (profile: {nextflow_config.profile}).\n"
                f"3. Interpret the outputs against the expected outputs."
            )
            state["plan"] = plan_text
            summary = {
                "pipeline": spec.name,
                "version": spec.version,
                "plan": plan_text,
                "source": "fallback",
            }
        state["messages"].append(
            AIMessage(
                content=render_stage_observation(
                    StageResult(stage="plan", status="ok", summary=summary)
                )
            )
        )
        return state

    def prepare_params(state: AgentState) -> AgentState:
        from loom.runner.params import validate_params

        normalized = validate_params(_pipeline_of(state), dict(analysis.parameters))
        state["params"] = normalized
        state["messages"].append(
            AIMessage(
                content=render_stage_observation(
                    StageResult(
                        stage="params",
                        status="ok",
                        summary={"parameters": normalized or {}},
                    )
                )
            )
        )
        return state

    def prepare_run(state: AgentState) -> AgentState:
        """Fix run_id/work_dir in the state BEFORE the run blocks (§13.1).

        The checkpoint taken after this node is what allows a server restart
        to resume the run instead of launching a second Nextflow process.
        """
        if state.get("run_id"):
            return state  # already fixed in a previous checkpoint (resume)
        timestamp = time.strftime("%Y%m%dT%H%M%S")
        run_id = f"{session_id}-{timestamp}-{uuid.uuid4().hex[:8]}"
        state["run_id"] = run_id
        state["work_dir"] = str(Path(nextflow_config.work_dir) / run_id)
        return state

    def run_pipeline_node(state: AgentState) -> AgentState:
        run_id = state.get("run_id")
        work_dir = state.get("work_dir")
        if run_id is None or work_dir is None:
            raise ValueError("run_id/work_dir missing from state: prepare_run must run first")
        request = PipelineRunRequest(
            pipeline=_pipeline_of(state),
            params=dict(state.get("params") or {}),
            inputs=dict(analysis.inputs),
            reference=reference,
            session_id=session_id,
        )
        # Graceful shutdown (§13.1): a work dir with run artefacts means a
        # previous process was interrupted — attach via -resume instead of
        # launching a second run.
        resume = detect_run_state(work_dir) != "none"
        try:
            result = runner_fn(
                request,
                nextflow_config,
                run_id=run_id,
                work_dir=Path(work_dir),
                resume=resume,
            )
        except ValueError as exc:
            # Only the unpinned-reference failure (``check_reference``) is
            # converted into a manual-review HITL pause; every other runner
            # ValueError (parameter validation, reference mixing) still fails
            # the session as before. The unrelated run_id/work_dir ValueError
            # above is raised before this call and is therefore untouched.
            if _UNPINNED_REFERENCE_MARKER not in str(exc):
                raise
            state["hitl_pending"] = {
                "type": "manual_review",
                "content": {
                    "reason": "reference_unpinned",
                    "message": _UNPINNED_REFERENCE_MESSAGE,
                    "run_id": run_id,
                },
            }
            return state
        interventions = list(state.get("interventions") or [])
        current_request = request
        healed = False
        if result.exit_code != 0:
            # WP4 self-healing: strategy loop (max 2 interventions per run);
            # every re-run attaches via -resume with the modified request.
            result, current_request, interventions, healed = heal_with_strategies(
                request,
                result,
                runner_fn,
                nextflow_config,
                run_id,
                Path(work_dir),
                interventions,
                on_intervention,
            )
        if healed and result.exit_code != 0:
            # Agent retry (§13.1, max_agent_retries): re-read the failure log
            # into the message history, then attempt once more with the
            # healed request. An unrecognised failure (no strategy matched)
            # is not healed — the session just fails, as before WP4.
            failure = build_failure_context(Path(work_dir), result.exit_code)
            # T11.3: with max_agent_retries > 1 the same failure text must
            # not be appended on every iteration — only a genuinely new
            # failure context lands in the message history.
            last_failure_message: str | None = None
            for _ in range(max_agent_retries):
                # Plan §1.2 + §2.1: the LLM sees a compact JSON failure
                # observation (no raw log text) rendered through the single
                # centralized renderer; the log stays on disk, referenced by
                # path.
                failure_message = render_stage_observation(
                    StageResult(
                        stage="run",
                        status="failed",
                        summary=build_failure_payload(failure, work_dir, interventions),
                        escalation_hint="manual_review",
                    )
                )
                if failure_message != last_failure_message:
                    state["messages"].append(AIMessage(content=failure_message))
                    last_failure_message = failure_message
                result = runner_fn(
                    current_request,
                    nextflow_config,
                    run_id=run_id,
                    work_dir=Path(work_dir),
                    resume=True,
                )
                if result.exit_code == 0:
                    break
                failure = build_failure_context(Path(work_dir), result.exit_code)
            if result.exit_code != 0:
                # Self-healing exhausted (WP4, §13.1): pause for manual
                # review — the graph stops before the manual_review node
                # (session status waiting_hitl, pending type manual_review).
                state["hitl_pending"] = {
                    "type": "manual_review",
                    "content": {
                        "run_id": run_id,
                        "exit_code": result.exit_code,
                        "log_tail": failure.stderr_tail,
                        "interventions": interventions,
                    },
                }
        if result.exit_code == 0:
            # Audit №5: a successful run (including one healed by WP4
            # strategies) resolves the previous failures — reset the
            # consecutive-error counter so the generate fail-limit only
            # triggers on real consecutive errors.
            state["error_count"] = 0
        state["interventions"] = interventions
        state["run_result"] = {
            "run_id": result.run_id,
            "work_dir": str(result.work_dir),
            "exit_code": result.exit_code,
            "resumed": resume,
        }
        state["messages"].append(
            AIMessage(
                content=render_stage_observation(
                    StageResult(
                        stage="run",
                        status="ok",
                        summary={
                            "run_id": result.run_id,
                            "exit_code": result.exit_code,
                            "resumed": resume,
                        },
                        artifacts={"work_dir": str(result.work_dir)},
                    )
                )
            )
        )
        return state

    def interpret(state: AgentState) -> AgentState:
        run_result = state.get("run_result") or {}
        has_pipeline = pipeline is not None or state.get("pipeline") is not None
        # T9.1 (§12): extract metric outputs from the produced expected-output
        # files — without this the verdict always saw an empty dict and was
        # ``not_reproduced`` even for a perfect reproduction.
        state["outputs"] = {}
        if has_pipeline and run_result.get("exit_code", 0) == 0 and run_result.get("work_dir"):
            try:
                state["outputs"] = _extract_metric_outputs(
                    _pipeline_of(state), run_result["work_dir"]
                )
            except Exception:
                # Best-effort extraction in the worker thread (same policy as
                # provenance finalization): a malformed produced file must not
                # fail the session — the verdict then honestly reports the
                # missing metrics (§12).
                logger.exception("session %s: metric output extraction failed", session_id)
        if not has_pipeline:
            # Agent-only answer path (``LoomConfig.agent_fallback_enabled``):
            # no pipeline ran — the agent loop produced the answer. Render it
            # deterministically (no pipeline-oriented LLM interpretation, no
            # metric extraction); the report still goes through the standard
            # artifact/finalization pipeline.
            answer = _last_agent_solution(state)
            answer_summary: dict[str, Any] = {
                "verdict_hint": "answered",
                "key_findings": [answer] if answer else [],
                "caveats": [
                    (
                        "No registered pipeline matched the task; answered "
                        "directly by the agent (not a validated pipeline analysis)."
                    ),
                ],
            }
            report = render_interpretation_report(
                answer_summary,
                pipeline=None,
                run_id=None,
                exit_code=None,
                resumed=None,
            )
            state["report"] = report
            state["messages"].append(
                AIMessage(
                    content=render_stage_observation(
                        StageResult(stage="interpret", status="ok", summary={"report": report})
                    )
                )
            )
            return state
        interpretation: dict[str, Any] | None = None
        if stage_llm is not None:
            # Plan §3.2: the LLM interprets the results as STRICT JSON via
            # INTERPRET_TEMPLATE — it is never asked for Markdown.
            results_summary = json.dumps(
                {
                    "run_id": run_result.get("run_id"),
                    "exit_code": run_result.get("exit_code"),
                    "resumed": run_result.get("resumed"),
                    "outputs": state["outputs"],
                },
                ensure_ascii=False,
            )
            prompt = INTERPRET_TEMPLATE.format(
                task=_selector_task(state),
                pipeline_name=state.get("pipeline") or _pipeline_of(state).name,
                results_summary=results_summary,
            )
            interpretation = _valid_interpretation(_invoke_llm_json(stage_llm, prompt) or {})
        if interpretation is None:
            # Deterministic fallback (plan §3.2): no LLM or invalid JSON — an
            # honest empty interpretation keeps the report contract intact.
            interpretation = {
                "verdict_hint": "uncertain",
                "key_findings": [],
                "caveats": ["LLM interpretation unavailable; deterministic summary only."],
            }
        # The Markdown report is rendered OUTSIDE the LLM (plan §3.2): a pure
        # deterministic renderer turns the interpretation JSON into the report.
        report = render_interpretation_report(
            interpretation,
            pipeline=state.get("pipeline"),
            run_id=run_result.get("run_id"),
            exit_code=run_result.get("exit_code"),
            resumed=run_result.get("resumed"),
        )
        state["report"] = report
        state["messages"].append(
            AIMessage(
                content=render_stage_observation(
                    StageResult(stage="interpret", status="ok", summary={"report": report})
                )
            )
        )
        return state

    return StageNodes(
        select_pipeline_fn=select_pipeline,
        plan_fn=plan,
        prepare_params_fn=prepare_params,
        prepare_run_fn=prepare_run,
        run_pipeline_fn=run_pipeline_node,
        interpret_fn=interpret,
    )


def build_session_graph(
    analysis: AnalysisSpec,
    pipeline: PipelineSpec | None,
    reference: ReferenceEntry | None,
    llm: Any,
    execute_fn: Callable[[str, int], Any],
    runner_fn: Callable[..., RunResult],
    checkpointer: Any,
    hitl_config: HitlConfig,
    config: LoomConfig,
    session_id: str,
    self_critic: bool = False,
    *,
    registry: RegistryIndex | None = None,
    on_intervention: Callable[[dict], None] | None = None,
) -> Any:
    """Assemble the agent graph for one session (WP2, plan §2 WP1/WP2).

    Args:
        analysis: Validated analysis.yaml (explicit pipeline or the WP1
            selector path with ``pipeline: null``).
        pipeline: Resolved pipeline spec, or ``None`` in the selector path.
        reference: Resolved reference entry, or ``None``.
        llm: Chat model with ``invoke(messages)`` — also drives the selector.
        execute_fn: Code executor ``(code, timeout_s) -> ExecutionResult``.
        runner_fn: Pipeline launch function (see
            [loom/app/runner.py](loom/app/runner.py) ``default_runner_fn``).
        checkpointer: LangGraph checkpointer (``SqliteSaver`` in MVP).
        hitl_config: Which approve_* interrupts are enabled.
        config: Loom configuration (nextflow settings, timeout, selector
            threshold).
        session_id: Session identifier (checkpointer thread_id).
        self_critic: Insert the self-critic node after generate.
        registry: Registry index — required when ``analysis.pipeline`` is
            ``None`` (selector path, §7); ignored otherwise.
        on_intervention: WP4 callback publishing one intervention record
            (dict) — wired to the event bus (SSE kind ``intervention``).

    Returns:
        Compiled LangGraph with ``thread_id = session_id`` semantics.

    """
    stages = make_stage_nodes(
        analysis,
        pipeline,
        reference,
        config.nextflow,
        runner_fn,
        session_id,
        registry=registry,
        selector_llm=llm,
        selector_threshold=config.selector_confidence_threshold,
        on_intervention=on_intervention,
        max_agent_retries=config.max_agent_retries,
        selector_first_pass_samples=config.selector_first_pass_samples,
        stage_llm=llm,
        agent_fallback=config.agent_fallback_enabled,
    )
    return build_graph(
        llm=llm,
        system_prompt=SYSTEM_PROMPT,
        execute_fn=execute_fn,
        run_pipeline_fn=stages.run_pipeline_fn,
        checkpointer=checkpointer,
        hitl_config=hitl_config,
        self_critic=self_critic,
        timeout_s=config.timeout_seconds,
        context_recent_turns=config.context_recent_turns,
        context_max_observation_chars=config.context_max_observation_chars,
        select_pipeline_fn=stages.select_pipeline_fn,
        plan_fn=stages.plan_fn,
        prepare_params_fn=stages.prepare_params_fn,
        prepare_run_fn=stages.prepare_run_fn,
        interpret_fn=stages.interpret_fn,
        selector_mode=analysis.pipeline is None,
    )
