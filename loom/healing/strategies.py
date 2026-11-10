"""Self-healing strategies v1 (WP4, plan §2 WP4; §2.6 product-plan).

A strategy recognises one class of pipeline-run failure from a
:class:`FailureContext` (exit code + tail of the run log + trace rows) and
returns a *modified copy* of the :class:`~loom.runner.nextflow.
PipelineRunRequest` (the input request is never mutated); every ``apply``
logs the before/after change.

A strategy only *describes* an intervention: nothing here starts a process,
installs a tool or edits a reference. What it produces is a plan a caller can
execute — an argv list per tool (never a shell string) together with the
artefact that plan creates — or a conservative parameter delta. v0 only set a
metadata flag nobody read, so the only intervention that ever changed a run was
the OOM one; the plan is what makes the rest of the loop real.

Built-in strategies (all ``infrastructural`` except the parametric one — the
WP5 verdict only lowers for parametric/structural, §2.6):

- :class:`OOMStrategy` — exit 137 / "Killed" / "OOM" / "Cannot allocate
  memory" / "Java heap space" → double ``memory_gb`` (capped at
  ``_MAX_MEMORY_GB``) in resources;
- :class:`MissingIndexStrategy` — "Reference not found" / "index not found" /
  a tool's own index command in the log → ``metadata["index_commands"]`` (an
  argv per tool: ``bwa index``, ``samtools faidx``, ``bowtie2-build``,
  ``hisat2-build``, ``salmon index``, ``STAR --runMode genomeGenerate``,
  ``picard CreateSequenceDictionary``) plus ``metadata["index_target"]``, the
  index artefact the plan writes;
- :class:`ChromosomeNamingStrategy` — a contig/chromosome naming mismatch
  (``chr1`` vs ``1``, an accession vs a ``chr`` prefix) →
  ``metadata["normalize_contigs"]`` = ``{"strategy": "strip_chr_prefix" |
  "add_chr_prefix", "reason": ...}``;
- :class:`ParameterAdjustmentStrategy` — the parametric failures (every read
  filtered away, sort memory exhausted) → ``metadata["param_adjustments"]``
  with conservative deltas (filters halved, sort memory doubled);
- :class:`VersionMismatchStrategy` — "version mismatch" / "incompatible" /
  "Unsupported class file version" → mark the request for pinning the
  container version (``metadata["pin_container_version"]``).

Container pinning is still only a marker: a pin belongs to the manifest, so the
strategy names the intent and the review gate writes it. Index building is no
longer out of scope — the strategy returns the argv plan, while the runner
keeps being the single launch path.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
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
    "ChromosomeNamingStrategy",
    "FailureContext",
    "MissingIndexStrategy",
    "OOMStrategy",
    "ParameterAdjustmentStrategy",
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

#: Reference file extensions an index plan can name (the log quotes one of these).
_LOG_FASTA_RE = re.compile(r"(?:[A-Za-z]:)?(?:/[A-Za-z0-9_.@+-]+)+\.(?:fa|fasta|fna)(?:\.gz)?")

#: Nextflow parameter names a resolved reference uses for its FASTA, best first.
_REFERENCE_PARAMS = ("fasta", "genome", "reference", "ref_fasta", "transcriptome")

#: A contig named with the "chr" prefix ("chr1", "chrX", "chrMT"). The word
#: "chromosome" must not match, hence the boundary after the short token.
_CHR_TOKEN_RE = re.compile(r"\bchr[0-9A-Za-z]{1,3}\b", re.IGNORECASE)

#: Defaults used when the request does not declare the parameter to relax.
_DEFAULT_MIN_LENGTH = 50
_DEFAULT_MIN_READS = 1000
_DEFAULT_MAX_MEMORY_MB = 1024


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
    failure: FailureContext | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Before/after descriptors of the change a strategy would apply.

    Builds the request the legacy healing loop would hand the strategy, applies
    the strategy to a copy (the input is never mutated) and returns both
    descriptors. Nothing is launched: the descriptors describe the intended
    change only, so a caller whose plan revision cannot express it can still
    publish a truthful intervention record.

    Args:
        strategy: Strategy recognised by :func:`match_strategy`.
        pipeline: Manifest of the failed pipeline.
        params: Parameters the failed run was launched with.
        failure: Failure context, when the caller still holds it: the log-derived
            plans (index commands, contig direction) need it.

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
    (``apply(request)``) keep working; a strategy that needs the log to name
    its plan falls back to the marker-only intent when it is absent.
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

    def matches(self, failure: FailureContext) -> bool:
        """Exit 137 (SIGKILL) or an OOM pattern in the log tail."""
        if failure.exit_code == 137:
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


@dataclass(frozen=True)
class _IndexTool:
    """One index builder: how to recognise it, run it, and what it writes.

    Attributes:
        name: Tool name reported in ``index_commands``.
        patterns: Lowercased log fragments that name this tool's index build.
        suffix: Appended to the reference path to name the index artefact.
        argv: Builds the argument vector from ``(reference, target)`` — argv
            only, so a path with a space is never re-parsed by a shell.

    """

    name: str
    patterns: tuple[str, ...]
    suffix: str
    argv: Callable[[str, str], list[str]]


def _bwa_argv(reference: str, _target: str) -> list[str]:
    """``bwa index`` argv (writes <reference>.{amb,ann,bwt,pac,sa})."""
    return ["index", reference]


def _samtools_argv(reference: str, _target: str) -> list[str]:
    """``samtools faidx`` argv (writes <reference>.fai)."""
    return ["faidx", reference]


def _bowtie2_argv(reference: str, _target: str) -> list[str]:
    """``bowtie2-build`` argv: the reference doubles as the index prefix."""
    return ["-f", reference, reference]


def _hisat2_argv(reference: str, _target: str) -> list[str]:
    """``hisat2-build`` argv: the reference doubles as the index prefix."""
    return ["-p", "1", reference, reference]


def _salmon_argv(reference: str, target: str) -> list[str]:
    """``salmon index`` argv: a transcriptome FASTA into an index directory."""
    return ["index", "-t", reference, "-i", target]


def _star_argv(reference: str, target: str) -> list[str]:
    """``STAR --runMode genomeGenerate`` argv into a genome directory."""
    return [
        "--runMode",
        "genomeGenerate",
        "--runThreadN",
        "1",
        "--genomeDir",
        target,
        "--genomeFastaFiles",
        reference,
    ]


def _picard_argv(reference: str, target: str) -> list[str]:
    """``picard CreateSequenceDictionary`` argv (writes <reference>.dict)."""
    return ["CreateSequenceDictionary", f"R={reference}", f"O={target}"]


#: Index builders in detection order: the first tool the log names wins, so the
#: plan stays deterministic when a log quotes more than one tool.
_INDEX_TOOLS: tuple[_IndexTool, ...] = (
    _IndexTool("bwa", ("bwa index", "bwa_index", "bwa-mem2 index"), ".bwt", _bwa_argv),
    _IndexTool("samtools", ("samtools faidx", ".fai"), ".fai", _samtools_argv),
    _IndexTool("bowtie2-build", ("bowtie2-build",), ".1.bt2", _bowtie2_argv),
    _IndexTool("hisat2-build", ("hisat2-build",), ".1.ht2", _hisat2_argv),
    _IndexTool("salmon", ("salmon index",), ".salmon_index", _salmon_argv),
    _IndexTool("STAR", ("genomegenerate", "star --runmode"), ".star_index", _star_argv),
    _IndexTool("picard", ("createsequencedictionary",), ".dict", _picard_argv),
)


def _index_tool(failure: FailureContext | None) -> _IndexTool | None:
    """The index builder the log names, or ``None`` when it names no tool."""
    if failure is None:
        return None
    tail = failure.stderr_tail.lower()
    return next(
        (tool for tool in _INDEX_TOOLS if any(pattern in tail for pattern in tool.patterns)),
        None,
    )


def _reference_path(request: PipelineRunRequest, failure: FailureContext | None) -> str | None:
    """The reference file the plan should index, or ``None`` when unnamed.

    Order: the path the failure log quotes (the run was working with it), then
    the resolved reference of the request (its Nextflow params carry absolute
    paths), then a path the caller stored in metadata. A path is never invented:
    an index command without its input is a command nobody can run.
    """
    if failure is not None:
        match = _LOG_FASTA_RE.search(failure.stderr_tail)
        if match is not None:
            return match.group(0)
    reference = request.reference
    if reference is not None:
        for name in _REFERENCE_PARAMS:
            value = reference.params.get(name)
            if value:
                return str(value)
        for value in reference.params.values():
            if value:
                return str(value)
    stored = request.metadata.get("reference_path")
    return str(stored) if stored else None


class MissingIndexStrategy:
    """Missing reference index → an explicit argv build plan (WP4)."""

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
        "samtools faidx",
        "hisat2-build",
        "genomegenerate",
        "createsequencedictionary",
    )

    def matches(self, failure: FailureContext) -> bool:
        """Any index-related pattern in the (lowercased) log tail."""
        tail = failure.stderr_tail.lower()
        return any(pattern in tail for pattern in self.PATTERNS)

    def apply(
        self, request: PipelineRunRequest, failure: FailureContext | None = None
    ) -> PipelineRunRequest:
        """Plan the index build on a copy of the request.

        The plan is ``{"tool": ..., "args": [...]}`` per command — argv, not a
        shell line — plus the artefact it writes. When the log names no tool, or
        nothing names the reference, only the v0 marker is kept: an invented
        command would be worse than an honest "an index is missing".
        """
        metadata: dict[str, Any] = {**request.metadata, "build_index": True}
        reference = _reference_path(request, failure)
        tool = _index_tool(failure)
        if tool is not None and reference is not None:
            target = f"{reference}{tool.suffix}"
            metadata["index_commands"] = [{"tool": tool.name, "args": tool.argv(reference, target)}]
            metadata["index_target"] = target
        logger.info(
            "healing strategy 'missing_index': index plan=%s target=%s (before metadata=%s)",
            metadata.get("index_commands"),
            metadata.get("index_target"),
            request.metadata,
        )
        return dataclasses.replace(request, metadata=metadata)


class ChromosomeNamingStrategy:
    """Contig/chromosome naming mismatch → a normalisation intent (WP4)."""

    name = "chromosome_naming"
    intervention_type = InterventionType.INFRASTRUCTURAL

    #: Markers that name a contig identity mismatch on their own.
    PATTERNS = (
        "not found in the sequence dictionary",
        "chromosome not found",
        "contig not found",
        "no sequences found",
        "different number of sequences",
    )
    #: Weak markers: they also appear in ordinary logs ("12000 contigs
    #: assembled"), so they count only next to a word that says the names
    #: disagreed — the same lesson audit T4 taught about the bare word "index".
    WEAK_PATTERNS = ("sequence name", "contig")
    WEAK_COMPANIONS = (
        "not found",
        "mismatch",
        "different",
        "dictionary",
        "does not exist",
        "missing",
    )

    def matches(self, failure: FailureContext) -> bool:
        """A naming marker, or a weak marker next to a disagreement word."""
        tail = failure.stderr_tail.lower()
        if any(pattern in tail for pattern in self.PATTERNS):
            return True
        return any(
            weak in tail and any(companion in tail for companion in self.WEAK_COMPANIONS)
            for weak in self.WEAK_PATTERNS
        )

    def apply(
        self, request: PipelineRunRequest, failure: FailureContext | None = None
    ) -> PipelineRunRequest:
        """Name the normalisation direction on a copy of the request.

        The direction is read from the log: a log that quotes a chr-prefixed
        contig means the reference/header has to gain the prefix, while a log
        that quotes a bare contig means the "chr" prefix has to be stripped.
        """
        strategy, reason = _contig_direction(failure)
        plan = {"strategy": strategy, "reason": reason}
        logger.info(
            "healing strategy 'chromosome_naming': normalize_contigs=%s (before metadata=%s)",
            plan,
            request.metadata,
        )
        return dataclasses.replace(
            request,
            metadata={**request.metadata, "normalize_contigs": plan},
        )


def _contig_direction(failure: FailureContext | None) -> tuple[str, str]:
    """``(strategy, reason)`` for the contig normalisation the log implies."""
    tail = failure.stderr_tail if failure is not None else ""
    lowered = tail.lower()
    marker = next(
        (pattern for pattern in ChromosomeNamingStrategy.PATTERNS if pattern in lowered), ""
    )
    if not marker:
        marker = next(
            (weak for weak in ChromosomeNamingStrategy.WEAK_PATTERNS if weak in lowered), ""
        )
    evidence = f"the log matches {marker!r}" if marker else "the log carries no marker"
    if _CHR_TOKEN_RE.search(tail):
        return "add_chr_prefix", (
            f"{evidence} and quotes a chr-prefixed contig; the reference/header must"
            " gain the 'chr' prefix"
        )
    return "strip_chr_prefix", (
        f"{evidence} and quotes no chr-prefixed contig; the reference names are bare"
        " accessions/numbers, so the 'chr' prefix is stripped"
    )


class ParameterAdjustmentStrategy:
    """Parametric failure → conservative parameter deltas (WP4)."""

    name = "parameter_adjustment"
    intervention_type = InterventionType.PARAMETRIC

    #: Log patterns of a parametric failure; matched case-insensitively.
    PATTERNS = (
        "minimum read length",
        "too few reads",
        "no reads left",
        "not enough reads",
        "min-length",
        "min_length",
        "out of memory for sorting",
        "max_memory",
        "sorted too large",
    )

    def matches(self, failure: FailureContext) -> bool:
        """Any parametric-failure pattern in the (lowercased) log tail."""
        tail = failure.stderr_tail.lower()
        return any(pattern in tail for pattern in self.PATTERNS)

    def apply(
        self, request: PipelineRunRequest, failure: FailureContext | None = None
    ) -> PipelineRunRequest:
        """Lower the read filters and raise the sort memory on a copy.

        ``apply`` gets no failure from the v0 call sites, so it states the whole
        conservative delta of this failure class: each filter is halved and the
        sort memory doubled, from the value the request declares or from the
        documented default. Every value only relaxes the run; none can make a
        result look better than it is.
        """
        params = request.params
        adjustments = {
            "min_length": max(1, _int_param(params, "min_length", _DEFAULT_MIN_LENGTH) // 2),
            "min_reads": max(1, _int_param(params, "min_reads", _DEFAULT_MIN_READS) // 2),
            "max_memory": _int_param(params, "max_memory", _DEFAULT_MAX_MEMORY_MB) * 2,
        }
        logger.info(
            "healing strategy 'parameter_adjustment': param_adjustments=%s (before params=%s)",
            adjustments,
            dict(params),
        )
        return dataclasses.replace(
            request,
            metadata={**request.metadata, "param_adjustments": adjustments},
        )


def _int_param(params: Mapping[str, Any], name: str, default: int) -> int:
    """``params[name]`` as an int, or the default when absent or not numeric."""
    raw = params.get(name, default)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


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

    def apply(
        self, request: PipelineRunRequest, failure: FailureContext | None = None
    ) -> PipelineRunRequest:
        """Mark the request for pinning the container version (marker only)."""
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
#: then the missing index, then the naming mismatch, then the parametric class,
#: and version mismatch last (the weakest, most generic marker).
DEFAULT_STRATEGIES: tuple[Strategy, ...] = (
    OOMStrategy(),
    MissingIndexStrategy(),
    ChromosomeNamingStrategy(),
    ParameterAdjustmentStrategy(),
    VersionMismatchStrategy(),
)


def match_strategy(
    failure: FailureContext, strategies: tuple[Strategy, ...] = DEFAULT_STRATEGIES
) -> Strategy | None:
    """First strategy matching the failure, or ``None`` (WP4 loop step)."""
    return next((strategy for strategy in strategies if strategy.matches(failure)), None)
