# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
"""Provenance finalization: verdict → artifacts → report (WP5, §12, §14).

Extracted from [loom/server/runner_service.py](loom/server/runner_service.py)
(T14): the finalization pipeline belongs to the provenance domain. The server
service calls :func:`finalize_provenance` from its ``_finish`` hook; the
store/events/config dependencies are injected so this module stays free of
the server layer.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loom.core.config import LoomConfig
from loom.corpus.store import SqliteCorpusStore
from loom.execution.models import ExecutionPlan, RunState, VerificationState
from loom.execution.plan_store import PlanNotFound, PlanStore
from loom.llm.cost import render_usage_summary
from loom.provenance.agent_facts import AgentFacts, ProvenanceError, build_agent_facts
from loom.provenance.artifacts import LocalStore
from loom.provenance.environment import environment_facts
from loom.provenance.etl import build_crate, save_crate, validate_crate
from loom.provenance.expected import load_expected_results
from loom.provenance.outputs import extract_metric_outputs
from loom.provenance.report import generate_report, render_agent_report
from loom.provenance.report_sections import render_research_report
from loom.provenance.verdict import (
    VerdictResult,
    compute_qc_verdict,
    compute_verdict,
    explain_divergence,
)
from loom.registry.enums import AnalysisType
from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec, PipelineSpec
from loom.runner.stream import read_trace

if TYPE_CHECKING:
    from loom.events import EventBus
    from loom.store import SessionStore

logger = logging.getLogger(__name__)


def _manifest_dir(values: Mapping[str, Any], explicit: str | Path | None) -> Path:
    """Directory the manifest's expected_results paths are relative to.

    Resolution order (§12): the driver-supplied manifest_dir argument, then a
    manifest_dir entry in the graph state. There is deliberately no cwd
    fallback: resolving a paper's files against the server's working
    directory can compare a run against the wrong file.
    """
    if explicit is not None:
        return Path(explicit)
    from_state = values.get("manifest_dir")
    if isinstance(from_state, (str, Path)):
        return Path(from_state)
    raise ValueError(
        "manifest_dir is required to resolve analysis.expected_results; "
        "refusing to use the process cwd"
    )


#: Hints the runtime writes about the run itself, not about a divergence. A
#: successful exit explains nothing about a metric that missed its threshold,
#: and calling it an explanation would make not_reproduced_unexplained
#: unreachable for exactly the case the report calls the interesting one.
_NOT_AN_EXPLANATION = frozenset({"run completed (exit 0)", "no pipeline run"})


def _explained(values: Mapping[str, Any]) -> str | None:
    """Failure explanation from the interpret node, if it recorded one.

    The interpret node stores its strict-JSON result under ``verdict_hint``
    (plus ``key_findings``); a hint is preferred, and the findings are joined
    when only those are available. ``None`` keeps the verdict
    ``not_reproduced_unexplained`` (§12).

    A deterministic runtime note ("run completed", "no pipeline run") is not an
    explanation: the run finishing is the premise of comparing metrics, not a
    reason for them to disagree.
    """
    hint = values.get("verdict_hint")
    if isinstance(hint, str) and hint.strip():
        stripped = hint.strip()
        if stripped in _NOT_AN_EXPLANATION:
            # The runtime explained the run, not a divergence: the output
            # listing under key_findings is evidence, not a cause, so it must
            # not be promoted to an explanation either.
            return None
        return stripped
    findings = values.get("key_findings")
    if isinstance(findings, Sequence) and not isinstance(findings, (str, bytes)):
        joined = "; ".join(str(item).strip() for item in findings if str(item).strip())
        if joined and joined not in _NOT_AN_EXPLANATION:
            return joined
    return None


def _run_steps(run_result: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Steps of a planned chain run, in chain order (S6a).

    A single-pipeline plan records its one step too (Task 6b), but it is not
    a chain: its trace, crate and report keep the single-run shape, so only a
    run_result that names its chain aggregates steps here.
    """
    if not run_result.get("chain"):
        return []
    raw = run_result.get("steps")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    return [step for step in raw if isinstance(step, Mapping)]


def _step_traces(steps: Sequence[Mapping[str, Any]]) -> list[tuple[Mapping[str, Any], Path]]:
    """``(step, trace.txt)`` for every chain step that wrote a trace file (S6a)."""
    traces: list[tuple[Mapping[str, Any], Path]] = []
    for step in steps:
        work_dir = step.get("work_dir")
        if not isinstance(work_dir, (str, Path)):
            continue
        path = Path(work_dir) / "trace.txt"
        if path.is_file():
            traces.append((step, path))
    return traces


def _trace_name(step: Mapping[str, Any]) -> str:
    """Artifact name of one step's trace (unique per step in the crate hasPart)."""
    return f"trace-{step.get('id') or 'step'}.txt"


def _store_traces(
    artifacts: LocalStore,
    store: SessionStore,
    session_id: str,
    traces: Sequence[tuple[Mapping[str, Any], Path]],
) -> tuple[list[Path], list[tuple[str, str]]]:
    """Copy every step trace into the artifact store; return ones for the crate.

    The crate names a File by its basename, so two step traces both called
    ``trace.txt`` would collide on ``data/trace.txt`` — the crate therefore
    points at the per-step artifact copies (``trace-<id>.txt``), which also
    makes every ``hasPart`` entry an actual stored artifact.

    Returns:
        The paths to put in the crate plus ``(step id, artifact key)`` pairs.

    """
    files: list[Path] = []
    refs: list[tuple[str, str]] = []
    for step, path in traces:
        key = artifacts.put_file(session_id, _trace_name(step), path)
        store.add_artifact(session_id, "trace", key)
        refs.append((str(step.get("id") or "step"), key))
        copy = artifacts.local_path(key)
        files.append(copy if copy is not None else path)
    return files, refs


@dataclass(frozen=True)
class ProvenanceResult:
    """The artifacts a done session must have produced, plus its evidence.

    facts is the AgentFacts the crate was built from. The done gate applies
    missing_evidence()/done_blocker() to it, so a session cannot be done when
    the evidence behind its crate is incomplete (graph and agent paths alike).
    """

    crate_key: str
    report_key: str
    facts: AgentFacts | None = None

    def __post_init__(self) -> None:
        if not self.crate_key:
            raise ValueError("provenance result needs a crate key")
        if not self.report_key:
            raise ValueError("provenance result needs a report key")


def _facts_document(facts: AgentFacts) -> bytes:
    """Deterministic bytes of the stored facts artifact."""
    return json.dumps(
        facts.model_dump(mode="json"), indent=2, sort_keys=True, ensure_ascii=False
    ).encode("utf-8")


def _store_facts(
    artifacts: LocalStore, store: SessionStore, session_id: str, facts: AgentFacts
) -> tuple[str, str, str]:
    """Store the facts document; return (name, sha256, artifact key)."""
    data = _facts_document(facts)
    key = artifacts.put_bytes(session_id, "agent-facts.json", data)
    store.add_artifact(session_id, "agent_facts", key)
    return "agent-facts.json", hashlib.sha256(data).hexdigest(), key


def _store_run_traces(
    artifacts: LocalStore, store: SessionStore, session_id: str, facts: AgentFacts
) -> dict[str, tuple[str, str]]:
    """Copy every run trace; return run_id -> (artifact name, sha256)."""
    traces: dict[str, tuple[str, str]] = {}
    for run in facts.runs:
        if run.trace_path is None:
            continue
        source = Path(run.trace_path)
        if not source.is_file():
            continue
        data = source.read_bytes()
        name = f"trace-{run.run_id}.txt"
        key = artifacts.put_bytes(session_id, name, data)
        store.add_artifact(session_id, "trace", key)
        traces[run.run_id] = (name, hashlib.sha256(data).hexdigest())
    return traces


def _save_crate(
    artifacts: LocalStore,
    store: SessionStore,
    session_id: str,
    crate: Mapping[str, Any],
    *,
    interventions: Sequence[Mapping[str, Any]] | None = None,
    verdict: str | None = None,
    thresholds: Mapping[str, float] | None = None,
) -> str:
    """Write the crate artifact; a validation failure never withholds it (T9.2)."""
    with tempfile.TemporaryDirectory(prefix="loom-crate-") as tmp:
        crate_dir = save_crate(
            crate,
            tmp,
            interventions=interventions,
            verdict=verdict,
            thresholds=thresholds,
        )
        key = artifacts.put_file(
            session_id, "ro-crate-metadata.json", crate_dir / "ro-crate-metadata.json"
        )
        try:
            validate_crate(crate_dir)
        except Exception as exc:
            logger.warning("session %s: RO-Crate validation failed: %s", session_id, exc)
    store.add_artifact(session_id, "ro_crate", key)
    return key


def _graph_facts(
    store: SessionStore,
    session_id: str,
    values: Mapping[str, Any],
    config: LoomConfig,
) -> AgentFacts:
    """Facts of a planned session: the plan root the driver executed, plus the ledger."""
    plan: ExecutionPlan | None = None
    reference = values.get("active_plan")
    if isinstance(reference, Mapping):
        plan_id = reference.get("plan_id")
        revision = reference.get("revision")
        if isinstance(plan_id, str) and isinstance(revision, int):
            try:
                plan = PlanStore(store).load(plan_id, revision)
            except (PlanNotFound, ValueError):
                plan = None
    return build_agent_facts(
        store,
        session_id,
        plan=plan,
        environment=environment_facts(config),
        interventions=list(values.get("interventions") or []),
    )


def _trace_evidence(
    artifacts: LocalStore,
    store: SessionStore,
    session_id: str,
    *,
    work_dir: str | Path | None,
    steps: Sequence[Mapping[str, Any]],
) -> tuple[list[Path], list[Any], dict[str, str]]:
    """Copy the run trace(s) and return (crate files, trace events, artifact refs).

    A chain keeps every step's trace; a single run keeps its one file. The
    copies are named after the step so two step traces never collide on
    data/trace.txt.
    """
    refs: dict[str, str] = {}
    if steps:
        traces = _step_traces(steps)
        files, stored = _store_traces(artifacts, store, session_id, traces)
        for step_id, key in stored:
            refs[f"trace:{step_id}"] = key
        events = [event for _, path in traces for event in read_trace(path)]
        return files, events, refs
    trace_path = Path(work_dir) / "trace.txt" if work_dir else None
    if trace_path is not None and trace_path.is_file():
        key = artifacts.put_file(session_id, "trace.txt", trace_path)
        store.add_artifact(session_id, "trace", key)
        refs["trace"] = key
        return [trace_path], read_trace(trace_path), refs
    return [], [], refs


def finalize_provenance(
    store: SessionStore,
    events: EventBus,
    config: LoomConfig,
    session_id: str,
    values: Mapping[str, Any],
    context: tuple[AnalysisSpec, PipelineSpec | None, RegistryIndex],
    *,
    manifest_dir: str | Path | None = None,
) -> ProvenanceResult:
    """Synchronous provenance finalization (WP5 hook, §12, §14).

    values is the drive's projected state (the deterministic driver's durable
    mapping); context is the (analysis, pipeline, registry) tuple resolved by
    the drive (T11.5) — no second context load. The crate and the report are
    built from AgentFacts (plans, runs, frozen hashes, traces, environment,
    approvals); the projected text is never evidence.

    Returns:
        The written crate and report keys (a done session must carry both).

    """
    values = dict(values or {})
    analysis, pipeline, registry = context
    session = store.get_session(session_id) or {}
    mode = str(session.get("mode") or "explore")
    run_result = values.get("run_result") or {}
    # No default: a missing exit code is unknown, never 0.
    exit_code = run_result.get("exit_code")
    failed_run = exit_code not in (None, 0)
    facts = _graph_facts(store, session_id, values, config)
    artifacts = LocalStore(config.artifact_root)
    facts_name, facts_sha, facts_key = _store_facts(artifacts, store, session_id, facts)
    run_traces = _store_run_traces(artifacts, store, session_id, facts)
    fact_interventions = [record.model_dump(mode="json") for record in facts.interventions]
    ground_truth: Mapping[str, Any] | None = analysis.ground_truth
    expected_thresholds: dict[str, float] = {}
    if analysis.expected_results is not None:
        base_dir = _manifest_dir(values, manifest_dir)
        loaded = load_expected_results(analysis.expected_results, base_dir)
        declared_thresholds = loaded.pop("thresholds", {})
        expected_thresholds = {
            str(name): float(value) for name, value in declared_thresholds.items()
        }
        # File-backed expected results replace the flat ground_truth map: the
        # metrics need label sets and gene -> log2FC mappings, not strings.
        if loaded:
            ground_truth = loaded
        else:
            logger.warning(
                "session %s: expected_results declared but no file loaded — "
                "falling back to analysis.ground_truth",
                session_id,
            )
    is_qc = pipeline is not None and pipeline.analysis_type == AnalysisType.QC_ASSESSMENT
    if not ground_truth and not is_qc:
        # No verdict is possible without expected results (§12) — but the
        # session still owes a facts-first report and a crate. The graph's
        # rendered interpretation is appended as the Interpretation section;
        # it never becomes a fact of the report.
        work_dir = run_result.get("work_dir") or values.get("work_dir")
        steps = _run_steps(run_result)
        crate_files, trace_events, _trace_refs = _trace_evidence(
            artifacts, store, session_id, work_dir=work_dir, steps=steps
        )
        qc_preflight = values.get("qc_preflight")
        if isinstance(qc_preflight, Mapping):
            qc_key = artifacts.put_bytes(
                session_id,
                "qc_preflight.json",
                json.dumps(dict(qc_preflight), ensure_ascii=False).encode("utf-8"),
            )
            store.add_artifact(session_id, "qc_preflight", qc_key)
        thresholds = dict(pipeline.thresholds) if pipeline is not None else {}
        crate = build_crate(
            session_id,
            trace_events,
            params=dict(values.get("params") or {}),
            interventions=fact_interventions,
            files=crate_files,
            verdict=None,
            thresholds=thresholds,
            facts=facts,
            facts_file=facts_name,
            facts_sha256=facts_sha,
            traces=run_traces,
        )
        crate_key = _save_crate(
            artifacts,
            store,
            session_id,
            crate,
            interventions=fact_interventions,
            thresholds=thresholds,
        )
        report_md = render_agent_report(
            session_id,
            facts,
            str(values.get("report") or ""),
            mode=mode,
            decisions=store.decisions(session_id),
            cost=render_usage_summary(store.get_cost_summary(session_id)),
        )
        report_key = artifacts.put_bytes(session_id, "report.md", report_md.encode("utf-8"))
        store.add_artifact(session_id, "report", report_key)
        if pipeline is None:
            logger.info(
                "session %s: no usable ground truth — verdict skipped,"
                " facts-first agent crate and report written (WP5, §12, §14)",
                session_id,
            )
        else:
            logger.info(
                "session %s: pipeline '%s' ran without expected results —"
                " verdict skipped, execution-only crate written",
                session_id,
                pipeline.name,
            )
        return ProvenanceResult(crate_key=crate_key, report_key=report_key, facts=facts)
    if pipeline is None:
        # T10.10: selector path — the chosen pipeline lives in the graph
        # state (select node / HITL approve), not in analysis.yaml; resolve
        # it from the registry so thresholds/analysis_type are populated.
        selected = values.get("pipeline")
        if selected:
            try:
                pipeline = registry.get(str(selected))
            except KeyError:
                logger.warning(
                    "session %s: selected pipeline %r is not in the registry "
                    "— verdict computed without thresholds",
                    session_id,
                    selected,
                )
    thresholds = dict(pipeline.thresholds) if pipeline is not None else {}
    # §12: a paper-reported bar overrides the pipeline placeholder threshold.
    thresholds.update(expected_thresholds)
    analysis_type = pipeline.analysis_type if pipeline is not None else None
    interventions = list(values.get("interventions") or [])
    outputs = dict(values.get("outputs") or {})
    # A failed run has no explanation in the state by construction: record the
    # exit code so the verdict is «not reproduced (explained)» instead of an
    # unexplained failure that the report cannot justify (12).
    explained = _explained(values)
    if explained is None and failed_run:
        explained = f"pipeline failed (exit_code={exit_code})"
    # The divergence of the two tables is evidence the data supports (which
    # keys are missing, which changed sign, how far the magnitudes drifted).
    # It is NOT an explanation: promoting a symptom to "explained" would make
    # not_reproduced_unexplained unreachable and hide the case the report
    # calls the interesting one.
    divergence = explain_divergence(ground_truth or {}, outputs)
    result = compute_verdict(
        ground_truth or {},
        outputs,
        thresholds,
        interventions,
        analysis_type=analysis_type,
        explained=explained,
        divergence=divergence,
    )
    if result.metrics or failed_run:
        store.save_verdict(
            session_id,
            result.verdict.value,
            json.dumps(thresholds, ensure_ascii=False),
            len(interventions),
            category=result.category.value,
            metrics_json=_metrics_json(result),
        )
        events.publish(
            session_id,
            "verdict",
            {
                "verdict": result.verdict.value,
                "category": result.category.value,
                "interventions_count": len(interventions),
                "authoritative": mode == "reproduce",
                "divergence": result.divergence,
            },
        )
    else:
        # No threshold produced a metric: persisting a negative verdict would
        # turn a configuration mistake into an audit record. The report still
        # says that no metric was computed.
        logger.warning(
            "session %s: no metric could be evaluated (thresholds: %s) — verdict skipped",
            session_id,
            sorted(thresholds),
        )

    artifact_refs = {}
    qc_preflight = values.get("qc_preflight")
    if isinstance(qc_preflight, Mapping):
        qc_key = artifacts.put_bytes(
            session_id,
            "qc_preflight.json",
            json.dumps(dict(qc_preflight), ensure_ascii=False).encode("utf-8"),
        )
        store.add_artifact(session_id, "qc_preflight", qc_key)
        artifact_refs["qc_preflight"] = qc_key
    work_dir = run_result.get("work_dir") or values.get("work_dir")
    steps = _run_steps(run_result)
    crate_files, trace_events, trace_refs = _trace_evidence(
        artifacts, store, session_id, work_dir=work_dir, steps=steps
    )
    artifact_refs.update(trace_refs)

    # RO-Crate (§14): build/save never need the optional package; round-trip
    # validation runs only when rocrate is installed. The facts are always
    # part of the crate, even for a run without a trace.
    crate = build_crate(
        session_id,
        trace_events,
        params=dict(values.get("params") or {}),
        interventions=fact_interventions,
        files=crate_files,
        verdict=result.verdict.value,
        thresholds=thresholds,
        facts=facts,
        facts_file=facts_name,
        facts_sha256=facts_sha,
        traces=run_traces,
    )
    crate_key = _save_crate(
        artifacts,
        store,
        session_id,
        crate,
        interventions=fact_interventions,
        verdict=result.verdict.value,
        thresholds=thresholds,
    )
    artifact_refs["ro_crate"] = crate_key
    artifact_refs["agent_facts"] = facts_key

    # Markdown report (§14.2: the report is part of the crate hasPart).
    # WP6: the usage section is the real token aggregate from the costs table.
    report_md = generate_report(
        session_id,
        result,
        thresholds,
        interventions,
        artifact_refs,
        pipeline=pipeline.name if pipeline is not None else None,
        run_id=run_result.get("run_id"),
        cost=render_usage_summary(store.get_cost_summary(session_id)),
        mode=mode,
        qc_preflight=qc_preflight if isinstance(qc_preflight, Mapping) else None,
        steps=steps or None,
    )
    report_key = artifacts.put_bytes(session_id, "report.md", report_md.encode("utf-8"))
    store.add_artifact(session_id, "report", report_key)
    return ProvenanceResult(crate_key=crate_key, report_key=report_key, facts=facts)


def _run_pipelines(facts: AgentFacts) -> dict[tuple[str, int, str], str]:
    """(plan_id, revision, step_id) -> pipeline name from the stored plan bodies."""
    pipelines: dict[tuple[str, int, str], str] = {}
    for plan in facts.plans:
        for step in plan.steps:
            if step.pipeline:
                pipelines[(plan.plan_id, plan.revision, step.id)] = step.pipeline
    return pipelines


def _metrics_json(result: VerdictResult) -> str | None:
    """Per-metric evidence as JSON, or None when nothing was computed.

    The inspector draws one bullet chart per row (value against its
    threshold), so the operator sees why a verdict was reached without
    opening the Markdown report. An empty list is stored as NULL: a chart
    of nothing is not evidence.
    """
    rows = [
        {
            "name": metric.name,
            # NaN/inf cannot be represented in JSON (and starlette refuses
            # it): a non-finite metric is "not computed", stored as null.
            "value": metric.value
            if metric.value is not None and math.isfinite(metric.value)
            else None,
            # A non-finite threshold is unknown, not zero: zero would draw a
            # tick at the origin and claim a requirement nobody declared.
            "threshold": metric.threshold if math.isfinite(metric.threshold) else None,
            "passed": metric.passed,
            "direction": metric.direction,
        }
        for metric in result.metrics
    ]
    return json.dumps(rows, ensure_ascii=False) if rows else None


def _qc_verdict_for_agent(
    facts: AgentFacts, registry: RegistryIndex
) -> tuple[VerdictResult, PipelineSpec] | None:
    """The QC verdict of the latest verified QC run, or None.

    The graph path computes the same verdict in its QC preflight node; this is
    the agent drive's finish hook. Only a run whose outputs were verified is
    read, and a QC pipeline without a single computable metric yields no
    verdict (empty thresholds are a configuration mistake, not a fail).
    """
    pipelines = _run_pipelines(facts)
    for run in reversed(facts.runs):
        if not run.work_dir:
            continue
        if run.state not in (RunState.SUCCEEDED, RunState.ACCEPTED_WITHOUT_EXIT_CODE):
            continue
        if run.verification_state is not VerificationState.VERIFIED:
            continue
        name = pipelines.get((run.plan_id, run.revision, run.step_id))
        if name is None:
            continue
        try:
            spec = registry.get(name)
        except KeyError:
            continue
        if spec.analysis_type is not AnalysisType.QC_ASSESSMENT:
            continue
        outputs = extract_metric_outputs(spec, run.work_dir)
        if not outputs:
            continue
        result = compute_qc_verdict(outputs, spec.thresholds)
        if not any(metric.value is not None for metric in result.metrics):
            continue
        return result, spec
    return None


def _record_agent_verdict(
    store: SessionStore,
    events: EventBus | None,
    session_id: str,
    facts: AgentFacts,
    registry: RegistryIndex,
) -> None:
    """Persist and publish the agent run's QC verdict, when it has metrics.

    The row and the event use the same shape as the graph path so the UI and
    the audit trail see one verdict, not two dialects. A quality verdict is
    never a reproducibility claim, so authoritative stays False.
    """
    found = _qc_verdict_for_agent(facts, registry)
    if found is None:
        return
    result, spec = found
    thresholds = dict(spec.thresholds)
    store.save_verdict(
        session_id,
        result.verdict.value,
        json.dumps(thresholds, ensure_ascii=False),
        result.interventions_count,
        category=result.category.value,
        metrics_json=_metrics_json(result),
    )
    if events is not None:
        events.publish(
            session_id,
            "verdict",
            {
                "verdict": result.verdict.value,
                "category": result.category.value,
                "interventions_count": result.interventions_count,
                "authoritative": False,
            },
        )
    logger.info(
        "session %s: QC verdict %s from pipeline '%s'",
        session_id,
        result.verdict.value,
        spec.name,
    )


def _research_section(
    store: SessionStore,
    session: Mapping[str, Any],
    session_id: str,
    decisions: Sequence[Mapping[str, Any]],
) -> str | None:
    """The Explore research sections of a session that attached a corpus, or None.

    An Explore analysis that read papers and recorded claims, hypotheses and
    experiments owes the reader that report too; the facts-first report alone
    would describe the execution and drop the research. Only typed corpus
    entities are rendered, so a session without one (a reproduce run, an
    answer-only chat) gets no section at all.

    Returns:
        The Markdown research report, or None when the corpus is empty.

    """
    corpus = SqliteCorpusStore(store).by_session(session_id)
    if not corpus:
        return None
    artifacts = [
        {
            "path": entity.payload.get("artifact_path"),
            "sha256": entity.payload.get("sha256"),
        }
        for entity in corpus
        if entity.kind == "algorithm"
    ]
    return render_research_report(
        session_id=session_id,
        question=str(session.get("task_text") or ""),
        corpus=corpus,
        artifacts=artifacts,
        journal_steps=decisions,
    )


def finalize_agent_run(
    store: SessionStore,
    config: LoomConfig,
    session_id: str,
    *,
    facts: AgentFacts,
    interpretation: str,
    steps: int = 0,
    events: EventBus | None = None,
    registry: RegistryIndex | None = None,
) -> ProvenanceResult:
    """Write the loop session's provenance from facts only (§3.2, §14).

    The report and the crate are rendered from AgentFacts: the final answer is
    appended verbatim as the Interpretation, never as a fact. A missing piece
    of evidence (plan body, input manifest, trace of a verified run) raises
    ProvenanceError — an un-auditable session is not a done session.

    Args:
        store: Durable session store (artifacts, journal, costs).
        config: Loom configuration (artifact_root).
        session_id: Session identifier.
        facts: The deterministic evidence document of this session.
        interpretation: The model's final answer (report Interpretation).
        steps: Model steps the loop took.
        events: Event bus for the verdict event; None persists the row only.
        registry: Registry used to resolve a QC pipeline's thresholds. When
            omitted, no verdict is computed (the caller has no thresholds).

    Returns:
        The written crate and report keys.

    Raises:
        ProvenanceError: The facts do not carry the evidence a crate needs.

    """
    missing = facts.missing_evidence()
    if missing:
        raise ProvenanceError("incomplete analysis evidence: " + "; ".join(missing))
    session = store.get_session(session_id) or {}
    mode = str(session.get("mode") or "explore")
    artifacts = LocalStore(config.artifact_root)
    facts_name, facts_sha, _facts_key = _store_facts(artifacts, store, session_id, facts)
    run_traces = _store_run_traces(artifacts, store, session_id, facts)
    fact_interventions = [record.model_dump(mode="json") for record in facts.interventions]
    crate = build_crate(
        session_id,
        [],
        interventions=fact_interventions,
        facts=facts,
        facts_file=facts_name,
        facts_sha256=facts_sha,
        traces=run_traces,
    )
    crate_key = _save_crate(artifacts, store, session_id, crate, interventions=fact_interventions)
    decisions = store.decisions(session_id)
    report_md = render_agent_report(
        session_id,
        facts,
        interpretation,
        mode=mode,
        steps=steps,
        decisions=decisions,
        cost=render_usage_summary(store.get_cost_summary(session_id)),
    )
    # An Explore session that attached a corpus carries the research report as
    # well: the facts-first report stays the head, the research sections follow
    # in the same artifact (one report.md, not a second file).
    research_md = _research_section(store, session, session_id, decisions)
    if research_md:
        report_md = report_md.rstrip("\n") + "\n\n" + research_md
    report_key = artifacts.put_bytes(session_id, "report.md", report_md.encode("utf-8"))
    store.add_artifact(session_id, "report", report_key)
    if registry is not None:
        try:
            _record_agent_verdict(store, events, session_id, facts, registry)
        except Exception:  # a verdict must never cost the session its report
            logger.warning(
                "session %s: QC verdict could not be recorded", session_id, exc_info=True
            )
    logger.info("session %s: agent-loop provenance written", session_id)
    return ProvenanceResult(crate_key=crate_key, report_key=report_key, facts=facts)
