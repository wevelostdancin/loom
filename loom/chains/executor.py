"""Deterministic chain executor (docs/pilot.md, D5).

A chain is an ordered list of pipeline runs. The executor is deliberately
plain Python: routing and provenance belong to the decision layer, while the
chain itself must be reproducible and testable without an LLM. Inputs of a
step may reference outputs of an earlier step as "$steps.<id>.<key>".
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from loom.explore.models import ChainSpec, ChainStep
from loom.registry.loader import PipelineSpec

__all__ = ["ChainRun", "StepResult", "resolve_outputs", "run_chain"]

_REF_PREFIX = "$steps."


@dataclass(frozen=True)
class StepResult:
    """Outcome of one pipeline run inside a chain."""

    step_id: str
    status: str  # "ok" | "failed" | "skipped"
    outputs: dict[str, str] = field(default_factory=dict)
    error: str | None = None


@dataclass(frozen=True)
class ChainRun:
    """Outcome of the whole chain; success means no required step failed."""

    results: list[StepResult]
    success: bool

    @property
    def failed(self) -> list[StepResult]:
        return [result for result in self.results if result.status == "failed"]


def _step_ref(raw: str) -> tuple[str, str] | None:
    if not raw.startswith(_REF_PREFIX):
        return None
    step_id, separator, out_key = raw[len(_REF_PREFIX) :].partition(".")
    if not separator or not step_id or not out_key:
        raise ValueError(f"malformed step reference: {raw!r}")
    return step_id, out_key


def _resolve_inputs(
    step: ChainStep, data_dir: str, outputs: dict[str, dict[str, str]]
) -> dict[str, str]:
    resolved: dict[str, str] = {}
    for key, raw in step.inputs.items():
        reference = _step_ref(raw)
        if reference is not None:
            step_id, out_key = reference
            if step_id not in outputs:
                raise ValueError(
                    f"step '{step.id}' input '{key}' references unknown or not-yet-run "
                    f"step '{step_id}'"
                )
            if out_key not in outputs[step_id]:
                raise ValueError(
                    f"step '{step.id}' input '{key}' references missing output "
                    f"'{out_key}' of step '{step_id}'"
                )
            resolved[key] = outputs[step_id][out_key]
            continue
        value = raw.replace("{data_dir}", data_dir)
        path = Path(value)
        resolved[key] = str(path if path.is_absolute() else Path(data_dir) / path)
    return resolved


def resolve_outputs(pipeline: PipelineSpec, work_dir: str | Path) -> dict[str, str]:
    """Resolve a step's declared outputs against its own work directory.

    Each ``expected_outputs`` entry is a glob relative to the step's work dir
    (the Nextflow cwd, so a ``publishDir results/...`` lands there as declared);
    the first match becomes the output the next step can reference as
    ``$steps.<id>.<name>``. A missing output is simply absent — the dependent
    step then fails with a clear "missing output" error instead of running on
    a stale path.

    Args:
        pipeline: Pipeline spec of the step (its ``expected_outputs`` globs).
        work_dir: The step's own work directory.

    Returns:
        ``name -> absolute path`` for every declared output that exists.

    """
    root = Path(work_dir)
    outputs: dict[str, str] = {}
    for expected in pipeline.expected_outputs:
        matches = sorted(root.glob(expected.path))
        if matches:
            outputs[expected.name] = str(matches[0])
    return outputs


def run_chain(
    spec: ChainSpec,
    run_step: Callable[[ChainStep, dict[str, str]], StepResult],
    data_dir: str,
    only: Sequence[str] | None = None,
) -> ChainRun:
    """Run a chain sequentially, stopping at the first required failure.

    Args:
        spec: Chain to execute.
        run_step: Callable launching one pipeline; receives the step and its
            resolved input paths, returns a StepResult.
        data_dir: Directory relative input paths resolve against.
        only: Optional subset of step ids to run; the rest are recorded as
            skipped. Dependency resolution is the caller's responsibility.

    Returns:
        ChainRun with one result per step, in chain order.
    """
    selected = set(only) if only is not None else None
    results: list[StepResult] = []
    outputs: dict[str, dict[str, str]] = {}
    success = True

    for step in spec.steps:
        if selected is not None and step.id not in selected:
            results.append(StepResult(step_id=step.id, status="skipped"))
            continue
        try:
            inputs = _resolve_inputs(step, data_dir, outputs)
        except ValueError as exc:
            results.append(StepResult(step_id=step.id, status="failed", error=str(exc)))
            if not step.optional:
                success = False
                break
            continue
        try:
            result = run_step(step, inputs)
        except Exception as exc:  # a runner must not take the chain down
            result = StepResult(step_id=step.id, status="failed", error=str(exc))
        if result.status == "ok":
            outputs[step.id] = dict(result.outputs)
            results.append(result)
            continue
        results.append(result)
        if not step.optional:
            success = False
            break
        # Optional step: keep going, but the failure stays in the report.

    return ChainRun(results=results, success=success)
