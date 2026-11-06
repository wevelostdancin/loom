"""Session graph assembly: stage nodes + graph build (WP1/WP2, T14).

Extracted from [loom/server/runner_service.py](loom/server/runner_service.py):
the graph-building code has no server dependencies (store/events live in the
service), so it belongs to the application layer consumed by both the CLI
and the HTTP API.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from langchain_core.messages import AIMessage, HumanMessage

from loom.core.agent_graph import AgentState, HitlConfig, build_graph
from loom.core.config import LoomConfig, NextflowConfig
from loom.core.observations import StageResult, render_stage_observation
from loom.core.prompts.system import SYSTEM_PROMPT
from loom.core.prompts.templates import INTERPRET_TEMPLATE, PLAN_TEMPLATE
from loom.execution.executor import CancellationToken, StepExecution
from loom.execution.models import (
    ExecutionPlan,
    PlanStatus,
    PlanStep,
    RunState,
    StepStatus,
)
from loom.execution.service import PlanService
from loom.explore.models import ChainSpec
from loom.healing.orchestration import heal_with_strategies
from loom.healing.strategies import build_failure_context, build_failure_payload
from loom.provenance.outputs import extract_metric_outputs
from loom.provenance.report import render_interpretation_report
from loom.provenance.verdict import Verdict, compute_qc_verdict
from loom.registry.enums import AnalysisType
from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec, PipelineSpec
from loom.registry.references import ReferenceEntry
from loom.runner.nextflow import PipelineRunRequest, detect_run_state
from loom.selector import build_fallback, candidate_details
from loom.selector import select_pipeline as classify_pipeline
from loom.selector.classifier import REASON_REGISTRY_EMPTY, _content_text

logger = logging.getLogger(__name__)

#: Backwards-compatible private name (tests import it).
_extract_metric_outputs = extract_metric_outputs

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
    qc_preflight_fn: Callable[[AgentState], AgentState] | None = None


#: Checkpointed state key holding the interpret node's explanation (§12):
#: ``{"verdict_hint": str, "key_findings": [str]}``. ``finalize_provenance``
#: reads it to choose ``not_reproduced_explained`` over
#: ``not_reproduced_unexplained``; it is written through a plain-dict cast
#: because ``AgentState`` does not declare these optional keys.
_VERDICT_HINT_KEY = "verdict_hint"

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

#: PlanRun/StepStatus values mapped onto the legacy ``run_result`` step statuses
#: the UI and the provenance report already understand.
_LEGACY_STEP_STATUS: dict[StepStatus, str] = {
    StepStatus.SUCCEEDED: "ok",
    StepStatus.SUCCEEDED_WITH_WARNINGS: "ok",
    StepStatus.FAILED: "failed",
    StepStatus.FAILED_OPTIONAL: "failed",
    StepStatus.SKIPPED: "skipped",
    StepStatus.CANCELLED: "cancelled",
    StepStatus.INTERRUPTED: "interrupted",
    StepStatus.PLANNED: "planned",
    StepStatus.RUNNING: "running",
}


def _progress_status(execution: StepExecution) -> str:
    """Legacy progress status of one finished step attempt (UI contract).

    A step that never ran because a dependency failed has no execution state:
    it reports ``skipped`` and still counts as completed, so the progress bar
    reaches 100 even when the plan failed.
    """
    if execution.state is None:
        return "skipped"
    if execution.state is RunState.SUCCEEDED:
        return "ok"
    if execution.state is RunState.ACCEPTED_WITHOUT_EXIT_CODE:
        return "ok"
    if execution.state is RunState.CANCELLED:
        return "cancelled"
    if execution.state is RunState.INTERRUPTED:
        return "interrupted"
    return "failed"


def _progress_payload(
    step: PlanStep, execution: StepExecution, completed: int, total: int
) -> dict[str, Any]:
    """One ``pipeline_progress`` payload — the existing UI field contract."""
    return {
        "step": step.id,
        "status": _progress_status(execution),
        "completed_steps": completed,
        "total_steps": total,
        "percent": 100 if completed >= total else (completed * 100) // total,
    }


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


def _store_interpretation(state: AgentState, interpretation: Mapping[str, Any]) -> None:
    """Publish the interpretation for ``finalize_provenance`` (§12).

    ``finalize`` reads ``verdict_hint``/``key_findings`` from the final graph
    state; ``AgentState`` does not declare them, so they are written through a
    plain-dict view rather than widening the shared state schema.
    """
    payload = cast("dict[str, Any]", state)
    payload[_VERDICT_HINT_KEY] = interpretation.get("verdict_hint")
    payload["key_findings"] = list(interpretation.get("key_findings") or [])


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
    require_pipeline_approval: bool = False,
    preflight_qc: bool = False,
    chain: ChainSpec | None = None,
    data_dir: str | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    plan_service: PlanService | None = None,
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
        chain: Chain the manifest named ``chain: <id>`` (planned execution,
            S6a). When set, the run node executes the chain as a DAG instead
            of one pipeline, and select/plan/params become deterministic.
        data_dir: Session data directory the chain inputs resolve against
            (``{data_dir}``, relative paths). Required when ``chain`` is set.
        on_progress: Callback receiving one ``pipeline_progress`` payload per
            finished plan step, e.g.
            ``{"step": "qc", "status": "ok", "completed_steps": 2,
            "total_steps": 2, "percent": 100}`` (the service publishes it on
            the session's event bus).
        plan_service: The session's PlanService — the only compile -> save ->
            execute path. Required by the chain and QC-preflight nodes; the
            single-pipeline node still launches through ``runner_fn`` until
            Task 6b moves it (documented 6a deviation).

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
        if chain is not None:
            # Planned execution (S6a): the manifest already named the chain,
            # so there is nothing to select — guess nothing, run the plan.
            state["pipeline"] = chain.id
            state["messages"].append(
                AIMessage(
                    content=(
                        f"Selected chain: {chain.id} (explicit in analysis.yaml; "
                        f"steps: {', '.join(step.id for step in chain.steps)})"
                    )
                )
            )
            return state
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
            if require_pipeline_approval:
                # Explore mode: the selector's choice is only a proposal. A
                # human confirms it before any compute is spent; approving
                # with another candidate fixes that choice in the graph state.
                state["hitl_pending"] = {
                    "type": "pipeline_choice",
                    "content": {
                        "pipeline": selection.pipeline,
                        "candidates": [selection.pipeline],
                        "candidate_details": candidate_details(registry, [selection.pipeline]),
                        "confidence": selection.confidence,
                        "reason": "explore mode requires pipeline confirmation",
                    },
                }
                state["messages"].append(
                    AIMessage(
                        content=(
                            "Explore mode: pipeline choice is waiting for human "
                            "confirmation before execution."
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
        if chain is not None:
            # A chain manifest IS the plan: every step and its pipeline are
            # already fixed, so the stage renders them instead of asking an
            # LLM to invent a second plan.
            plan_text = f"Plan for chain '{chain.id}':\n" + "\n".join(
                f"{index}. {step.id}: {step.pipeline}"
                for index, step in enumerate(chain.steps, start=1)
            )
            state["plan"] = plan_text
            state["messages"].append(
                AIMessage(
                    content=render_stage_observation(
                        StageResult(
                            stage="plan",
                            status="ok",
                            summary={
                                "chain": chain.id,
                                "steps": [
                                    {"id": step.id, "pipeline": step.pipeline}
                                    for step in chain.steps
                                ],
                                "plan": plan_text,
                                "source": "chain",
                            },
                        )
                    )
                )
            )
            return state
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
        if chain is not None:
            # Each step validates its own parameters inside the chain run; the
            # manifest's global parameters are only the base they override.
            state["params"] = dict(analysis.parameters)
            state["messages"].append(
                AIMessage(
                    content=render_stage_observation(
                        StageResult(
                            stage="params",
                            status="ok",
                            summary={
                                "chain": chain.id,
                                "parameters": state["params"],
                            },
                        )
                    )
                )
            )
            return state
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

    def _chain_base_inputs() -> dict[str, str]:
        """The manifest inputs as the chain compiler resolves them."""
        return {
            key: value.replace("{data_dir}", data_dir or "")
            for key, value in analysis.inputs.items()
        }

    def _compile_qc_plan(state: AgentState) -> ExecutionPlan | None:
        """The QC preflight as its own one-step plan, or None when not gated."""
        if not preflight_qc or plan_service is None or registry is None:
            return None
        if _pipeline_of(state).analysis_type == AnalysisType.QC_ASSESSMENT:
            return None
        try:
            qc_spec = registry.get("qc-fastq")
        except KeyError:
            # The preflight node reports qc_unverifiable with the actionable
            # reason; prepare_run must not fail the session over it.
            return None
        params = {
            parameter.name: parameter.default
            for parameter in qc_spec.parameters
            if parameter.default is not None
        }
        return plan_service.compile_preflight(
            "qc-fastq", inputs=dict(analysis.inputs), params=params
        )

    def prepare_run(state: AgentState) -> AgentState:
        """Fix run_id/work_dir and the plan revisions BEFORE the run blocks (§13.1).

        The checkpoint taken after this node is what allows a server restart
        to resume: ``run_id``/``work_dir`` are fixed here, and so is the
        ``plan_id``/``revision`` the run nodes execute. A resumed node loads
        the stored revision from PlanStore and never recompiles it (spec §4.3).
        """
        if state.get("run_id"):
            return state  # already fixed in a previous checkpoint (resume)
        timestamp = time.strftime("%Y%m%dT%H%M%S")
        run_id = f"{session_id}-{timestamp}-{uuid.uuid4().hex[:8]}"
        state["run_id"] = run_id
        state["work_dir"] = str(Path(nextflow_config.work_dir) / run_id)
        if plan_service is None:
            return state
        # The preflight revision is activated first so the main plan stays the
        # session's active one (recovery loads the active plan, spec §4.3).
        qc_plan = _compile_qc_plan(state)
        if qc_plan is not None:
            plan_service.save(qc_plan)
            state["qc_plan"] = {"plan_id": qc_plan.plan_id, "revision": qc_plan.revision}
        if chain is not None:
            plan = plan_service.compile_chain(chain, inputs=_chain_base_inputs())
            plan_service.save(plan)
            state["active_plan"] = {"plan_id": plan.plan_id, "revision": plan.revision}
        return state

    def run_chain(state: AgentState) -> AgentState:
        """Execute the checkpointed chain plan and project its PlanRun (S6a).

        The plan was compiled and saved by ``prepare_run`` before this node
        blocked, so a resumed session loads the same revision instead of
        planning again. Every step is a write-ahead RunRecord of the one
        PlanExecutor: its declared outputs are verified, a matched failure is
        repaired by a new immutable revision (never by mutating this one), and
        the progress callback keeps the existing ``pipeline_progress`` payload.
        """
        spec = chain
        assert spec is not None  # dispatched only when a chain was resolved
        if plan_service is None:
            raise ValueError("chain execution requires a plan service")
        run_id = state.get("run_id")
        work_dir = state.get("work_dir")
        if run_id is None or work_dir is None:
            raise ValueError("run_id/work_dir missing from state: prepare_run must run first")
        plan_ref = state.get("active_plan")
        if not plan_ref:
            raise ValueError("no active plan in state: prepare_run must compile it first")
        plan = plan_service.load(plan_ref["plan_id"], plan_ref["revision"])
        chain_root = Path(work_dir)

        def report_step(
            completed: int, total: int, step: PlanStep, execution: StepExecution
        ) -> None:
            """Publish the finished-step percent (the chain progress contract)."""
            if on_progress is None:
                return
            on_progress(_progress_payload(step, execution, completed, total))

        run, interventions = plan_service.execute_with_repairs(
            plan,
            token=CancellationToken(),
            on_step_done=report_step,
            interventions=state.get("interventions") or [],
            on_intervention=on_intervention,
        )
        state["interventions"] = interventions
        steps: list[dict[str, Any]] = [
            {
                "id": step.step_id,
                "status": _LEGACY_STEP_STATUS[step.status],
                "run_id": step.run_id,
                "work_dir": step.work_dir or str(chain_root / step.step_id),
                "exit_code": step.exit_code,
            }
            for step in run.steps
        ]
        succeeded = run.status in (PlanStatus.SUCCEEDED, PlanStatus.SUCCEEDED_WITH_WARNINGS)
        exit_code = 0 if succeeded else 1
        state["run_result"] = {
            "run_id": run_id,
            "work_dir": str(chain_root),
            "exit_code": exit_code,
            "chain": spec.id,
            "steps": steps,
            "plan_id": run.plan_id,
            "plan_revision": run.revision,
            "plan_status": run.status.value,
        }
        if succeeded:
            state["error_count"] = 0
        summary: dict[str, Any] = {
            "chain": spec.id,
            "exit_code": exit_code,
            "plan_id": run.plan_id,
            "revision": run.revision,
            "steps": [
                {"id": item["id"], "status": item["status"], "exit_code": item["exit_code"]}
                for item in steps
            ],
        }
        errors = {step.step_id: step.error for step in run.steps if step.error}
        if errors:
            summary["errors"] = errors
        state["messages"].append(
            AIMessage(
                content=render_stage_observation(
                    StageResult(
                        stage="run",
                        status="ok" if succeeded else "failed",
                        summary=summary,
                        artifacts={"work_dir": str(chain_root)} if succeeded else {},
                    )
                )
            )
        )
        failed = next(
            (
                step
                for step in run.steps
                if step.status in (StepStatus.FAILED, StepStatus.FAILED_OPTIONAL)
            ),
            None,
        )
        if failed is not None and failed.work_dir:
            # The LLM sees a compact JSON failure observation; the raw log stays
            # on disk and is referenced by path (plan §1.2).
            failure = build_failure_context(Path(failed.work_dir), failed.exit_code)
            state["messages"].append(
                AIMessage(
                    content=render_stage_observation(
                        StageResult(
                            stage="run",
                            status="failed",
                            summary=build_failure_payload(failure, failed.work_dir, interventions),
                            escalation_hint="manual_review",
                        )
                    )
                )
            )
        return state

    def run_pipeline_node(state: AgentState) -> AgentState:
        if chain is not None:
            return run_chain(state)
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
        # launching a second run. A LIVE process is never a reason to launch:
        # a duplicate Nextflow on the same work dir corrupts the run state.
        run_state = detect_run_state(work_dir)
        if run_state == "live":
            raise RuntimeError(
                f"a Nextflow process is already running in {work_dir}; refusing "
                "to launch a duplicate (resolve the orphan process first)"
            )
        resume = run_state == "finished"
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
        # A chain run (S6a) keeps its outputs under each step's work dir: there
        # is no single output set to compare against one pipeline's globs.
        if (
            has_pipeline
            and run_result.get("exit_code", 0) == 0
            and run_result.get("work_dir")
            and not run_result.get("steps")
        ):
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
            _store_interpretation(state, answer_summary)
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
        _store_interpretation(state, interpretation)
        # The Markdown report is rendered OUTSIDE the LLM (plan §3.2): a pure
        # deterministic renderer turns the interpretation JSON into the report.
        report = render_interpretation_report(
            interpretation,
            pipeline=state.get("pipeline"),
            run_id=run_result.get("run_id"),
            exit_code=run_result.get("exit_code"),
            resumed=run_result.get("resumed"),
            steps=run_result.get("steps"),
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

    def qc_preflight(state: AgentState) -> AgentState:
        """Optional QC gate: run qc-fastq and pause on non-passing data.

        The main pipeline never starts until the QC result is a pass, or a
        human explicitly forces it. The preflight is a one-step plan of its own
        revision; its RunRecords make a re-entry reuse the verified QC result
        instead of launching the QC pipeline a second time.
        """
        if not preflight_qc:
            return state
        main_pipeline = _pipeline_of(state)
        if main_pipeline.analysis_type == AnalysisType.QC_ASSESSMENT:
            return state
        if state.get("qc_approved"):
            state["hitl_pending"] = None
            return state
        if registry is None:
            raise ValueError("QC preflight requires a pipeline registry")
        try:
            qc_spec = registry.get("qc-fastq")
        except KeyError:
            state["qc_preflight"] = {
                "verdict": "qc_unverifiable",
                "reason": "qc-fastq pipeline is not in the registry",
            }
            state["hitl_pending"] = {
                "type": "qc_gate",
                "content": dict(state.get("qc_preflight") or {}),
            }
            state["messages"].append(
                AIMessage(
                    content=render_stage_observation(
                        StageResult(
                            stage="qc_preflight",
                            status="failed",
                            summary=dict(state.get("qc_preflight") or {}),
                            escalation_hint="qc_gate",
                        )
                    )
                )
            )
            return state
        work_dir_raw = state.get("work_dir")
        if work_dir_raw is None:
            raise ValueError("work_dir missing from state: prepare_run must run first")
        plan_ref = state.get("qc_plan")
        if plan_service is None or not plan_ref:
            raise ValueError(
                "QC preflight requires a compiled plan: prepare_run must compile it first"
            )
        qc_plan = plan_service.load(plan_ref["plan_id"], plan_ref["revision"])
        # The preflight revision is activated before the main plan, so it is
        # superseded by design: replay it explicitly instead of bypassing the
        # ledger. The main lineage keeps the active-pointer guard.
        plan_run = plan_service.execute(qc_plan, allow_superseded=True)
        step_run = plan_run.steps[0] if plan_run.steps else None
        qc_work_dir = (
            Path(step_run.work_dir)
            if step_run is not None and step_run.work_dir
            else Path(work_dir_raw) / "qc_preflight"
        )
        outputs: dict[str, Any] = {}
        qc_error: str | None = None
        if plan_run.status in (PlanStatus.SUCCEEDED, PlanStatus.SUCCEEDED_WITH_WARNINGS):
            outputs = _extract_metric_outputs(qc_spec, qc_work_dir)
        elif step_run is not None:
            # A zero-byte summary is an empty_output failure: the step never
            # counts as a passing preflight, whatever exit code it reported.
            qc_error = step_run.error or f"QC step {step_run.status.value}"
        else:
            qc_error = "QC plan produced no step result"
        verdict = compute_qc_verdict(outputs, qc_spec.thresholds)
        content: dict[str, Any] = {
            "verdict": verdict.verdict.value,
            "category": verdict.category.value,
            "metrics": [
                {
                    "name": item.name,
                    "value": item.value,
                    "threshold": item.threshold,
                    "passed": item.passed,
                    "direction": item.direction,
                }
                for item in verdict.metrics
            ],
            "outputs": {
                key: value
                for key, value in outputs.items()
                if isinstance(value, (bool, int, float, str))
            },
            "work_dir": str(qc_work_dir),
        }
        if qc_error:
            content["error"] = qc_error
        state["qc_preflight"] = content
        if verdict.verdict is Verdict.QC_PASS:
            state["messages"].append(
                AIMessage(
                    content=render_stage_observation(
                        StageResult(
                            stage="qc_preflight",
                            status="ok",
                            summary=content,
                        )
                    )
                )
            )
            return state
        state["hitl_pending"] = {"type": "qc_gate", "content": content}
        state["messages"].append(
            AIMessage(
                content=render_stage_observation(
                    StageResult(
                        stage="qc_preflight",
                        status="failed",
                        summary=content,
                        escalation_hint="qc_gate",
                    )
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
        qc_preflight_fn=qc_preflight,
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
    require_pipeline_approval: bool = False,
    preflight_qc: bool = False,
    chain: ChainSpec | None = None,
    data_dir: str | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    plan_service: PlanService | None = None,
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
        require_pipeline_approval: Explore mode — pause for a human even when
            the selector is confident. Reproduce runs never take this path.
        chain: Chain named by the analysis manifest (planned execution, S6a).
        data_dir: Session data directory the chain inputs resolve against.
        on_progress: Plan step callback publishing ``pipeline_progress``.
        plan_service: The session's PlanService (compile -> save -> execute);
            required by the chain and QC-preflight nodes.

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
        require_pipeline_approval=require_pipeline_approval,
        preflight_qc=preflight_qc,
        chain=chain,
        data_dir=data_dir,
        on_progress=on_progress,
        plan_service=plan_service,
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
        qc_preflight_fn=stages.qc_preflight_fn,
        preflight_qc=preflight_qc,
        # A manifest that names a chain needs no selector round trip: the
        # chain's steps are the plan, selected deterministically (S6a).
        selector_mode=analysis.pipeline is None and chain is None,
    )
