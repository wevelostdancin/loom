"""ETL: Nextflow trace → RO-Crate (WP5, tech-spec §14).

Builds an RO-Crate 1.1 JSON-LD metadata document from the parsed Nextflow
trace ([loom/runner/stream.py](loom/runner/stream.py) ``TraceEvent`` rows),
the WP4 intervention log, run parameters and the verdict (§14.1 mapping):

- ``process``/``tag`` → ``CreateAction`` (one per process);
- ``container`` → ``SoftwareApplication`` (with the version from the image);
- input/output files → ``File`` with ``sha256``;
- ``params`` → ``PropertyValue``;
- ``realtime``/``peak_rss``/``%cpu`` → metrics of the ``CreateAction``;
- self-healing interventions → ``Action`` with ``intervention_type``.

The crate is written as ``ro-crate-metadata.json`` plus ``interventions.jsonld``
and ``verdict.jsonld`` sidecars (§14.2 profile). Validation uses the
``rocrate`` package (round-trip read-back) — an OPTIONAL dependency
(``pip install loom[provenance]``): the import is lazy, and every public
function degrades gracefully without it (build/save work on plain dicts,
:func:`validate_crate` raises a clear :class:`RuntimeError`).
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from loom.execution.models import RunState, canonical_json
from loom.healing.interventions import InterventionType
from loom.provenance.agent_facts import (
    AgentFacts,
    InterventionFacts,
    PlanFacts,
    RunFacts,
)
from loom.runner.stream import TraceEvent

logger = logging.getLogger(__name__)

__all__ = ["build_crate", "require_rocrate", "save_crate", "validate_crate"]

#: RO-Crate 1.1 context + the Loom extension term for intervention typing (§14.1).
_CONTEXT: list[Any] = [
    "https://w3id.org/ro/crate/1.1/context",
    {"intervention_type": "https://w3id.org/ro/terms/loom#interventionType"},
]

_RO_CRATE_CONFORMS_TO = {"@id": "https://w3id.org/ro/crate/1.1"}
_METADATA_FILE_NAME = "ro-crate-metadata.json"
_INTERVENTIONS_FILE_NAME = "interventions.jsonld"
_VERDICT_FILE_NAME = "verdict.jsonld"

#: Status → RO-Crate action status (§14.1: one CreateAction per trace row).
_ACTION_STATUS = {
    "COMPLETED": "CompletedActionStatus",
    "CACHED": "CompletedActionStatus",
}


def require_rocrate() -> Any:
    """Import and return the ``rocrate.rocrate`` module (optional extra ``provenance``).

    Returns:
        The ``rocrate.rocrate`` submodule (exposes :class:`ROCrate`). The
        top-level ``rocrate`` package does not re-export it, so the submodule
        must be imported explicitly.

    Raises:
        RuntimeError: The package is not installed — with the exact install
            command, so the failure is actionable (plan §2 WP5: the ETL must
            not break the rest of the system when the extra is absent).

    """
    try:
        import rocrate.rocrate  # lazy optional dependency (extra: [provenance])
    except ImportError as exc:
        raise RuntimeError(
            "the 'rocrate' package is required for RO-Crate validation — "
            "install it with: pip install 'loom[provenance]'"
        ) from exc
    return rocrate.rocrate


def _sha256(path: Path) -> str:
    """SHA-256 of a file, streamed (§14.1: File entities carry the hash)."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_entity(path: Path) -> dict[str, Any]:
    """Map one run file onto a ``File`` entity with ``sha256`` (§14.1)."""
    return {
        "@id": f"data/{path.name}",
        "@type": "File",
        "name": path.name,
        "contentSize": str(path.stat().st_size),
        "sha256": _sha256(path),
    }


def _action_entity(event: TraceEvent, index: int) -> dict[str, Any]:
    """Map one trace row onto a ``CreateAction`` (§14.1: process/tag → action).

    ``realtime``/``peak_rss``/``%cpu`` become the action's metrics (§14.1).
    """
    entity: dict[str, Any] = {
        "@id": f"#process-{index}-{event.process.lower()}",
        "@type": "CreateAction",
        "name": event.process,
        "actionStatus": _ACTION_STATUS.get(event.status.upper(), "FailedActionStatus"),
    }
    if event.tag:
        entity["object"] = event.tag
    metrics: dict[str, Any] = {}
    if event.elapsed:
        metrics["realtime"] = event.elapsed
    if event.peak_rss is not None:
        metrics["peak_rss_mib"] = event.peak_rss
    if event.percent_cpu is not None:
        metrics["percent_cpu"] = event.percent_cpu
    if metrics:
        # The rocrate package requires nested entities to carry an ``@id``
        # (it rejects inline value objects without one) — give each metric a
        # stable, unique id so the crate round-trips through ROCrate.
        entity["additionalProperty"] = [
            {
                "@id": f"#metric-{index}-{name}",
                "@type": "PropertyValue",
                "name": name,
                "value": value,
            }
            for name, value in metrics.items()
        ]
    return entity


def _software_entity(container: str, process: str) -> dict[str, Any]:
    """Map a container image onto a ``SoftwareApplication`` (§14.1).

    The image tag (``repo:version``) becomes ``softwareVersion``.
    """
    _, _, version = container.rpartition(":")
    entity: dict[str, Any] = {
        "@id": f"#software-{process.lower()}",
        "@type": "SoftwareApplication",
        "name": container,
    }
    if version and "/" not in version:
        entity["softwareVersion"] = version
    return entity


def _param_entity(name: str, value: Any) -> dict[str, Any]:
    """Map one run parameter onto a ``PropertyValue`` (§14.1: params → PropertyValue)."""
    return {
        "@id": f"#param-{name}",
        "@type": "PropertyValue",
        "name": name,
        "value": value,
    }


def _intervention_entity(record: Mapping[str, Any], index: int) -> dict[str, Any]:
    """Map one WP4 intervention record onto an ``Action`` (§14.1).

    The record is an ``Intervention.as_dict()`` entry:
    ``{type, strategy, before, after, timestamp}`` (§2.6 product-plan).
    Unknown type strings are preserved verbatim (the crate is an audit
    artifact — it must not silently reclassify).
    """
    raw_type = record.get("type")
    raw_type_text = raw_type if isinstance(raw_type, str) else str(raw_type)
    try:
        intervention_type = InterventionType(raw_type_text).value
    except ValueError:
        intervention_type = str(raw_type)
    entity: dict[str, Any] = {
        "@id": f"#intervention-{index}",
        "@type": "Action",
        "name": record.get("strategy"),
        "intervention_type": intervention_type,
        "object": record.get("before"),
        "result": record.get("after"),
    }
    if record.get("timestamp"):
        entity["endTime"] = record["timestamp"]
    return entity


def _quote(segment: str) -> str:
    """Percent-encode one path segment for a stable entity @id."""
    return quote(segment, safe="")


def _quoted_path(relative: str) -> str:
    """Encode a relative POSIX path segment by segment (never the separator)."""
    return "/".join(_quote(part) for part in PurePosixPath(relative).parts)


def _plan_entity_id(plan: PlanFacts) -> str:
    return f"#plan-{plan.plan_id}-r{plan.revision}"


def _run_entity_id(run: RunFacts) -> str:
    return f"#run-{run.run_id}"


def _params_entity_id(plan: PlanFacts, step_id: str) -> str:
    return f"#params-{plan.plan_id}-r{plan.revision}-{step_id}"


def _pipeline_entity_id(content_hash: str) -> str:
    return f"#pipeline-{content_hash}"


def _environment_entity_id(name: str) -> str:
    return f"#environment-{_quote(name)}"


def _approval_entity_id(approval_id: int) -> str:
    return f"#approval-{approval_id}"


def _output_entity_id(run: RunFacts, relative: str) -> str:
    """Attempt-scoped output id: same-named outputs of two attempts never collide."""
    return (
        f"data/runs/{_quote(run.plan_id)}/{_quote(run.step_id)}"
        f"/attempt-{run.attempt}/{_quoted_path(relative)}"
    )


def _input_entity_id(run: RunFacts, relative: str) -> str:
    return f"data/inputs/{_quote(run.run_id)}/{_quoted_path(relative)}"


def _trace_entity_id(name: str) -> str:
    return f"data/traces/{_quoted_path(name)}"


def _facts_entity_id(name: str) -> str:
    return f"data/{_quoted_path(name)}"


def _session_entity(facts: AgentFacts) -> dict[str, Any]:
    """The session-level facts: runtime, analysis flag, plan status, transcript."""
    entity: dict[str, Any] = {
        "@id": "#session",
        "@type": "CreativeWork",
        "name": facts.session_id,
        "runtime": facts.runtime or "unknown",
        "mode": facts.mode or "unknown",
        "analysis_performed": facts.analysis_performed,
    }
    if facts.plan_status is not None:
        entity["plan_status"] = facts.plan_status
    if facts.transcript is not None:
        entity["transcript_entries"] = facts.transcript.entries
    return entity


def _plan_entity(plan: PlanFacts) -> dict[str, Any]:
    """One stored plan revision: body, hash and revision are the audit record."""
    entity: dict[str, Any] = {
        "@id": _plan_entity_id(plan),
        "@type": "CreativeWork",
        "name": f"plan {plan.plan_id} revision {plan.revision}",
        "version": str(plan.revision),
    }
    if plan.plan_hash:
        entity["sha256"] = plan.plan_hash
    if plan.created_by:
        entity["creator"] = plan.created_by
    if plan.goal:
        entity["description"] = plan.goal
    if plan.body is not None:
        # The immutable body is small; the trace/log files stay out of the crate.
        entity["text"] = canonical_json(plan.body)
    return entity


def _pipeline_entities(plans: Sequence[PlanFacts]) -> list[dict[str, Any]]:
    """One SoftwareApplication per distinct pipeline content hash."""
    seen: dict[str, dict[str, Any]] = {}
    for plan in plans:
        for step in plan.steps:
            digest = step.pipeline_content_hash
            if digest in seen:
                continue
            seen[digest] = {
                "@id": _pipeline_entity_id(digest),
                "@type": "SoftwareApplication",
                "name": step.pipeline,
                "sha256": digest,
            }
    return [seen[digest] for digest in sorted(seen)]


def _params_entities(plans: Sequence[PlanFacts]) -> list[dict[str, Any]]:
    """One PropertyValue per step: the resolved params and their hash."""
    entities: list[dict[str, Any]] = []
    for plan in plans:
        for step in plan.steps:
            entities.append(
                {
                    "@id": _params_entity_id(plan, step.id),
                    "@type": "PropertyValue",
                    "name": f"params {step.id}",
                    "value": canonical_json(step.params),
                    "sha256": step.params_hash,
                }
            )
    return sorted(entities, key=lambda entity: entity["@id"])


def _input_entities(runs: Sequence[RunFacts]) -> list[dict[str, Any]]:
    """File entities for every input manifest entry (hashed before the launch)."""
    entities: list[dict[str, Any]] = []
    for run in runs:
        for entry in run.inputs:
            entities.append(
                {
                    "@id": _input_entity_id(run, entry.path),
                    "@type": "File",
                    "name": PurePosixPath(entry.path).name,
                    "contentSize": str(entry.size),
                    "sha256": entry.sha256,
                }
            )
    return sorted(entities, key=lambda entity: entity["@id"])


def _output_entities(runs: Sequence[RunFacts]) -> list[dict[str, Any]]:
    """File entities for every frozen output (the recorded digest, never disk)."""
    entities: list[dict[str, Any]] = []
    for run in runs:
        for output in run.outputs:
            entities.append(
                {
                    "@id": _output_entity_id(run, output.path),
                    "@type": "File",
                    "name": PurePosixPath(output.path).name,
                    "sha256": output.sha256,
                }
            )
    return sorted(entities, key=lambda entity: entity["@id"])


#: RunState -> RO-Crate action status. An open run is never reported completed.
_RUN_ACTION_STATUS = {
    RunState.PRELAUNCH: "ActiveActionStatus",
    RunState.RUNNING: "ActiveActionStatus",
    RunState.VERIFIED_WITHOUT_EXIT_CODE: "ActiveActionStatus",
    RunState.SUCCEEDED: "CompletedActionStatus",
    RunState.ACCEPTED_WITHOUT_EXIT_CODE: "CompletedActionStatus",
    RunState.FAILED: "FailedActionStatus",
    RunState.CANCELLED: "FailedActionStatus",
    RunState.INTERRUPTED: "FailedActionStatus",
}


def _run_properties(run: RunFacts) -> list[dict[str, Any]]:
    """The run's machine facts as PropertyValue entries (unique ids)."""
    entries: list[tuple[str, Any]] = [
        ("state", run.state.value),
        ("verification_state", run.verification_state.value),
        ("attempt", run.attempt),
        ("step_id", run.step_id),
        ("plan_id", run.plan_id),
        ("plan_revision", run.revision),
        ("params_hash", run.params_hash),
        ("inputs_hash", run.inputs_hash or "unknown"),
        # A lost exit code stays unknown: it is never defaulted to 0.
        ("exit_code", run.exit_code if run.exit_code is not None else "unknown"),
        ("output_hashes_frozen", run.output_hashes_frozen),
    ]
    if run.tool_call_id:
        entries.append(("tool_call_id", run.tool_call_id))
    if run.accepted_actor:
        entries.append(("accepted_without_exit_code", True))
        entries.append(("accepted_by", run.accepted_actor))
    if run.owner_instance_id:
        entries.append(("owner_instance_id", run.owner_instance_id))
    if run.boot_id:
        entries.append(("boot_id", run.boot_id))
    if run.error:
        entries.append(("error", run.error))
    return [
        {
            "@id": f"{_run_entity_id(run)}-{name}",
            "@type": "PropertyValue",
            "name": name,
            "value": value,
        }
        for name, value in entries
    ]


def _run_entity(run: RunFacts, trace_ids: Mapping[str, str]) -> dict[str, Any]:
    """One CreateAction per RunRecord: inputs, outputs, state and trace."""
    entity: dict[str, Any] = {
        "@id": _run_entity_id(run),
        "@type": "CreateAction",
        "name": f"step {run.step_id} attempt {run.attempt}",
        "identifier": run.run_id,
        "actionStatus": _RUN_ACTION_STATUS[run.state],
    }
    if run.started_at:
        entity["startTime"] = run.started_at
    if run.finished_at:
        entity["endTime"] = run.finished_at
    if run.inputs:
        entity["object"] = [{"@id": _input_entity_id(run, entry.path)} for entry in run.inputs]
    if run.outputs:
        entity["result"] = [{"@id": _output_entity_id(run, output.path)} for output in run.outputs]
    trace_id = trace_ids.get(run.run_id)
    if trace_id is not None:
        entity["subjectOf"] = {"@id": trace_id}
    entity["additionalProperty"] = _run_properties(run)
    return entity


def _trace_entities(traces: Mapping[str, tuple[str, str]]) -> list[dict[str, Any]]:
    """File entities for the trace copies (run_id -> (name, sha256))."""
    entities = [
        {
            "@id": _trace_entity_id(name),
            "@type": "File",
            "name": name,
            "sha256": sha256,
        }
        for name, sha256 in traces.values()
    ]
    return sorted(entities, key=lambda entity: entity["@id"])


def _environment_entities(facts: AgentFacts) -> list[dict[str, Any]]:
    return [
        {
            "@id": _environment_entity_id(item.name),
            "@type": "PropertyValue",
            "name": item.name,
            "value": item.value,
        }
        for item in facts.environment
    ]


def _approval_entities(facts: AgentFacts) -> list[dict[str, Any]]:
    entities: list[dict[str, Any]] = []
    for approval in facts.approvals:
        entity: dict[str, Any] = {
            "@id": _approval_entity_id(approval.id),
            "@type": "Action",
            "name": approval.action,
            "actor": approval.actor,
            "endTime": approval.created_at,
        }
        if approval.detail:
            entity["description"] = approval.detail
        entities.append(entity)
    return entities


def _fact_intervention_entity(record: InterventionFacts) -> dict[str, Any]:
    """Map one durable intervention fact onto an Action (applied: false kept)."""
    entity: dict[str, Any] = {
        "@id": f"#intervention-{record.index}",
        "@type": "Action",
        "name": record.strategy,
        "intervention_type": record.type,
        "object": record.before,
        "result": record.after,
    }
    if record.timestamp:
        entity["endTime"] = record.timestamp
    if record.applied is False:
        entity["applied"] = False
    return entity


def _dedupe(entities: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the first entity per @id, preserving order."""
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for entity in entities:
        entity_id = entity["@id"]
        if entity_id in seen:
            continue
        seen.add(entity_id)
        unique.append(entity)
    return unique


def build_crate(
    session_id: str,
    trace_events: Sequence[TraceEvent],
    *,
    params: Mapping[str, Any] | None = None,
    interventions: Sequence[Mapping[str, Any]] | None = None,
    files: Sequence[Path] | None = None,
    containers: Mapping[str, str] | None = None,
    verdict: str | None = None,
    thresholds: Mapping[str, float] | None = None,
    facts: AgentFacts | None = None,
    facts_file: str | None = None,
    facts_sha256: str | None = None,
    traces: Mapping[str, tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Build the RO-Crate JSON-LD graph for one run (§14.1 mapping, §14.2 profile).

    Pure function over plain data — no rocrate dependency, safe to call when
    the optional package is absent. The facts (Task 9) add the plan/run/params/
    input/output/environment/approval entities; the trace mapping stays the
    reproducibility path of a pipeline run. No model message, generated code or
    execution observation can enter the crate: those are not evidence.

    Args:
        session_id: Session identifier (crate name).
        trace_events: Parsed Nextflow trace rows (§8).
        params: Run parameters -> PropertyValue entities.
        interventions: WP4 log (Intervention.as_dict()) -> Action entities;
            ignored when facts are given (the facts already carry the merged,
            deduplicated trail).
        files: Run files (traces, logs) -> File entities with sha256.
        containers: process -> container image mapping -> SoftwareApplication.
        verdict: Verdict value (§12) recorded in the crate metadata.
        thresholds: pipeline.yaml.thresholds recorded in the crate.
        facts: The deterministic agent facts (Task 9).
        facts_file: Artifact name of the stored facts document.
        facts_sha256: sha256 of the stored facts bytes (computed in memory).
        traces: run_id -> (artifact name, sha256) of the copied trace.

    Returns:
        The JSON-LD document (@context + @graph) for save_crate.

    """
    file_entities = [_file_entity(path) for path in (files or []) if path.is_file()]
    action_entities = [_action_entity(event, index) for index, event in enumerate(trace_events)]
    software_entities = [
        _software_entity(container, process) for process, container in (containers or {}).items()
    ]
    param_entities = [_param_entity(name, value) for name, value in (params or {}).items()]

    trace_entities: list[dict[str, Any]] = []
    facts_entities: list[dict[str, Any]] = []
    plan_entities: list[dict[str, Any]] = []
    pipeline_entities: list[dict[str, Any]] = []
    params_entities: list[dict[str, Any]] = []
    run_entities: list[dict[str, Any]] = []
    input_entities: list[dict[str, Any]] = []
    output_entities: list[dict[str, Any]] = []
    environment_entities: list[dict[str, Any]] = []
    approval_entities: list[dict[str, Any]] = []
    session_entity: dict[str, Any] | None = None
    if facts is not None:
        session_entity = _session_entity(facts)
        plan_entities = [_plan_entity(plan) for plan in facts.plans]
        pipeline_entities = _pipeline_entities(facts.plans)
        params_entities = _params_entities(facts.plans)
        input_entities = _input_entities(facts.runs)
        output_entities = _output_entities(facts.runs)
        environment_entities = _environment_entities(facts)
        approval_entities = _approval_entities(facts)
        trace_map = dict(traces or {})
        trace_entities = _trace_entities(trace_map)
        trace_ids = {run_id: _trace_entity_id(name) for run_id, (name, _sha) in trace_map.items()}
        run_entities = [_run_entity(run, trace_ids) for run in facts.runs]
        if facts_file is not None and facts_sha256 is not None:
            facts_entities = [
                {
                    "@id": _facts_entity_id(facts_file),
                    "@type": "File",
                    "name": facts_file,
                    "sha256": facts_sha256,
                }
            ]
        intervention_entities = [
            _fact_intervention_entity(record) for record in facts.interventions
        ]
    else:
        intervention_entities = [
            _intervention_entity(record, index) for index, record in enumerate(interventions or [])
        ]

    has_part = _dedupe(
        file_entities + facts_entities + trace_entities + input_entities + output_entities
    )
    mentions = (
        [entity["@id"] for entity in action_entities]
        + [entity["@id"] for entity in plan_entities]
        + [entity["@id"] for entity in run_entities]
    )
    if session_entity is not None:
        mentions.append(session_entity["@id"])

    root: dict[str, Any] = {
        "@id": "./",
        "@type": "Dataset",
        "name": f"loom run {session_id}",
        # hasPart entries are {"@id": ...} references: the rocrate package
        # (round-trip validation, §14.2) rejects bare string ids.
        "hasPart": [{"@id": entity["@id"]} for entity in has_part],
        "mentions": mentions,
    }
    instruments = [entity["@id"] for entity in software_entities + pipeline_entities]
    if instruments:
        root["instrument"] = instruments
    objects = [entity["@id"] for entity in param_entities + params_entities]
    objects.extend(entity["@id"] for entity in environment_entities)
    if objects:
        # §14.2: object/agent — PropertyValue (parameters, reference, environment).
        root["object"] = objects
    if verdict is not None:
        # @id is required by the rocrate package for nested entities.
        root["additionalProperty"] = [
            {"@id": "#verdict", "@type": "PropertyValue", "name": "verdict", "value": verdict}
        ]

    graph: list[dict[str, Any]] = [
        {
            "@id": _METADATA_FILE_NAME,
            "@type": "CreativeWork",
            "about": {"@id": "./"},
            "conformsTo": [_RO_CRATE_CONFORMS_TO],
        },
        root,
    ]
    graph.extend(file_entities)
    graph.extend(action_entities)
    graph.extend(software_entities)
    graph.extend(param_entities)
    graph.extend(intervention_entities)
    if session_entity is not None:
        graph.append(session_entity)
    graph.extend(plan_entities)
    graph.extend(pipeline_entities)
    graph.extend(params_entities)
    graph.extend(run_entities)
    graph.extend(input_entities)
    graph.extend(output_entities)
    graph.extend(environment_entities)
    graph.extend(approval_entities)
    graph.extend(trace_entities)
    graph.extend(facts_entities)
    return {"@context": _CONTEXT, "@graph": graph}


def save_crate(
    crate: Mapping[str, Any],
    dest_dir: str | Path,
    *,
    interventions: Sequence[Mapping[str, Any]] | None = None,
    verdict: str | None = None,
    thresholds: Mapping[str, float] | None = None,
) -> Path:
    """Write the crate to ``dest_dir`` (§14.2 profile) and return the directory.

    Writes ``ro-crate-metadata.json`` plus the ``interventions.jsonld`` and
    ``verdict.jsonld`` sidecars (§14.2) when the corresponding data is given.
    Does NOT require the ``rocrate`` package.

    Args:
        crate: Document from :func:`build_crate`.
        dest_dir: Destination directory (created if missing).
        interventions: WP4 log for the ``interventions.jsonld`` sidecar.
        verdict: Verdict value for the ``verdict.jsonld`` sidecar.
        thresholds: Thresholds for the ``verdict.jsonld`` sidecar.

    Returns:
        The destination directory path.

    """
    directory = Path(dest_dir)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / _METADATA_FILE_NAME).write_text(
        json.dumps(crate, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    if interventions is not None:
        (directory / _INTERVENTIONS_FILE_NAME).write_text(
            json.dumps(list(interventions), indent=2, ensure_ascii=False), encoding="utf-8"
        )
    if verdict is not None:
        (directory / _VERDICT_FILE_NAME).write_text(
            json.dumps({"verdict": verdict, "thresholds": dict(thresholds or {})}, indent=2),
            encoding="utf-8",
        )
    return directory


def validate_crate(crate_dir: str | Path) -> Any:
    """Round-trip validation: read the crate back with the ``rocrate`` package (§14.2).

    Args:
        crate_dir: Directory containing ``ro-crate-metadata.json`` (as written
            by :func:`save_crate`).

    Returns:
        The loaded ``rocrate.rocrate.ROCrate`` instance. Its ``.data``
        attribute holds the JSON-LD graph (``{"@context", "@graph"}``) for
        inspection by the caller.

    Raises:
        RuntimeError: The ``rocrate`` package is not installed (optional
            extra ``provenance``).
        Exception: Propagates package errors on a malformed crate.

    """
    rocrate = require_rocrate()
    crate = rocrate.ROCrate(crate_dir)
    # rocrate >= 0.10 dropped the ``.data`` attribute (the JSON-LD graph now
    # lives on ``crate.metadata``); expose it under the historical name so
    # callers can inspect the graph as documented.
    crate.data = crate.metadata.generate()
    logger.info("RO-Crate round-trip ok: %s entities", len(crate.data.get("@graph", [])))
    return crate
