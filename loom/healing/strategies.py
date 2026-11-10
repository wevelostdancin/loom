"""Deterministic self-healing: only the failures whose remedy is arithmetic.

A strategy recognises one class of pipeline-run failure from a
:class:`FailureContext` (exit code + tail of the run log + trace rows) and
returns a *modified copy* of the :class:`~loom.runner.nextflow.
PipelineRunRequest` (the input request is never mutated); every ``apply``
logs the before/after change.

Why the set is this small (T10b). Most bioinformatics failures are semantic:
a contig called ``chr1`` in the reference and ``1`` in the BAM, a samplesheet
whose columns disagree with the pipeline, an adapter longer than the reads.
A log tail does not prove which of those it is, so a "repair" derived from it
is a guess — and a guessed change costs a full re-run plus an intervention
record that claims a fix nobody justified. The one remedy that is arithmetic
rather than biology is memory: the task was killed for exceeding it, so the
same run with more memory may finish.

- :class:`OOMStrategy` — exit 137 (SIGKILL after the OOM killer) or exit 104
  (Nextflow killed the task for exceeding its resource limit), or "Killed" /
  "OOM" / "Cannot allocate memory" / "Java heap space" in the log → double
  ``memory_gb`` (capped at ``_MAX_MEMORY_GB``) in resources.

Every other failure is answered by the agent: it receives the structured tail
from :func:`build_failure_payload` (exit code, error class, path to the raw
log) and proposes a change the review gate can judge. A strategy that cannot
fix a failure must not leave a marker behind — v0 set metadata flags nobody
read, and the intervention record then claimed a repair the run never carried.

``nextflow -resume`` is deliberately not a strategy either. The request model
carries no resume flag: ``-resume`` is a launch mode of the runner
(:func:`loom.runner.nextflow.run_pipeline` and ``NextflowStepRunner.run`` take
it as an argument), and the recovery path decides it from the liveness of the
previous process (``loom/execution/recovery.py``). A strategy could only set a
metadata marker the launcher never reads — the exact v0 lie this module
removes.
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
    "OOMStrategy",
    "Strategy",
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
    path only. ``error_class`` is derived from :func:`match_strategy`, so
    ``"unknown"`` is the honest answer when no deterministic fix exists: the
    agent gets the exit code and the path to the log instead of a guessed
    strategy name. Consumed as ``StageResult.summary`` by the centralized
    renderer (plan §2.1).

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
    failure: FailureContext | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Before/after descriptors of the change a strategy would apply.

    Builds the request the legacy healing loop would hand the strategy, applies
    the strategy to a copy (the input is never mutated) and returns both
    descriptors. Nothing is launched: the descriptors describe the intended
    change only, so a caller whose plan revision cannot express it can still
    publish a truthful intervention record.

    ``failure`` is passed through to :meth:`Strategy.apply` and kept in the
    signature because the execution service hands it over; the OOM strategy
    ignores it, and a log-reading strategy would be the only consumer.

    Args:
        strategy: Strategy recognised by :func:`match_strategy`.
        pipeline: Manifest of the failed pipeline.
        params: Parameters the failed run was launched with.
        failure: Failure context, when the caller still holds it.

    Returns:
        ``(before, after)`` request descriptors.
    """
    request = PipelineRunRequest(
        pipeline=pipeline,
        params=dict(params),
        inputs={},
        reference=None,
        session_id="healing",
    )
    return describe_request(request), describe_request(strategy.apply(request, failure))


class Strategy(Protocol):
    """One self-healing strategy (WP4, plan §2).

    ``matches`` decides from the failure context; ``apply`` returns a
    MODIFIED COPY of the request (never mutates the input) and logs the
    before/after change. ``failure`` is optional so the v0 call sites
    (``apply(request)``) keep working; the OOM strategy ignores it, because a
    memory kill's exit code already proves the remedy.
    """

    name: str
    intervention_type: InterventionType

    def matches(self, failure: FailureContext) -> bool: ...

    def apply(
        self, request: PipelineRunRequest, failure: FailureContext | None = None
    ) -> PipelineRunRequest: ...


class OOMStrategy:
    """Out-of-memory failure → increase memory in resources (WP4)."""

    name = "oom"
    intervention_type = InterventionType.INFRASTRUCTURAL

    #: Log patterns of an OOM kill (plan §2 WP4).
    PATTERNS = ("Killed", "OOM", "Cannot allocate memory", "Java heap space")

    #: Exit codes that mean "the task was killed for memory": 137 is SIGKILL
    #: after the OOM killer, 104 is Nextflow's own kill of a task that exceeded
    #: its resource limit (in practice the memory request).
    MEMORY_EXIT_CODES = (137, 104)

    def matches(self, failure: FailureContext) -> bool:
        """A memory-kill exit code, or an OOM pattern in the log tail."""
        if failure.exit_code in self.MEMORY_EXIT_CODES:
            return True
        return any(pattern in failure.stderr_tail for pattern in self.PATTERNS)

    def apply(
        self, request: PipelineRunRequest, failure: FailureContext | None = None
    ) -> PipelineRunRequest:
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


#: Strategy loop order (WP4): OOM only. A second deterministic strategy would
#: have to prove its remedy from the log tail; the semantic failures (contig
#: names, samplesheet layout, adapter length) cannot be proven that way and go
#: to the agent instead.
DEFAULT_STRATEGIES: tuple[Strategy, ...] = (OOMStrategy(),)


def match_strategy(
    failure: FailureContext, strategies: tuple[Strategy, ...] = DEFAULT_STRATEGIES
) -> Strategy | None:
    """First strategy matching the failure, or ``None`` (WP4 loop step).

    ``None`` is a normal outcome, not an error: the failure has no
    deterministic remedy, and the caller hands the structured tail to the agent
    (:func:`build_failure_payload`).
    """
    return next((strategy for strategy in strategies if strategy.matches(failure)), None)
