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
from pathlib import Path
from typing import Any

from loom.healing.interventions import InterventionType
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


def _code_entity(code: str) -> dict[str, Any]:
    """Map the agent-generated code onto a ``SoftwareSourceCode`` entity (§14).

    The agent-only path (no pipeline run) has no trace to map; the glue code
    the generate node produced is recorded verbatim so the crate still
    documents what was executed.
    """
    return {
        "@id": "#generated-code",
        "@type": "SoftwareSourceCode",
        "name": "generated code",
        "text": code,
    }


def _output_entity(name: str, value: Any) -> dict[str, Any]:
    """Map one agent execution output onto a ``PropertyValue`` entity (§14).

    Agent-only sessions produce no output files; the execution observations
    are recorded as named values so the crate documents the produced results.
    """
    return {
        "@id": f"#output-{name}",
        "@type": "PropertyValue",
        "name": name,
        "value": value,
    }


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
    code: str | None = None,
    outputs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the RO-Crate JSON-LD graph for one run (§14.1 mapping, §14.2 profile).

    Pure function over plain data — no ``rocrate`` dependency, safe to call
    when the optional package is absent.

    Args:
        session_id: Session identifier (crate name).
        trace_events: Parsed Nextflow trace rows (§8).
        params: Run parameters → ``PropertyValue`` entities.
        interventions: WP4 log (``Intervention.as_dict()``) → ``Action``
            entities with ``intervention_type``.
        files: Run files (outputs, logs) → ``File`` entities with ``sha256``.
        containers: ``process → container image`` mapping →
            ``SoftwareApplication`` entities (the trace parser does not
            capture containers — supplied by the caller when known).
        verdict: Verdict value (§12) recorded in the crate metadata.
        thresholds: ``pipeline.yaml.thresholds`` recorded in the crate.
        code: Agent-generated code (agent-only path) → a
            ``SoftwareSourceCode`` entity; ``None``/empty → omitted.
        outputs: Agent execution outputs (agent-only path) → ``PropertyValue``
            entities; ``None``/empty → omitted.

    Returns:
        The JSON-LD document (``@context`` + ``@graph``) for
        :func:`save_crate`.

    """
    graph: list[dict[str, Any]] = [
        {
            "@id": _METADATA_FILE_NAME,
            "@type": "CreativeWork",
            "about": {"@id": "./"},
            "conformsTo": [_RO_CRATE_CONFORMS_TO],
        }
    ]

    file_entities = [_file_entity(path) for path in (files or []) if path.is_file()]
    action_entities = [_action_entity(event, index) for index, event in enumerate(trace_events)]
    software_entities = [
        _software_entity(container, process) for process, container in (containers or {}).items()
    ]
    param_entities = [_param_entity(name, value) for name, value in (params or {}).items()]
    intervention_entities = [
        _intervention_entity(record, index) for index, record in enumerate(interventions or [])
    ]
    code_entities = [_code_entity(code)] if code else []
    output_entities = [_output_entity(name, value) for name, value in (outputs or {}).items()]

    root: dict[str, Any] = {
        "@id": "./",
        "@type": "Dataset",
        "name": f"loom run {session_id}",
        # ``hasPart`` entries are ``{"@id": ...}`` references: the rocrate
        # package (round-trip validation, §14.2) rejects bare string ids.
        "hasPart": [
            {"@id": entity["@id"]} for entity in file_entities + code_entities + output_entities
        ],
        "mentions": [entity["@id"] for entity in action_entities],
    }
    if software_entities:
        root["instrument"] = [entity["@id"] for entity in software_entities]
    if param_entities:
        # §14.2: object/agent — PropertyValue (parameters, reference).
        root["object"] = [entity["@id"] for entity in param_entities]
    if verdict is not None:
        # ``@id`` is required by the rocrate package for nested entities.
        root["additionalProperty"] = [
            {"@id": "#verdict", "@type": "PropertyValue", "name": "verdict", "value": verdict}
        ]
    graph.append(root)
    graph.extend(file_entities)
    graph.extend(action_entities)
    graph.extend(software_entities)
    graph.extend(param_entities)
    graph.extend(intervention_entities)
    graph.extend(code_entities)
    graph.extend(output_entities)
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
