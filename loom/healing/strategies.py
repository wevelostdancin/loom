"""Self-healing strategies v0 (WP4, plan §2 WP4; §2.6 product-plan).

A strategy recognises one class of pipeline-run failure from a
:class:`FailureContext` (exit code + tail of the run log + trace rows) and
returns a *modified copy* of the :class:`~loom.runner.nextflow.
PipelineRunRequest` (the input request is never mutated); every ``apply``
logs the before/after change.

Built-in strategies (all ``infrastructural`` — they do not lower the WP5
verdict, §2.6):

- :class:`OOMStrategy` — exit 137 / "Killed" / "OOM" / "Cannot allocate
  memory" / "Java heap space" → double ``memory_gb`` (capped at
  ``_MAX_MEMORY_GB``) in resources;
- :class:`MissingIndexStrategy` — "Reference not found" / "index not
  found" / "bwa index" / "bowtie2-build" / "salmon index" / "no such file
  or directory" → mark the request for index building/loading
  (``metadata["build_index"]``);
- :class:`VersionMismatchStrategy` — "version mismatch" / "incompatible" /
  "Unsupported class file version" → mark the request for pinning the
  container version (``metadata["pin_container_version"]``).

The index building and container pinning themselves are outside the v0
scope — v0 marks the request and logs the intervention; the runner keeps
being the single launch path.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from loom.healing.interventions import InterventionType
from loom.registry.loader import PipelineSpec, ResourcesSpec
from loom.runner.nextflow import PipelineRunRequest
from loom.runner.stream import read_trace

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_STRATEGIES",
    "FailureContext",
    "MissingIndexStrategy",
    "OOMStrategy",
    "Strategy",
    "VersionMismatchStrategy",
    "build_failure_context",
    "build_failure_observation",
    "build_failure_payload",
    "describe_request",
    "intended_request_change",
    "match_strategy",
]

#: Tail of the run log kept in a FailureContext (plan §2 WP4: ~4K).
_STDERR_TAIL_CHARS = 4096

#: Run log files, in lookup order (run_pipeline writes runner.log).
_LOG_FILE_NAMES = ("runner.log", ".nextflow.log")

#: Upper bound for OOM-driven memory growth (plan §2 WP4 / T4).
_MAX_MEMORY_GB = 64


@dataclass
class FailureContext:
    """What went wrong in one pipeline run (WP4).

    Attributes:
        exit_code: Process exit code (from the run handle); ``None`` unknown.
        stderr_tail: Last ~4K of the run log (``runner.log`` or
            ``.nextflow.log`` from the work dir).
        trace_events: TraceEvent-like records of the run (``trace.txt`` rows).

    """

    exit_code: int | None
    stderr_tail: str
    trace_events: list


def build_failure_context(work_dir: str | Path, exit_code: int | None) -> FailureContext:
    """Build a :class:`FailureContext` from the run artefacts (WP4).

    Args:
        work_dir: Run work directory (``RunHandle.work_dir``).
        exit_code: Exit code of the failed run (``None`` when unknown).

    Returns:
        Failure context with the log tail (~4K) and parsed trace rows.

    """
    work_dir = Path(work_dir)
    log_text = ""
    for name in _LOG_FILE_NAMES:
        candidate = work_dir / name
        if not candidate.exists():
            continue
        try:
            # Only the tail is needed: a real .nextflow.log is tens of
            # megabytes, and this runs on every failure and retry.
            size = candidate.stat().st_size
            with candidate.open("rb") as handle:
                handle.seek(max(0, size - _STDERR_TAIL_CHARS * 4))
                log_text = handle.read().decode("utf-8", errors="replace")
        except OSError:
            log_text = ""
        if log_text.strip():
            break
    return FailureContext(
        exit_code=exit_code,
        stderr_tail=log_text[-_STDERR_TAIL_CHARS:],
        trace_events=read_trace(work_dir / "trace.txt"),
    )


def build_failure_payload(
    failure: FailureContext, work_dir: str | Path, interventions: Sequence[dict[str, Any]]
) -> dict[str, Any]:
    """Structured failure object for the LLM message history (plan §1.2).

    Dict-level counterpart of :func:`build_failure_observation`: the payload
    contains no log text — the raw log stays on disk and is referenced by
    path only. ``error_class`` is derived from :func:`match_strategy` (the
    strategy log patterns), not by parsing the log again. Consumed as
    ``StageResult.summary`` by the centralized renderer (plan §2.1).

    Args:
        failure: Failure context of the failed run (exit code + log tail).
        work_dir: Run work directory (locates the raw log file).
        interventions: Intervention log (``Intervention.as_dict()`` records).

    Returns:
        Dict of the form
        ``{"type": "pipeline_failure", "error_class": ..., "exit_code": ...,
        "interventions": [{"strategy": ..., "action": ...}],
        "suggested_next": "manual_review", "raw_log_path": ...}``.

    """
    strategy = match_strategy(failure)
    error_class = strategy.name if strategy is not None else "unknown"
    raw_log_name = next(
        (name for name in _LOG_FILE_NAMES if (Path(work_dir) / name).exists()),
        _LOG_FILE_NAMES[0],
    )
    return {
        "type": "pipeline_failure",
        "error_class": error_class,
        "exit_code": failure.exit_code,
        "interventions": [
            {"strategy": record.get("strategy"), "action": record.get("after")}
            for record in interventions
        ],
        "suggested_next": "manual_review",
        "raw_log_path": str(Path(work_dir) / raw_log_name),
    }


def build_failure_observation(
    failure: FailureContext, work_dir: str | Path, interventions: Sequence[dict[str, Any]]
) -> str:
    """Compact JSON failure observation for the LLM message history (plan §1.2).

    Replaces the raw ``stderr_tail`` dump: the observation is a single-line
    JSON object containing no log text — the raw log stays on disk and is
    referenced by path only. Delegates the payload construction to
    :func:`build_failure_payload`.

    Args:
        failure: Failure context of the failed run (exit code + log tail).
        work_dir: Run work directory (locates the raw log file).
        interventions: Intervention log (``Intervention.as_dict()`` records).

    Returns:
        JSON string of the form
        ``{"type": "pipeline_failure", "error_class": ..., "exit_code": ...,
        "interventions": [{"strategy": ..., "action": ...}],
        "suggested_next": "manual_review", "raw_log_path": ...}``.

    """
    return json.dumps(build_failure_payload(failure, work_dir, interventions), ensure_ascii=False)


def describe_request(request: PipelineRunRequest) -> dict[str, Any]:
    """Compact before/after snapshot of a request for the intervention log."""
    resources = request.pipeline.resources
    return {
        "pipeline": request.pipeline.name,
        "revision": request.pipeline.nextflow.revision,
        "params": dict(request.params),
        "resources": None
        if resources is None
        else {"cpus": resources.cpus, "memory_gb": resources.memory_gb},
        "metadata": dict(request.metadata),
    }


def intended_request_change(
    strategy: Strategy,
    pipeline: PipelineSpec,
    params: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Before/after descriptors of the change a strategy would apply.

    Builds the request the legacy healing loop would hand the strategy, applies
    the strategy to a copy (the input is never mutated) and returns both
    descriptors. Nothing is launched: the descriptors describe the intended
    change only, so a caller whose plan revision cannot express it can still
    publish a truthful intervention record.
    """
    request = PipelineRunRequest(
        pipeline=pipeline,
        params=dict(params),
        inputs={},
        reference=None,
        session_id="healing",
    )
    return describe_request(request), describe_request(strategy.apply(request))


class Strategy(Protocol):
    """One self-healing strategy (WP4, plan §2).

    ``matches`` decides from the failure context; ``apply`` returns a
    MODIFIED COPY of the request (never mutates the input) and logs the
    before/after change.
    """

    name: str
    intervention_type: InterventionType

    def matches(self, failure: FailureContext) -> bool: ...

    def apply(self, request: PipelineRunRequest) -> PipelineRunRequest: ...


class OOMStrategy:
    """Out-of-memory failure → increase memory in resources (WP4)."""

    name = "oom"
    intervention_type = InterventionType.INFRASTRUCTURAL

    #: Log patterns of an OOM kill (plan §2 WP4).
    PATTERNS = ("Killed", "OOM", "Cannot allocate memory", "Java heap space")

    def matches(self, failure: FailureContext) -> bool:
        """Exit 137 (SIGKILL) or an OOM pattern in the log tail."""
        if failure.exit_code == 137:
            return True
        return any(pattern in failure.stderr_tail for pattern in self.PATTERNS)

    def apply(self, request: PipelineRunRequest) -> PipelineRunRequest:
        """Double ``memory_gb`` (capped at ``_MAX_MEMORY_GB``) on a copy."""
        spec = request.pipeline.model_copy(deep=True)
        before = spec.resources
        if spec.resources is None:
            spec.resources = ResourcesSpec(cpus=1, memory_gb=4)
        else:
            spec.resources = ResourcesSpec(
                cpus=spec.resources.cpus,
                memory_gb=min(_MAX_MEMORY_GB, spec.resources.memory_gb * 2),
            )
        logger.info(
            "healing strategy 'oom': resources before=%s after=%s",
            before,
            spec.resources,
        )
        return dataclasses.replace(request, pipeline=spec)


class MissingIndexStrategy:
    """Missing reference index → mark the request for index build/load (WP4)."""

    name = "missing_index"
    intervention_type = InterventionType.INFRASTRUCTURAL

    #: Log patterns of a missing index (plan §2 WP4); matched case-insensitively.
    #: The bare word "index" is deliberately excluded (T4): it matches unrelated
    #: logs (e.g. "column index out of range") and caused false interventions.
    # "no such file or directory" is deliberately NOT here: it is the generic
    # text of any missing path (the most common failure of all), so matching it
    # burned a full pipeline re-run on a typo in an input path (audit T4).
    PATTERNS = (
        "reference not found",
        "index not found",
        "bwa index",
        "bowtie2-build",
        "salmon index",
    )

    def matches(self, failure: FailureContext) -> bool:
        """Any index-related pattern in the (lowercased) log tail."""
        tail = failure.stderr_tail.lower()
        return any(pattern in tail for pattern in self.PATTERNS)

    def apply(self, request: PipelineRunRequest) -> PipelineRunRequest:
        """Mark the request for index building/loading (v0: marker only)."""
        logger.info(
            "healing strategy 'missing_index': marking request for index build/load "
            "(before metadata=%s)",
            request.metadata,
        )
        return dataclasses.replace(
            request,
            metadata={**request.metadata, "build_index": True},
        )


class VersionMismatchStrategy:
    """Tool/container version mismatch → mark for version pinning (WP4)."""

    name = "version_mismatch"
    intervention_type = InterventionType.INFRASTRUCTURAL

    #: Log patterns of a version mismatch (plan §2 WP4); case-insensitive.
    PATTERNS = ("version mismatch", "incompatible", "unsupported class file version")

    def matches(self, failure: FailureContext) -> bool:
        """Any version-mismatch pattern in the (lowercased) log tail."""
        tail = failure.stderr_tail.lower()
        return any(pattern in tail for pattern in self.PATTERNS)

    def apply(self, request: PipelineRunRequest) -> PipelineRunRequest:
        """Mark the request for pinning the container version (v0: marker)."""
        logger.info(
            "healing strategy 'version_mismatch': marking request for container "
            "version pinning (before metadata=%s)",
            request.metadata,
        )
        return dataclasses.replace(
            request,
            metadata={**request.metadata, "pin_container_version": True},
        )


#: Strategy loop order (WP4): OOM first (exit code is the strongest signal),
#: then missing index, then version mismatch.
DEFAULT_STRATEGIES: tuple[Strategy, ...] = (
    OOMStrategy(),
    MissingIndexStrategy(),
    VersionMismatchStrategy(),
)


def match_strategy(
    failure: FailureContext, strategies: tuple[Strategy, ...] = DEFAULT_STRATEGIES
) -> Strategy | None:
    """First strategy matching the failure, or ``None`` (WP4 loop step)."""
    return next((strategy for strategy in strategies if strategy.matches(failure)), None)
