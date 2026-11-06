"""Provenance finalization: verdict → artifacts → report (WP5, §12, §14).

Extracted from [loom/server/runner_service.py](loom/server/runner_service.py)
(T14): the finalization pipeline belongs to the provenance domain. The server
service calls :func:`finalize_provenance` from its ``_finish`` hook; the
store/events/config dependencies are injected so this module stays free of
the server layer.
"""

from __future__ import annotations

import json
import logging
import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loom.core.config import LoomConfig
from loom.llm.cost import render_usage_summary
from loom.provenance.artifacts import LocalStore
from loom.provenance.etl import build_crate, save_crate, validate_crate
from loom.provenance.expected import load_expected_results
from loom.provenance.report import generate_report, mode_notice, render_agent_report
from loom.provenance.verdict import compute_verdict
from loom.registry.enums import AnalysisType
from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec, PipelineSpec
from loom.runner.stream import read_trace

if TYPE_CHECKING:
    from loom.server.events import EventBus
    from loom.server.store import SessionStore

logger = logging.getLogger(__name__)

#: ``<execute>`` code blocks appended by the generate node (core/agent_graph.py).
_EXECUTE_RE = re.compile(r"<execute>(.*?)</execute>", re.DOTALL | re.IGNORECASE)
#: ``<observation>`` blocks appended by the execute/stage nodes (core/agent_graph.py).
_OBSERVATION_RE = re.compile(r"<observation>(.*?)</observation>", re.DOTALL | re.IGNORECASE)


def _message_text(message: Any) -> str:
    """Text content of a graph message (``BaseMessage`` or plain string)."""
    return str(getattr(message, "content", message))


def _is_stage_observation(body: str) -> bool:
    """Whether an ``<observation>`` body is a stage JSON payload, not raw output.

    Stage nodes render ``<observation>{json}</observation>`` via
    :func:`loom.core.observations.render_stage_observation`; the execute node
    appends the raw stdout instead. Only the latter is a session output.
    """
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return False
    return isinstance(payload, dict) and "stage" in payload


def _extract_generated_code(messages: Sequence[Any]) -> str:
    """Concatenate the ``<execute>`` code blocks from the agent history (§14).

    The agent-only path has no pipeline trace; the generated glue code lives
    in the ``<execute>`` blocks the generate node appended to the message
    history. Blocks are joined in order with a blank line.
    """
    blocks = [
        match.group(1).strip()
        for message in messages
        for match in _EXECUTE_RE.finditer(_message_text(message))
    ]
    return "\n\n".join(block for block in blocks if block)


def _extract_agent_outputs(messages: Sequence[Any]) -> dict[str, str]:
    """Collect the execution ``<observation>`` bodies from the agent history (§14).

    Stage observations (the JSON payloads rendered by
    :func:`loom.core.observations.render_stage_observation`) are skipped — only
    the raw execution outputs are recorded as the session's outputs.
    """
    outputs: dict[str, str] = {}
    for message in messages:
        for match in _OBSERVATION_RE.finditer(_message_text(message)):
            body = match.group(1).strip()
            if body and not _is_stage_observation(body):
                outputs[f"observation-{len(outputs)}"] = body
    return outputs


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


def _explained(values: Mapping[str, Any]) -> str | None:
    """Failure explanation from the interpret node, if it recorded one.

    The interpret node stores its strict-JSON result under ``verdict_hint``
    (plus ``key_findings``); a hint is preferred, and the findings are joined
    when only those are available. ``None`` keeps the verdict
    ``not_reproduced_unexplained`` (§12).
    """
    hint = values.get("verdict_hint")
    if isinstance(hint, str) and hint.strip():
        return hint.strip()
    findings = values.get("key_findings")
    if isinstance(findings, Sequence) and not isinstance(findings, (str, bytes)):
        joined = "; ".join(str(item).strip() for item in findings if str(item).strip())
        if joined:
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


def finalize_provenance(
    store: SessionStore,
    events: EventBus,
    config: LoomConfig,
    session_id: str,
    snapshot: Any,
    context: tuple[AnalysisSpec, PipelineSpec | None, RegistryIndex],
    *,
    manifest_dir: str | Path | None = None,
) -> None:
    """Synchronous provenance finalization (WP5 hook, §12, §14).

    ``context`` is the ``(analysis, pipeline, registry)`` tuple resolved by
    the graph drive (T11.5) — no second context load.

    Args:
        store: Durable session store (verdicts, artifacts, cost summary).
        events: Event bus (the ``verdict`` SSE event is published here).
        config: Loom configuration (``artifact_root``).
        session_id: Session identifier.
        snapshot: Final LangGraph state snapshot.
        context: ``(analysis, pipeline, registry)`` resolved by the driver.
        manifest_dir: Directory the analysis manifest lives in; used to
            resolve ``analysis.expected_results`` paths. When omitted, a
            ``manifest_dir`` graph-state value is used. There is no cwd
            fallback: file-backed expected results require an explicit anchor.

    """
    values = snapshot.values or {}
    analysis, pipeline, registry = context
    session = store.get_session(session_id) or {}
    mode = str(session.get("mode") or "explore")
    run_result = values.get("run_result") or {}
    exit_code = run_result.get("exit_code", 0)
    failed_run = exit_code not in (None, 0)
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
        # metrics need label sets and gene → log2FC mappings, not strings.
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
        # No verdict is possible without expected results (§12) — but a
        # session that produced an interpretation still has a report to serve
        # (agent-only answer path: the ``interpret`` node renders it, and the
        # report endpoint reads the ``report`` artifact).
        artifacts = LocalStore(config.artifact_root)
        report_md = values.get("report")
        if report_md:
            notice = mode_notice(mode)
            text = f"{notice}\n\n{report_md}" if notice else str(report_md)
            key = artifacts.put_bytes(session_id, "report.md", text.encode("utf-8"))
            store.add_artifact(session_id, "report", key)

        if pipeline is None:
            # Agent-only path: no pipeline ran, so there is no trace — record
            # the generated code and execution outputs from the message history.
            messages = list(values.get("messages") or [])
            crate = build_crate(
                session_id,
                [],
                code=_extract_generated_code(messages) or None,
                outputs=_extract_agent_outputs(messages) or None,
            )
            log_message = (
                "session %s: no usable ground truth — verdict skipped, "
                "minimal agent-only RO-Crate written (WP5, §12, §14)"
            )
        else:
            # A real pipeline ran (e.g. data retrieval): keep its trace and
            # params in the crate. This is execution provenance, not a
            # reproducibility verdict — data-retrieval pipelines have no metric.
            work_dir = run_result.get("work_dir") or values.get("work_dir")
            steps = _run_steps(run_result)
            traces = _step_traces(steps)
            if steps:
                # Chain run (S6a): every step owns its trace file — keep all of
                # them, not only the last step's.
                crate_files, _refs = _store_traces(artifacts, store, session_id, traces)
                crate = build_crate(
                    session_id,
                    [event for _, path in traces for event in read_trace(path)],
                    params=dict(values.get("params") or {}),
                    interventions=list(values.get("interventions") or []),
                    files=crate_files,
                    verdict=None,
                    thresholds=dict(pipeline.thresholds),
                )
            else:
                trace_path = Path(work_dir) / "trace.txt" if work_dir else None
                trace_events = (
                    read_trace(trace_path)
                    if trace_path is not None and trace_path.is_file()
                    else []
                )
                if trace_path is not None and trace_path.is_file():
                    trace_key = artifacts.put_file(session_id, "trace.txt", trace_path)
                    store.add_artifact(session_id, "trace", trace_key)
                crate = build_crate(
                    session_id,
                    trace_events,
                    params=dict(values.get("params") or {}),
                    interventions=list(values.get("interventions") or []),
                    files=[trace_path] if trace_path is not None and trace_path.is_file() else None,
                    verdict=None,
                    thresholds=dict(pipeline.thresholds),
                )
            log_message = (
                "session %s: pipeline '%s' ran without expected results — "
                "verdict skipped, execution-only RO-Crate written"
            )

        with tempfile.TemporaryDirectory(prefix="loom-crate-") as tmp:
            crate_dir = save_crate(crate, tmp)
            key = artifacts.put_file(
                session_id, "ro-crate-metadata.json", crate_dir / "ro-crate-metadata.json"
            )
            try:
                validate_crate(crate_dir)
            except Exception as exc:
                logger.warning("session %s: RO-Crate validation failed: %s", session_id, exc)
        store.add_artifact(session_id, "ro_crate", key)
        if pipeline is None:
            logger.info(log_message, session_id)
        else:
            logger.info(log_message, session_id, pipeline.name)
        return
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
    result = compute_verdict(
        ground_truth or {},
        outputs,
        thresholds,
        interventions,
        analysis_type=analysis_type,
        explained=explained,
    )
    if result.metrics or failed_run:
        store.save_verdict(
            session_id,
            result.verdict.value,
            json.dumps(thresholds, ensure_ascii=False),
            len(interventions),
            category=result.category.value,
        )
        events.publish(
            session_id,
            "verdict",
            {
                "verdict": result.verdict.value,
                "category": result.category.value,
                "interventions_count": len(interventions),
                "authoritative": mode == "reproduce",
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

    artifacts = LocalStore(config.artifact_root)
    artifact_refs: dict[str, str] = {}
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
    trace_path = Path(work_dir) / "trace.txt" if work_dir else None
    steps = _run_steps(run_result)
    traces = _step_traces(steps)

    # Trace artifact (§13.2: Nextflow logs are kept with the run). A chain run
    # keeps every step's trace (S6a); a single pipeline keeps its one file.
    if steps:
        crate_files, refs = _store_traces(artifacts, store, session_id, traces)
        for step_id, key in refs:
            artifact_refs[f"trace:{step_id}"] = key
        trace_events = [event for _, path in traces for event in read_trace(path)]
    else:
        if trace_path is not None and trace_path.is_file():
            key = artifacts.put_file(session_id, "trace.txt", trace_path)
            store.add_artifact(session_id, "trace", key)
            artifact_refs["trace"] = key
        trace_events = read_trace(trace_path) if trace_path is not None else []
        crate_files = [trace_path] if trace_path is not None and trace_path.is_file() else []

    # RO-Crate (§14): build/save never need the optional package;
    # round-trip validation runs only when rocrate is installed.
    if trace_path is not None or steps:
        crate = build_crate(
            session_id,
            trace_events,
            params=dict(values.get("params") or {}),
            interventions=interventions,
            files=crate_files,
            verdict=result.verdict.value,
            thresholds=thresholds,
        )
        with tempfile.TemporaryDirectory(prefix="loom-crate-") as tmp:
            crate_dir = save_crate(
                crate,
                tmp,
                interventions=interventions,
                verdict=result.verdict.value,
                thresholds=thresholds,
            )
            key = artifacts.put_file(
                session_id, "ro-crate-metadata.json", crate_dir / "ro-crate-metadata.json"
            )
            try:
                validate_crate(crate_dir)
            except Exception as exc:
                # Validation failure must not prevent report generation (T9.2).
                logger.warning("session %s: RO-Crate validation failed: %s", session_id, exc)
        store.add_artifact(session_id, "ro_crate", key)
        artifact_refs["ro_crate"] = key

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
    key = artifacts.put_bytes(session_id, "report.md", report_md.encode("utf-8"))
    store.add_artifact(session_id, "report", key)


def finalize_agent_run(
    store: SessionStore,
    config: LoomConfig,
    session_id: str,
    *,
    final: str,
    steps: int,
) -> None:
    """Write provenance for a session finished by the agent loop (§3.2, §14).

    The loop path never reaches :func:`finalize_provenance`: there is no graph
    snapshot, no pipeline trace and no ground truth. The session still owes
    the same two artifacts — the report served by
    ``GET /sessions/{id}/report`` and a minimal RO-Crate — so this mirrors the
    agent-only branch of the graph path with the loop's own evidence.

    Args:
        store: Durable session store (journal, artifacts, cost summary).
        config: Loom configuration (``artifact_root``).
        session_id: Session identifier.
        final: The agent's final answer (the report body).
        steps: Model steps the loop took.

    """
    session = store.get_session(session_id) or {}
    mode = str(session.get("mode") or "explore")
    crate = build_crate(session_id, [], outputs={"answer": final})
    artifacts = LocalStore(config.artifact_root)
    with tempfile.TemporaryDirectory(prefix="loom-crate-") as tmp:
        crate_dir = save_crate(crate, tmp)
        crate_key = artifacts.put_file(
            session_id, "ro-crate-metadata.json", crate_dir / "ro-crate-metadata.json"
        )
        try:
            validate_crate(crate_dir)
        except Exception as exc:
            # Validation failure must not withhold the report (T9.2).
            logger.warning("session %s: RO-Crate validation failed: %s", session_id, exc)
    store.add_artifact(session_id, "ro_crate", crate_key)
    report_md = render_agent_report(
        session_id,
        final,
        mode=mode,
        steps=steps,
        decisions=store.decisions(session_id),
        cost=render_usage_summary(store.get_cost_summary(session_id)),
    )
    report_key = artifacts.put_bytes(session_id, "report.md", report_md.encode("utf-8"))
    store.add_artifact(session_id, "report", report_key)
    logger.info("session %s: agent-loop provenance written", session_id)
