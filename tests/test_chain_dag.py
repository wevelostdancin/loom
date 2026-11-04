"""Chain execution as a resource-bounded DAG (docs/agent-auto.md §3.5)."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from loom.chains.dag import run_dag
from loom.chains.executor import StepResult
from loom.explore.models import ChainSpec, ChainStep, DataKind


def spec(*steps: ChainStep) -> ChainSpec:
    return ChainSpec(id="dag", data_kind=DataKind.WGS, steps=list(steps))


def ok(step: ChainStep, inputs: dict[str, str]) -> StepResult:
    return StepResult(step_id=step.id, status="ok", outputs={"assembly": f"{step.id}.fasta"})


def test_independent_steps_run_concurrently(tmp_path: Path) -> None:
    barrier = threading.Barrier(2, timeout=5)

    def run_step(step: ChainStep, inputs: dict[str, str]) -> StepResult:
        barrier.wait()  # deadlocks the suite if the DAG runs them sequentially
        return ok(step, inputs)

    run = run_dag(
        spec(ChainStep(id="a", pipeline="p"), ChainStep(id="b", pipeline="p")),
        run_step,
        str(tmp_path),
        max_parallel=2,
    )

    assert run.success
    assert [result.step_id for result in run.results] == ["a", "b"]


def test_dependencies_are_respected(tmp_path: Path) -> None:
    order: list[str] = []
    lock = threading.Lock()

    def run_step(step: ChainStep, inputs: dict[str, str]) -> StepResult:
        with lock:
            order.append(step.id)
        return ok(step, inputs)

    chain = spec(
        ChainStep(id="a", pipeline="p"),
        ChainStep(id="b", pipeline="p", needs=["a"]),
        ChainStep(id="c", pipeline="p", inputs={"assembly": "$steps.a.assembly"}),
    )

    run = run_dag(chain, run_step, str(tmp_path), max_parallel=2)

    assert run.success
    assert order.index("a") < order.index("b")
    assert order.index("a") < order.index("c")


def test_cycles_and_unknown_dependencies_fail_before_any_run(tmp_path: Path) -> None:
    calls: list[str] = []

    def run_step(step: ChainStep, inputs: dict[str, str]) -> StepResult:
        calls.append(step.id)
        return ok(step, inputs)

    cyclic = spec(
        ChainStep(id="a", pipeline="p", needs=["b"]),
        ChainStep(id="b", pipeline="p", needs=["a"]),
    )
    with pytest.raises(ValueError, match="cycle"):
        run_dag(cyclic, run_step, str(tmp_path))

    unknown = spec(ChainStep(id="a", pipeline="p", needs=["ghost"]))
    with pytest.raises(ValueError, match="ghost"):
        run_dag(unknown, run_step, str(tmp_path))

    assert calls == []


def test_required_failure_skips_dependents(tmp_path: Path) -> None:
    def run_step(step: ChainStep, inputs: dict[str, str]) -> StepResult:
        if step.id == "a":
            return StepResult(step_id="a", status="failed", error="boom")
        return ok(step, inputs)

    chain = spec(
        ChainStep(id="a", pipeline="p"),
        ChainStep(id="b", pipeline="p", needs=["a"]),
        ChainStep(id="c", pipeline="p"),
    )

    run = run_dag(chain, run_step, str(tmp_path))

    statuses = {result.step_id: result.status for result in run.results}
    assert statuses == {"a": "failed", "b": "skipped", "c": "ok"}
    assert run.success is False


def test_optional_failure_keeps_the_chain_successful(tmp_path: Path) -> None:
    def run_step(step: ChainStep, inputs: dict[str, str]) -> StepResult:
        if step.id == "a":
            return StepResult(step_id="a", status="failed", error="boom")
        return ok(step, inputs)

    chain = spec(
        ChainStep(id="a", pipeline="p", optional=True),
        ChainStep(id="b", pipeline="p"),
    )

    run = run_dag(chain, run_step, str(tmp_path))

    statuses = {result.step_id: result.status for result in run.results}
    assert statuses == {"a": "failed", "b": "ok"}
    assert run.success is True


def test_parallelism_and_memory_budget_are_enforced(tmp_path: Path) -> None:
    lock = threading.Lock()
    live = {"now": 0, "peak": 0}

    def run_step(step: ChainStep, inputs: dict[str, str]) -> StepResult:
        with lock:
            live["now"] += 1
            live["peak"] = max(live["peak"], live["now"])
        time.sleep(0.02)
        with lock:
            live["now"] -= 1
        return ok(step, inputs)

    chain = spec(*[ChainStep(id=f"s{index}", pipeline="p") for index in range(4)])
    run = run_dag(
        chain,
        run_step,
        str(tmp_path),
        max_parallel=4,
        memory_budget_gb=8.0,
        memory_of=lambda step: 4,
    )

    assert run.success
    assert live["peak"] == 2  # 8 GB budget / 4 GB per step


def test_a_step_larger_than_the_memory_budget_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="memory"):
        run_dag(
            spec(ChainStep(id="a", pipeline="p")),
            ok,
            str(tmp_path),
            memory_budget_gb=4.0,
            memory_of=lambda step: 16,
        )


def test_progress_callback_reports_each_finished_step(tmp_path: Path) -> None:
    seen: list[tuple[int, int, str]] = []
    chain = spec(ChainStep(id="a", pipeline="p"), ChainStep(id="b", pipeline="p", needs=["a"]))

    run_dag(
        chain,
        ok,
        str(tmp_path),
        on_step_done=lambda done, total, result: seen.append((done, total, result.step_id)),
    )

    assert seen == [(1, 2, "a"), (2, 2, "b")]


def test_progress_callback_counts_a_skipped_step(tmp_path: Path) -> None:
    def fail(step: ChainStep, inputs: dict[str, str]) -> StepResult:
        return StepResult(step_id=step.id, status="failed", error="boom")

    seen: list[tuple[int, int, str]] = []
    chain = spec(ChainStep(id="a", pipeline="p"), ChainStep(id="b", pipeline="p", needs=["a"]))

    run = run_dag(
        chain,
        fail,
        str(tmp_path),
        on_step_done=lambda done, total, result: seen.append((done, total, result.step_id)),
    )

    assert not run.success
    assert [step_id for _, _, step_id in seen] == ["a", "b"]
    assert seen[-1][:2] == (2, 2)


def test_the_parallelism_cap_is_enforced_without_a_memory_budget(tmp_path: Path) -> None:
    lock = threading.Lock()
    live = {"now": 0, "peak": 0}

    def run_step(step: ChainStep, inputs: dict[str, str]) -> StepResult:
        with lock:
            live["now"] += 1
            live["peak"] = max(live["peak"], live["now"])
        time.sleep(0.02)
        with lock:
            live["now"] -= 1
        return ok(step, inputs)

    chain = spec(*[ChainStep(id=f"p{index}", pipeline="p") for index in range(4)])
    run = run_dag(chain, run_step, str(tmp_path), max_parallel=2)

    assert run.success
    assert live["peak"] == 2
