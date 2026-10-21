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
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loom.core.config import LoomConfig
from loom.llm.cost import render_usage_summary
from loom.provenance.artifacts import LocalStore
from loom.provenance.etl import build_crate, save_crate, validate_crate
from loom.provenance.report import generate_report
from loom.provenance.verdict import compute_verdict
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


def finalize_provenance(
    store: SessionStore,
    events: EventBus,
    config: LoomConfig,
    session_id: str,
    snapshot: Any,
    context: tuple[AnalysisSpec, PipelineSpec | None, RegistryIndex],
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

    """
    values = snapshot.values or {}
    analysis, pipeline, registry = context
    if analysis.ground_truth is None:
        # No verdict is possible without expected results (§12) — but a
        # session that produced an interpretation still has a report to serve
        # (agent-only answer path: the ``interpret`` node renders it, and the
        # report endpoint reads the ``report`` artifact).
        artifacts = LocalStore(config.artifact_root)
        report_md = values.get("report")
        if report_md:
            key = artifacts.put_bytes(session_id, "report.md", str(report_md).encode("utf-8"))
            store.add_artifact(session_id, "report", key)
        # Minimal RO-Crate (§14) for the agent-only path: no pipeline ran, so
        # there is no trace — record the generated code and the execution
        # outputs extracted from the agent message history instead.
        messages = list(values.get("messages") or [])
        crate = build_crate(
            session_id,
            [],
            code=_extract_generated_code(messages) or None,
            outputs=_extract_agent_outputs(messages) or None,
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
        logger.info(
            "session %s: no ground_truth in analysis.yaml — verdict skipped, "
            "minimal RO-Crate written (WP5, §12, §14)",
            session_id,
        )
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
    analysis_type = pipeline.analysis_type if pipeline is not None else None
    interventions = list(values.get("interventions") or [])
    outputs = dict(values.get("outputs") or {})
    result = compute_verdict(
        analysis.ground_truth,
        outputs,
        thresholds,
        interventions,
        analysis_type=analysis_type,
    )
    store.save_verdict(
        session_id,
        result.verdict.value,
        json.dumps(thresholds, ensure_ascii=False),
        len(interventions),
    )
    events.publish(
        session_id,
        "verdict",
        {"verdict": result.verdict.value, "interventions_count": len(interventions)},
    )

    artifacts = LocalStore(config.artifact_root)
    artifact_refs: dict[str, str] = {}
    run_result = values.get("run_result") or {}
    work_dir = run_result.get("work_dir") or values.get("work_dir")
    trace_path = Path(work_dir) / "trace.txt" if work_dir else None

    # Trace artifact (§13.2: Nextflow logs are kept with the run).
    if trace_path is not None and trace_path.is_file():
        key = artifacts.put_file(session_id, "trace.txt", trace_path)
        store.add_artifact(session_id, "trace", key)
        artifact_refs["trace"] = key

    # RO-Crate (§14): build/save never need the optional package;
    # round-trip validation runs only when rocrate is installed.
    if trace_path is not None:
        crate = build_crate(
            session_id,
            read_trace(trace_path),
            params=dict(values.get("params") or {}),
            interventions=interventions,
            files=[trace_path] if trace_path.is_file() else [],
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
    )
    key = artifacts.put_bytes(session_id, "report.md", report_md.encode("utf-8"))
    store.add_artifact(session_id, "report", key)
