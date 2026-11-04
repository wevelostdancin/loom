"""Run a chain as a resource-bounded DAG (docs/agent-auto.md §3.5).

Dependencies come from ``needs`` and from ``$steps.<id>.<key>`` input
references. Independent steps run at the same time, bounded by a worker count
and a memory budget; results keep the chain order, not the finish order.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait

from loom.chains.executor import ChainRun, StepResult, _resolve_inputs, _step_ref
from loom.explore.models import ChainSpec, ChainStep

__all__ = ["run_dag"]


def _dependencies(spec: ChainSpec) -> dict[str, set[str]]:
    ids = {step.id for step in spec.steps}
    deps: dict[str, set[str]] = {}
    for step in spec.steps:
        explicit = set(step.needs)
        implicit = {
            reference[0]
            for raw in step.inputs.values()
            if (reference := _step_ref(raw)) is not None
        }
        unknown = (explicit | implicit) - ids
        if unknown:
            raise ValueError(f"step {step.id!r} depends on unknown step(s) {sorted(unknown)}")
        if step.id in explicit | implicit:
            raise ValueError(f"step {step.id!r} depends on itself")
        deps[step.id] = explicit | implicit
    _check_acyclic(deps)
    return deps


def _check_acyclic(deps: dict[str, set[str]]) -> None:
    resolved: set[str] = set()
    while len(resolved) < len(deps):
        ready = {node for node, needs in deps.items() if node not in resolved and needs <= resolved}
        if not ready:
            remaining = sorted(set(deps) - resolved)
            raise ValueError(f"the chain has a dependency cycle among {remaining}")
        resolved |= ready


def run_dag(
    spec: ChainSpec,
    run_step: Callable[[ChainStep, dict[str, str]], StepResult],
    data_dir: str,
    *,
    max_parallel: int = 2,
    memory_budget_gb: float = 0.0,
    memory_of: Callable[[ChainStep], float] | None = None,
    on_step_done: Callable[[int, int, StepResult], None] | None = None,
) -> ChainRun:
    """Execute every step whose inputs exist, respecting the resource budget.

    ``on_step_done(completed, total, result)`` fires once per recorded step
    (including skipped steps) in completion order — the caller turns it into
    the session's progress percent (§3.4).
    """
    deps = _dependencies(spec)
    memory = memory_of or (lambda step: 0.0)
    total = len(spec.steps)
    completed = 0
    report = on_step_done or (lambda done, size, result: None)

    def record(result: StepResult) -> None:
        nonlocal completed
        results[result.step_id] = result
        completed += 1
        report(completed, total, result)

    if memory_budget_gb > 0:
        oversized = [step for step in spec.steps if memory(step) > memory_budget_gb]
        if oversized:
            step = oversized[0]
            raise ValueError(
                f"step {step.id!r} needs {memory(step)} GB of memory, "
                f"above the memory budget {memory_budget_gb} GB",
            )

    results: dict[str, StepResult] = {}
    outputs: dict[str, dict[str, str]] = {}
    pending = {step.id for step in spec.steps}
    running: dict[Future[StepResult], ChainStep] = {}
    used_memory = 0.0

    with ThreadPoolExecutor(max_workers=max(1, max_parallel)) as pool:
        while pending or running:
            # A step whose dependency did not produce outputs cannot run.
            for step_id in sorted(pending):
                blocked = any(
                    dep in results and results[dep].status != "ok" for dep in deps[step_id]
                )
                if blocked:
                    record(StepResult(step_id=step_id, status="skipped"))
                    pending.discard(step_id)

            launched = False
            for step in spec.steps:
                if step.id not in pending or len(running) >= max_parallel:
                    continue
                if not all(dep in results and results[dep].status == "ok" for dep in deps[step.id]):
                    continue
                if memory_budget_gb > 0 and used_memory + memory(step) > memory_budget_gb:
                    continue
                try:
                    inputs = _resolve_inputs(step, data_dir, outputs)
                except ValueError as exc:
                    record(StepResult(step_id=step.id, status="failed", error=str(exc)))
                    pending.discard(step.id)
                    continue
                future = pool.submit(run_step, step, inputs)
                running[future] = step
                used_memory += memory(step)
                pending.discard(step.id)
                launched = True

            if not running:
                if not launched:
                    # No dependency can ever be satisfied: report the rest as
                    # skipped instead of spinning (the graph is acyclic, so
                    # this only happens when a dependency was skipped).
                    for step_id in sorted(pending):
                        record(StepResult(step_id=step_id, status="skipped"))
                    pending.clear()
                continue

            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                step = running.pop(future)
                used_memory -= memory(step)
                try:
                    result = future.result()
                except Exception as exc:  # a runner must not take the DAG down
                    result = StepResult(step_id=step.id, status="failed", error=str(exc))
                record(result)
                if result.status == "ok":
                    outputs[step.id] = dict(result.outputs)

    ordered = [results[step.id] for step in spec.steps]
    success = all(step.optional or results[step.id].status == "ok" for step in spec.steps)
    return ChainRun(results=ordered, success=success)
