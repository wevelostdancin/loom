"""Task 6a: the session graph runs its plans through one executor (spec section 4).

Every analytical path wired here - the explicit chain and the QC preflight -
compiles an ExecutionPlan, saves it through PlanStore and executes it through
the one PlanExecutor. These tests pin that contract: the executor is the only
launch site, a checkpointed plan is loaded instead of recompiled, progress keeps
the UI payload, the PlanRun is projected into the graph state, and a failed plan
is repaired by a new immutable revision only after every RunRecord is terminal.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from langchain_core.messages import AIMessage

from loom.app.session_graph import make_stage_nodes
from loom.chains.registry import load_chain_by_id
from loom.core.config import NextflowConfig
from loom.execution import (
    PlanConflict,
    PlanLimits,
    PlanRun,
    PlanStatus,
    RunLedger,
    RunState,
    StepExecution,
    StepRun,
    StepStatus,
    VerificationState,
)
from loom.execution.service import PlanService
from loom.provenance.finalize import ProvenanceResult
from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec
from loom.server.store import SessionStore

TRACE = (
    "task_id\thash\tprocess\ttag\tstatus\t%cpu\tpeak_rss\ttime\n"
    "1\t0x1\t{process}\t-\tCOMPLETED\t100.0%\t16 MB\t1s\n"
)

PIPELINE_TEMPLATE = """\
schema_version: 1
name: {name}
version: 1.0.0
description: {name} step of the wiring test chain
analysis_type: preprocessing
organism_scope: []
input_types: [fastq]
reference_required: false
tier: optional
nextflow:
  pipeline: pipelines/local/demo.nf
  revision: "demo-v1"
parameters: []
thresholds: {{}}
expected_outputs:
  - name: out
    path: results/{name}.txt
    format: txt
"""

QC_PIPELINE = """\
schema_version: 1
name: qc-fastq
version: 1.0.0
description: read QC before the analysis
analysis_type: qc_assessment
organism_scope: []
input_types: [fastq]
reference_required: false
tier: optional
nextflow:
  pipeline: pipelines/local/qc.nf
  revision: "qc-v1"
parameters: []
thresholds:
  q30_fraction_min: 0.8
  per_base_quality_min: 20
expected_outputs:
  - name: qc_summary
    path: results/qc_summary.json
    format: json
  - name: qc_report
    path: results/qc_report.html
    format: html
"""

CHAIN_MANIFEST = """\
schema_version: 1
session: sess-wiring
chain: demo
inputs: {}
follow_up: null
"""

QC_SUMMARY = (
    '{"reads_total": 5000, "q30_fraction": 0.9, "per_base_quality": 32.0,'
    ' "duplication_rate": 0.2, "adapter_contamination": 0.01}'
)

SESSION_ID = "sess-wiring"


def write_registry(root: Path, *, steps: list[dict] | None = None) -> RegistryIndex:
    """A step-a/step-b/step-c registry plus the QC pipeline and the demo chain."""
    for name in ("step-a", "step-b", "step-c"):
        directory = root / name
        directory.mkdir(parents=True)
        (directory / "pipeline.yaml").write_text(
            PIPELINE_TEMPLATE.format(name=name), encoding="utf-8"
        )
    qc = root / "qc-fastq"
    qc.mkdir()
    (qc / "pipeline.yaml").write_text(QC_PIPELINE, encoding="utf-8")
    # The compiler pins the bytes of a registry-local Nextflow script.
    local = root / "local"
    local.mkdir()
    for name in ("demo", "qc"):
        (local / f"{name}.nf").write_text("// pinned local script\n", encoding="utf-8")
    chains = root / "chains"
    chains.mkdir()
    chain_steps = steps or [
        {"id": "a", "pipeline": "step-a"},
        {"id": "b", "pipeline": "step-b", "inputs": {"in": "$steps.a.out"}},
    ]
    (chains / "demo.yaml").write_text(
        yaml.safe_dump({"id": "demo", "data_kind": "wgs", "steps": chain_steps}),
        encoding="utf-8",
    )
    return RegistryIndex(root)


class StepRunner:
    """Fake step runner: writes each step declared outputs, records every call.

    fail names the pipelines whose first attempts exit 1; oom makes that failure
    look like an out-of-memory kill (a strategy-matched repair target).
    """

    def __init__(
        self,
        *,
        fail: frozenset[str] = frozenset(),
        fail_times: int | None = None,
        oom: bool = False,
        oom_pipelines: frozenset[str] | None = None,
        empty: frozenset[str] = frozenset(),
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = fail
        self.fail_times = fail_times
        self.oom = oom
        self.oom_pipelines = oom_pipelines
        self.empty = empty
        self.failures: dict[str, int] = {}

    def run(self, step, inputs, token, *, run_id: str, work_dir: Path) -> StepExecution:
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        self.calls.append(
            {
                "step": step.id,
                "kind": step.kind,
                "pipeline": step.pipeline,
                "run_id": run_id,
                "work_dir": work_dir,
                "inputs": dict(inputs),
            }
        )
        (work_dir / "trace.txt").write_text(
            TRACE.format(process=step.pipeline.upper()), encoding="utf-8"
        )
        for output in step.outputs:
            target = work_dir / output.glob
            target.parent.mkdir(parents=True, exist_ok=True)
            payload = "" if step.pipeline in self.empty else "output\n"
            target.write_text(payload, encoding="utf-8")
        attempts = self.failures.get(step.pipeline, 0)
        self.failures[step.pipeline] = attempts + 1
        failing = step.pipeline in self.fail and (
            self.fail_times is None or attempts < self.fail_times
        )
        if failing:
            is_oom = self.oom if self.oom_pipelines is None else step.pipeline in self.oom_pipelines
            if is_oom:
                (work_dir / "runner.log").write_text("Killed\nCannot allocate memory\n")
            return StepExecution(
                state=RunState.FAILED,
                exit_code=137 if is_oom else 1,
                work_dir=work_dir,
                error_code="runner_failed",
                error="the pipeline failed",
            )
        return StepExecution(state=RunState.SUCCEEDED, exit_code=0, work_dir=work_dir, pid=1)


def make_service(
    tmp_path: Path,
    registry: RegistryIndex,
    runner,
    *,
    session_id: str = SESSION_ID,
    limits: PlanLimits | None = None,
) -> PlanService:
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session(session_id, source="interactive")
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    return PlanService(
        store,
        registry,
        session_id=session_id,
        workspace=data,
        read_roots=(data, registry.path),
        limits=limits or PlanLimits(max_parallel=2, memory_budget_gb=64.0),
        step_runner=runner,
        base_work_dir=tmp_path / "work",
        owner_instance_id="owner-wiring",
        boot_id="boot-wiring",
    )


def _forbidden_runner(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("the graph node called the direct launch function")


def chain_nodes(
    tmp_path: Path,
    registry: RegistryIndex,
    service: PlanService,
    *,
    progress: list[dict] | None = None,
    interventions: list[dict] | None = None,
    preflight_qc: bool = False,
    pipeline: str | None = None,
):
    chain = load_chain_by_id(registry.path, "demo") if pipeline is None else None
    spec = registry.require_runnable(pipeline or chain.steps[0].pipeline)
    analysis = (
        AnalysisSpec.model_validate(yaml.safe_load(CHAIN_MANIFEST))
        if chain is not None
        else AnalysisSpec.model_validate(
            {
                "schema_version": 1,
                "pipeline": pipeline,
                "session": SESSION_ID,
                "inputs": {},
                "follow_up": None,
            }
        )
    )
    return make_stage_nodes(
        analysis,
        spec,
        None,
        NextflowConfig(work_dir=str(tmp_path / "work"), max_concurrent_runs=2),
        SESSION_ID,
        registry=registry,
        chain=chain,
        data_dir=str(tmp_path / "data"),
        plan_service=service,
        preflight_qc=preflight_qc,
        on_progress=(progress.append if progress is not None else None),
        on_intervention=(
            (lambda record: interventions.append(record)) if interventions is not None else None
        ),
    )


def chain_state(tmp_path: Path) -> dict:
    """A fresh session state: prepare_run fixes run_id/work_dir and the plans."""
    return {"messages": [], "params": {}, "error_count": 0}


def plans_in(store: SessionStore) -> int:
    with store.locked() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM plans").fetchone()
    return int(row["n"])


# --- the chain runs through the one executor -----------------------------------


def test_an_explicit_chain_compiles_a_plan_and_runs_it_through_the_executor(
    tmp_path: Path,
) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner()
    service = make_service(tmp_path, registry, runner)
    nodes = chain_nodes(tmp_path, registry, service)

    state = nodes.prepare_run_fn(chain_state(tmp_path))
    saved = service.active()
    assert saved is not None
    assert saved.created_by == "chain"
    assert [step.id for step in saved.steps] == ["a", "b"]
    assert state["active_plan"] == {"plan_id": saved.plan_id, "revision": saved.revision}

    result = nodes.run_pipeline_fn(state)

    # The executor launched both steps; the direct launch function never ran.
    assert [call["pipeline"] for call in runner.calls] == ["step-a", "step-b"]
    run_result = result["run_result"]
    assert run_result["exit_code"] == 0
    assert run_result["chain"] == "demo"
    assert [step["status"] for step in run_result["steps"]] == ["ok", "ok"]


def test_the_plan_result_projects_every_step_run_id_work_dir_and_exit_code(
    tmp_path: Path,
) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner()
    service = make_service(tmp_path, registry, runner)
    nodes = chain_nodes(tmp_path, registry, service)

    result = nodes.run_pipeline_fn(nodes.prepare_run_fn(chain_state(tmp_path)))

    run_result = result["run_result"]
    assert [step["id"] for step in run_result["steps"]] == ["a", "b"]
    for step, call in zip(run_result["steps"], runner.calls, strict=True):
        assert step["run_id"] == call["run_id"]
        assert step["work_dir"] == str(call["work_dir"])
        assert step["exit_code"] == 0
        assert Path(step["work_dir"]).is_dir()
    # Every attempt lives under the executor attempt layout.
    assert all(Path(step["work_dir"]).name == "attempt-1" for step in run_result["steps"])


def test_a_failed_required_step_skips_dependents_and_fails_the_run(tmp_path: Path) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner(fail=frozenset({"step-a"}))
    service = make_service(tmp_path, registry, runner)
    nodes = chain_nodes(tmp_path, registry, service)

    result = nodes.run_pipeline_fn(nodes.prepare_run_fn(chain_state(tmp_path)))

    run_result = result["run_result"]
    assert run_result["exit_code"] == 1
    assert [(step["id"], step["status"]) for step in run_result["steps"]] == [
        ("a", "failed"),
        ("b", "skipped"),
    ]
    assert [call["pipeline"] for call in runner.calls] == ["step-a"]
    # An unrecognised failure is not repaired: the run stays failed (legacy
    # chain semantics; the single-pipeline manual-review gate is Task 6b).


# --- progress contract ---------------------------------------------------------


def test_progress_payload_keeps_the_ui_fields_and_reaches_hundred(tmp_path: Path) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner(fail=frozenset({"step-a"}))
    service = make_service(tmp_path, registry, runner)
    progress: list[dict] = []
    nodes = chain_nodes(tmp_path, registry, service, progress=progress)

    nodes.run_pipeline_fn(nodes.prepare_run_fn(chain_state(tmp_path)))

    assert [payload["percent"] for payload in progress] == [50, 100]
    assert progress[0] == {
        "step": "a",
        "status": "failed",
        "completed_steps": 1,
        "total_steps": 2,
        "percent": 50,
    }
    # A skipped step still counts as completed: the bar must reach 100.
    assert progress[-1]["step"] == "b"
    assert progress[-1]["status"] == "skipped"
    assert set(progress[-1]) == {"step", "status", "completed_steps", "total_steps", "percent"}


# --- resume never replans ------------------------------------------------------


def test_resume_loads_the_checkpointed_plan_without_recompiling(tmp_path: Path) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner()
    service = make_service(tmp_path, registry, runner)
    nodes = chain_nodes(tmp_path, registry, service)

    first = nodes.prepare_run_fn(chain_state(tmp_path))
    compiled = plans_in(service.store)

    # Re-entry (a restart resumes from the same checkpointed state).
    again = nodes.prepare_run_fn(first)

    assert again["active_plan"] == first["active_plan"]
    assert plans_in(service.store) == compiled  # no second revision was compiled

    result = nodes.run_pipeline_fn(again)
    assert result["run_result"]["exit_code"] == 0


def test_a_completed_plan_is_reused_from_the_ledger_not_relaunched(tmp_path: Path) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner()
    service = make_service(tmp_path, registry, runner)
    plan = service.compile_chain(load_chain_by_id(registry.path, "demo"))
    service.save(plan)

    first = service.execute(plan)
    second = service.execute(service.load(plan.plan_id, plan.revision))

    assert first.status is PlanStatus.SUCCEEDED
    assert second.status is PlanStatus.SUCCEEDED
    assert len(runner.calls) == 2  # one launch per step, never a second one
    assert [step.run_id for step in first.steps] == [step.run_id for step in second.steps]


# --- QC preflight --------------------------------------------------------------


class QCRunner(StepRunner):
    """Writes the QC summary the preflight gate reads."""

    def __init__(self, summary: str = QC_SUMMARY) -> None:
        super().__init__()
        self.summary = summary

    def run(self, step, inputs, token, *, run_id: str, work_dir: Path) -> StepExecution:
        result = super().run(step, inputs, token, run_id=run_id, work_dir=work_dir)
        if step.pipeline == "qc-fastq":
            target = Path(work_dir) / "results" / "qc_summary.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(self.summary, encoding="utf-8")
        return result


def test_the_qc_preflight_is_a_one_step_plan(tmp_path: Path) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = QCRunner()
    service = make_service(tmp_path, registry, runner)
    nodes = chain_nodes(tmp_path, registry, service, pipeline="step-a", preflight_qc=True)

    state = nodes.prepare_run_fn(chain_state(tmp_path))
    qc_plan = service.load(state["qc_plan"]["plan_id"], state["qc_plan"]["revision"])

    assert len(qc_plan.steps) == 1
    assert qc_plan.steps[0].pipeline == "qc-fastq"
    assert qc_plan.created_by == "preflight"

    result = nodes.qc_preflight_fn(state)

    assert result.get("hitl_pending") is None
    assert result["qc_preflight"]["verdict"] == "qc_pass"
    assert [call["pipeline"] for call in runner.calls] == ["qc-fastq"]


def test_a_zero_byte_qc_summary_is_a_failed_step(tmp_path: Path) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = QCRunner(summary="")
    service = make_service(tmp_path, registry, runner)
    nodes = chain_nodes(tmp_path, registry, service, pipeline="step-a", preflight_qc=True)

    state = nodes.prepare_run_fn(chain_state(tmp_path))
    result = nodes.qc_preflight_fn(state)

    plan_run = service.execute(
        service.load(state["qc_plan"]["plan_id"], state["qc_plan"]["revision"]),
        allow_superseded=True,
    )
    assert plan_run.status is PlanStatus.FAILED
    assert plan_run.steps[0].error_code == "empty_output"
    assert result["hitl_pending"]["type"] == "qc_gate"
    assert result["qc_preflight"]["error"]


# --- healing: a new immutable revision, never a mutation -----------------------


def test_a_failed_plan_is_repaired_by_a_new_revision_with_only_repair_steps(
    tmp_path: Path,
) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner(fail=frozenset({"step-b"}), fail_times=1, oom=True)
    service = make_service(tmp_path, registry, runner)
    plan = service.compile_chain(load_chain_by_id(registry.path, "demo"))
    service.save(plan)

    run = service.execute(plan)
    assert run.status is PlanStatus.FAILED
    assert service.open_runs() == []

    repair = service.compose_repair(plan, run)
    assert repair is not None
    assert repair.plan_id != plan.plan_id
    assert repair.revision == plan.revision + 1
    assert [step.id for step in repair.steps] == ["b"]
    assert [step.kind for step in repair.steps] == ["repair"]
    failed = next(step for step in run.steps if step.step_id == "b")
    assert repair.steps[0].parent_run_id == failed.run_id
    # The repaired step keeps its sealed params; the revision is never a mutation.
    original = next(step for step in plan.steps if step.id == "b")
    assert repair.steps[0].params == original.params
    # Its producer is not re-run: the cross-revision input is the concrete
    # artifact of the succeeded attempt.
    produced = next(step for step in run.steps if step.step_id == "a")
    assert repair.steps[0].inputs["in"] == str(Path(produced.work_dir) / "results" / "step-a.txt")

    service.save(repair)
    repaired = service.execute(repair)

    assert repaired.status is PlanStatus.SUCCEEDED
    assert [call["pipeline"] for call in runner.calls] == ["step-a", "step-b", "step-b"]
    assert service.active() is not None
    assert service.active().revision == repair.revision


def test_the_repair_is_published_through_on_intervention(tmp_path: Path) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner(fail=frozenset({"step-b"}), fail_times=1, oom=True)
    service = make_service(tmp_path, registry, runner)
    plan = service.compile_chain(load_chain_by_id(registry.path, "demo"))
    service.save(plan)
    published: list[dict] = []

    run, interventions = service.execute_with_repairs(plan, on_intervention=published.append)

    assert run.status is PlanStatus.SUCCEEDED
    assert len(published) == 1
    assert interventions == published
    record = published[0]
    assert record["type"] == "infrastructural"
    assert record["strategy"] == "oom"
    assert record["after"]["kind"] == "repair"
    assert record["after"]["parent_run_id"] == record["before"]["run_id"]
    # The projection reports the repair attempt of the healed step.
    assert record["before"]["run_id"] != run.steps[1].run_id
    assert service.active() is not None
    assert service.active().revision == 2


def test_repair_activation_is_refused_while_a_run_record_is_open(tmp_path: Path) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner(fail=frozenset({"step-b"}), fail_times=1, oom=True)
    service = make_service(tmp_path, registry, runner)
    plan = service.compile_chain(load_chain_by_id(registry.path, "demo"))
    service.save(plan)
    run = service.execute(plan)
    repair = service.compose_repair(plan, run)
    assert repair is not None
    before = plans_in(service.store)

    # A sibling process still owns an open RunRecord of this session (a fresh
    # attempt key, so this is a new open row, not the finished attempt 1).
    ledger = RunLedger(service.store, owner_instance_id="owner-other", boot_id="boot-other")
    step = next(item for item in plan.steps if item.id == "a")
    open_run = ledger.prepare(plan, step, 2, tmp_path / "work" / "other")
    assert open_run.state is RunState.PRELAUNCH
    assert service.open_runs() == [open_run]

    with pytest.raises(PlanConflict, match="open RunRecords"):
        service.save(repair)

    assert plans_in(service.store) == before  # no new revision, no side effect
    published: list[dict] = []
    run, interventions = service.execute_with_repairs(plan, on_intervention=published.append)
    assert run.status is PlanStatus.FAILED
    assert published == []  # no intervention for a repair that never activated
    assert interventions == []
    assert plans_in(service.store) == before
    assert len(runner.calls) == 2


def test_the_chain_heals_a_matched_failure_and_publishes_the_intervention(
    tmp_path: Path,
) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner(fail=frozenset({"step-b"}), fail_times=1, oom=True)
    service = make_service(tmp_path, registry, runner)
    interventions: list[dict] = []
    nodes = chain_nodes(tmp_path, registry, service, interventions=interventions)

    result = nodes.run_pipeline_fn(nodes.prepare_run_fn(chain_state(tmp_path)))

    run_result = result["run_result"]
    assert run_result["exit_code"] == 0
    assert [call["pipeline"] for call in runner.calls] == ["step-a", "step-b", "step-b"]
    assert [step["status"] for step in run_result["steps"]] == ["ok", "ok"]
    assert len(interventions) == 1
    assert interventions[0]["strategy"] == "oom"
    assert result["interventions"] == interventions
    # The repair revision is the active plan of the session.
    assert service.active().revision == 2


# --- regression: a repaired lineage must not look successful -------------------


def test_a_repaired_chain_also_runs_the_step_skipped_by_its_failed_producer(
    tmp_path: Path,
) -> None:
    """A repaired producer must let its dependents run, not leave them skipped."""
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner(fail=frozenset({"step-a"}), fail_times=1, oom=True)
    service = make_service(tmp_path, registry, runner)
    nodes = chain_nodes(tmp_path, registry, service)

    result = nodes.run_pipeline_fn(nodes.prepare_run_fn(chain_state(tmp_path)))

    run_result = result["run_result"]
    # The repair revision contains the repaired producer AND the step it blocked.
    assert [call["pipeline"] for call in runner.calls] == ["step-a", "step-a", "step-b"]
    assert [(step["id"], step["status"]) for step in run_result["steps"]] == [
        ("a", "ok"),
        ("b", "ok"),
    ]
    assert run_result["exit_code"] == 0


def test_a_required_failure_beside_a_repaired_step_still_fails_the_run(
    tmp_path: Path,
) -> None:
    """The merged status must reflect every required step, not just the last run."""
    registry = write_registry(
        tmp_path / "pipelines",
        steps=[{"id": "a", "pipeline": "step-a"}, {"id": "b", "pipeline": "step-b"}],
    )
    runner = StepRunner(
        fail=frozenset({"step-a", "step-b"}),
        fail_times=1,
        oom_pipelines=frozenset({"step-b"}),
    )
    service = make_service(tmp_path, registry, runner)
    nodes = chain_nodes(tmp_path, registry, service)

    result = nodes.run_pipeline_fn(nodes.prepare_run_fn(chain_state(tmp_path)))

    run_result = result["run_result"]
    assert [(step["id"], step["status"]) for step in run_result["steps"]] == [
        ("a", "failed"),
        ("b", "ok"),
    ]
    assert run_result["exit_code"] == 1
    assert run_result["plan_status"] == "failed"
    # The LLM still sees the failure observation of the unrepaired step.
    assert any('"error_class": "unknown"' in str(m.content) for m in result["messages"])


def test_a_repair_step_whose_producer_failed_is_not_composed(tmp_path: Path) -> None:
    """A failed producer artifact is never consumed by a repair."""
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner(fail=frozenset({"step-a"}))  # always fails, writes outputs
    service = make_service(tmp_path, registry, runner)
    plan = service.compile_chain(load_chain_by_id(registry.path, "demo"))
    service.save(plan)

    run = service.execute(plan)
    producer = next(step for step in run.steps if step.step_id == "a")
    assert producer.status is StepStatus.FAILED
    # The failed producer did write its declared output, and the consumer failed
    # for a strategy-matched reason: the artifact must still not be consumed.
    consumer_work = tmp_path / "consumer"
    consumer_work.mkdir()
    (consumer_work / "runner.log").write_text("Killed\nCannot allocate memory\n")
    fabricated = PlanRun(
        run_id=run.run_id,
        plan_id=run.plan_id,
        revision=run.revision,
        session_id=run.session_id,
        status=PlanStatus.FAILED,
        steps=(
            producer,
            StepRun(
                step_id="b",
                status=StepStatus.FAILED,
                run_id="run-consumer",
                work_dir=str(consumer_work),
                exit_code=137,
            ),
        ),
    )

    assert service.compose_repair(plan, fabricated) is None


def test_progress_does_not_regress_when_a_repair_has_several_steps(
    tmp_path: Path,
) -> None:
    """The UI bar is monotonic: a repair run must not report 50 after 100."""
    registry = write_registry(
        tmp_path / "pipelines",
        steps=[{"id": "a", "pipeline": "step-a"}, {"id": "b", "pipeline": "step-b"}],
    )
    runner = StepRunner(fail=frozenset({"step-a", "step-b"}), fail_times=1, oom=True)
    service = make_service(tmp_path, registry, runner)
    progress: list[dict] = []
    nodes = chain_nodes(tmp_path, registry, service, progress=progress)

    result = nodes.run_pipeline_fn(nodes.prepare_run_fn(chain_state(tmp_path)))

    assert result["run_result"]["exit_code"] == 0
    assert [payload["percent"] for payload in progress] == [50, 100]


# --- regression: the QC preflight revision stays executable -------------------


def test_a_chain_session_runs_its_qc_preflight_before_the_chain(tmp_path: Path) -> None:
    """The preflight plan is superseded by the chain plan but must still run."""
    registry = write_registry(tmp_path / "pipelines")
    runner = QCRunner()
    service = make_service(tmp_path, registry, runner)
    nodes = chain_nodes(tmp_path, registry, service, preflight_qc=True)

    state = nodes.prepare_run_fn(chain_state(tmp_path))
    result = nodes.qc_preflight_fn(state)

    assert result.get("hitl_pending") is None
    assert result["qc_preflight"]["verdict"] == "qc_pass"
    assert [call["pipeline"] for call in runner.calls] == ["qc-fastq"]

    chain_result = nodes.run_pipeline_fn(state)

    assert chain_result["run_result"]["exit_code"] == 0
    assert [call["pipeline"] for call in runner.calls] == ["qc-fastq", "step-a", "step-b"]


# --- regression: a repaired lineage resumes without a spurious failure --------


def test_re_entry_after_a_repair_executes_the_healed_revision(tmp_path: Path) -> None:
    """A crash after the repair must not replay the superseded revision."""
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner(fail=frozenset({"step-b"}), fail_times=1, oom=True)
    service = make_service(tmp_path, registry, runner)
    nodes = chain_nodes(tmp_path, registry, service)
    checkpoint = nodes.prepare_run_fn(chain_state(tmp_path))

    first = nodes.run_pipeline_fn(dict(checkpoint))
    assert first["run_result"]["exit_code"] == 0

    # The crash happened before the node checkpointed: the state still names
    # the original (now superseded) revision.
    second = nodes.run_pipeline_fn(dict(checkpoint))

    assert second["run_result"]["exit_code"] == 0
    assert [step["status"] for step in second["run_result"]["steps"]] == ["ok", "ok"]
    # The succeeded records are reused: no step was launched a third time.
    assert [call["pipeline"] for call in runner.calls] == ["step-a", "step-b", "step-b"]


# --- regression: the intervention record is truthful -------------------------


def test_the_intervention_records_the_intended_change_as_not_applied(
    tmp_path: Path,
) -> None:
    """The record shows what the strategy intended, marked as not applied."""
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner(fail=frozenset({"step-b"}), fail_times=1, oom=True)
    service = make_service(tmp_path, registry, runner)
    plan = service.compile_chain(load_chain_by_id(registry.path, "demo"))
    service.save(plan)
    published: list[dict] = []

    service.execute_with_repairs(plan, on_intervention=published.append)

    record = published[0]
    assert record["strategy"] == "oom"
    assert record["after"]["applied"] is False
    # The strategy intent (a fresh OOM default of 4 GB) is recorded even though
    # this plan revision cannot express it and re-runs the sealed step.
    assert record["before"]["resources"] is None
    assert record["after"]["resources"] == {"cpus": 1, "memory_gb": 4}
    assert record["after"]["kind"] == "repair"


# --- regression: a resumed lineage re-verifies what it trusts -----------------


def test_a_resumed_lineage_reverifies_the_succeeded_root_steps(tmp_path: Path) -> None:
    """A recorded success whose output disappeared is not success on resume."""
    registry = write_registry(
        tmp_path / "pipelines",
        steps=[{"id": "a", "pipeline": "step-a"}, {"id": "b", "pipeline": "step-b"}],
    )
    runner = StepRunner(fail=frozenset({"step-b"}), fail_times=1, oom=True)
    service = make_service(tmp_path, registry, runner)
    nodes = chain_nodes(tmp_path, registry, service)
    checkpoint = nodes.prepare_run_fn(chain_state(tmp_path))

    first = nodes.run_pipeline_fn(dict(checkpoint))
    assert first["run_result"]["exit_code"] == 0

    # The succeeded root step lost its declared output after the repair.
    producer = next(call for call in runner.calls if call["pipeline"] == "step-a")
    (Path(producer["work_dir"]) / "results" / "step-a.txt").unlink()

    second = nodes.run_pipeline_fn(dict(checkpoint))

    run_result = second["run_result"]
    assert run_result["exit_code"] == 1
    assert run_result["plan_status"] == "failed"
    assert [(step["id"], step["status"]) for step in run_result["steps"]] == [
        ("a", "failed"),
        ("b", "ok"),
    ]
    # Nothing is relaunched: the step is invalidated, not re-run (the two
    # independent steps may finish in either order).
    assert sorted(call["pipeline"] for call in runner.calls) == [
        "step-a",
        "step-b",
        "step-b",
    ]
    root = service.load(checkpoint["active_plan"]["plan_id"], checkpoint["active_plan"]["revision"])
    outcome = service.lineage_outcomes(root)["a"]
    assert outcome.status is StepStatus.FAILED
    assert outcome.error_code == "output_changed"


# --- regression: a repair never satisfies a still-failed dependency ----------


def test_a_skipped_step_is_not_repaired_while_another_dependency_failed(
    tmp_path: Path,
) -> None:
    """A repair revision must keep every remaining dependency satisfied."""
    registry = write_registry(
        tmp_path / "pipelines",
        steps=[
            {"id": "a", "pipeline": "step-a"},
            {"id": "c", "pipeline": "step-c"},
            {"id": "d", "pipeline": "step-b", "needs": ["a", "c"]},
        ],
    )
    # a fails out-of-memory once (repairable); c fails unrecognised (never repaired).
    runner = StepRunner(
        fail=frozenset({"step-a", "step-c"}),
        fail_times=1,
        oom_pipelines=frozenset({"step-a"}),
    )
    service = make_service(tmp_path, registry, runner)
    nodes = chain_nodes(tmp_path, registry, service)

    result = nodes.run_pipeline_fn(nodes.prepare_run_fn(chain_state(tmp_path)))

    repair = service.active()
    assert repair is not None and repair.created_by == "repair"
    # d depends on c, which is still failed: d must not be in the repair revision.
    assert [step.id for step in repair.steps] == ["a"]
    assert "step-b" not in [call["pipeline"] for call in runner.calls]
    assert sorted(call["pipeline"] for call in runner.calls) == [
        "step-a",
        "step-a",
        "step-c",
    ]
    assert result["run_result"]["exit_code"] == 1


# --- the single pipeline runs through the same executor (Task 6b) -------------


def pipeline_nodes(
    tmp_path: Path,
    registry: RegistryIndex,
    service: PlanService,
    *,
    pipeline: str = "step-a",
    progress: list[dict] | None = None,
    interventions: list[dict] | None = None,
    reference: Any = None,
):
    """The single-pipeline node set: no chain, one registry pipeline."""
    analysis = AnalysisSpec.model_validate(
        {
            "schema_version": 1,
            "pipeline": pipeline,
            "session": SESSION_ID,
            "inputs": {},
            "follow_up": None,
        }
    )
    return make_stage_nodes(
        analysis,
        registry.require_runnable(pipeline),
        reference,
        NextflowConfig(work_dir=str(tmp_path / "work"), max_concurrent_runs=2),
        SESSION_ID,
        registry=registry,
        data_dir=str(tmp_path / "data"),
        plan_service=service,
        on_progress=(progress.append if progress is not None else None),
        on_intervention=(
            (lambda record: interventions.append(record)) if interventions is not None else None
        ),
    )


def test_the_single_pipeline_compiles_a_plan_and_runs_it_through_the_executor(
    tmp_path: Path,
) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner()
    service = make_service(tmp_path, registry, runner)
    nodes = pipeline_nodes(tmp_path, registry, service)

    state = nodes.prepare_run_fn(chain_state(tmp_path))
    saved = service.active()
    assert saved is not None
    assert saved.created_by == "single"
    assert [step.pipeline for step in saved.steps] == ["step-a"]
    assert state["active_plan"] == {"plan_id": saved.plan_id, "revision": saved.revision}

    result = nodes.run_pipeline_fn(state)

    # The one executor launched the pipeline; nothing else could have.
    assert [call["pipeline"] for call in runner.calls] == ["step-a"]
    assert [call["kind"] for call in runner.calls] == ["pipeline"]
    run_result = result["run_result"]
    assert run_result["exit_code"] == 0
    assert [step["id"] for step in run_result["steps"]] == ["step-a"]
    assert run_result["steps"][0]["status"] == "ok"
    assert run_result["steps"][0]["run_id"] == runner.calls[0]["run_id"]
    assert run_result["steps"][0]["work_dir"] == str(runner.calls[0]["work_dir"])
    assert run_result["plan_status"] == "succeeded"


def test_the_single_pipeline_projects_progress_and_keeps_the_run_result_keys(
    tmp_path: Path,
) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner()
    service = make_service(tmp_path, registry, runner)
    progress: list[dict] = []
    nodes = pipeline_nodes(tmp_path, registry, service, progress=progress)

    result = nodes.run_pipeline_fn(nodes.prepare_run_fn(chain_state(tmp_path)))

    assert progress == [
        {
            "step": "step-a",
            "status": "ok",
            "completed_steps": 1,
            "total_steps": 1,
            "percent": 100,
        }
    ]
    run_result = result["run_result"]
    # The legacy keys the UI and the report read are still there; the plan
    # projection only adds.
    for key in ("run_id", "work_dir", "exit_code", "resumed"):
        assert key in run_result
    for key in ("steps", "plan_id", "plan_revision", "plan_status"):
        assert key in run_result


def test_a_single_pipeline_resume_loads_the_checkpointed_plan_without_recompiling(
    tmp_path: Path,
) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner()
    service = make_service(tmp_path, registry, runner)
    nodes = pipeline_nodes(tmp_path, registry, service)

    first = nodes.prepare_run_fn(chain_state(tmp_path))
    compiled = plans_in(service.store)
    again = nodes.prepare_run_fn(first)
    assert again["active_plan"] == first["active_plan"]
    assert plans_in(service.store) == compiled

    first_run = nodes.run_pipeline_fn(again)
    second = nodes.run_pipeline_fn(again)

    # The verified RunRecord is reused: one launch for one step, ever.
    assert [call["pipeline"] for call in runner.calls] == ["step-a"]
    assert second["run_result"]["steps"] == first_run["run_result"]["steps"]


def test_the_single_pipeline_heals_through_a_repair_revision_not_the_legacy_loop(
    tmp_path: Path,
) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner(fail=frozenset({"step-a"}), fail_times=1, oom=True)
    service = make_service(tmp_path, registry, runner)
    interventions: list[dict] = []
    nodes = pipeline_nodes(tmp_path, registry, service, interventions=interventions)

    result = nodes.run_pipeline_fn(nodes.prepare_run_fn(chain_state(tmp_path)))

    run_result = result["run_result"]
    assert run_result["exit_code"] == 0
    # The repair is a new immutable revision, not a re-run of the same request.
    assert [call["kind"] for call in runner.calls] == ["pipeline", "repair"]
    assert [call["pipeline"] for call in runner.calls] == ["step-a", "step-a"]
    assert len(interventions) == 1
    assert interventions[0]["after"]["kind"] == "repair"
    assert interventions[0]["after"]["applied"] is False
    active = service.active()
    assert active is not None and active.created_by == "repair"
    assert result["interventions"] == interventions


def test_an_unpinned_reference_pauses_for_manual_review_without_launching(
    tmp_path: Path,
) -> None:
    from loom.registry.references import PLACEHOLDER_SHA256, ReferenceEntry

    registry = write_registry(tmp_path / "pipelines")
    manifest = registry.path / "step-a" / "pipeline.yaml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace(
            "reference_required: false", "reference_required: true"
        ),
        encoding="utf-8",
    )
    registry = RegistryIndex(registry.path)
    reference = ReferenceEntry(
        organism="Oryza_sativa",
        assembly="IRGSP-1.0",
        source="Ensembl Plants",
        source_release="release 59",
        sha256=PLACEHOLDER_SHA256,
        annotation_quality="high",
    )
    runner = StepRunner()
    service = make_service(tmp_path, registry, runner)
    nodes = pipeline_nodes(tmp_path, registry, service, reference=reference)

    state = nodes.prepare_run_fn(chain_state(tmp_path))
    result = nodes.run_pipeline_fn(state)

    assert result["hitl_pending"]["type"] == "manual_review"
    assert result["hitl_pending"]["content"]["reason"] == "reference_unpinned"
    assert runner.calls == []  # nothing was launched
    assert service.open_runs() == []


def test_a_restarted_plan_yields_interrupted_hitl_and_never_relaunches(
    tmp_path: Path,
) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner()
    service = make_service(tmp_path, registry, runner)
    nodes = pipeline_nodes(tmp_path, registry, service)

    state = nodes.prepare_run_fn(chain_state(tmp_path))
    plan = service.active()
    assert plan is not None
    # The "old boot" died with an open RunRecord for the checkpointed plan.
    old_boot = RunLedger(service.store, owner_instance_id="owner-old", boot_id="boot-old")
    old_boot.prepare(plan, plan.steps[0], 1, tmp_path / "work" / "old")

    result = nodes.run_pipeline_fn(state)

    # Task 8 owns adoption: until then a restart pauses instead of relaunching.
    assert result["hitl_pending"]["type"] == "manual_review"
    assert result["hitl_pending"]["content"]["reason"] == "run_interrupted"
    assert result["run_result"]["exit_code"] != 0
    assert result["run_result"]["plan_status"] == "interrupted"
    assert runner.calls == []


# --- the session-level done gate reads the ledger (Task 6b) -------------------


def test_the_done_gate_refuses_done_while_a_run_awaits_a_human(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from loom.core.config import LoomConfig
    from loom.execution.models import RunState, VerificationState
    from loom.server.runner_service import SessionRunnerService
    from tests.conftest import FakeLLM

    registry = write_registry(tmp_path / "pipelines")
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    store = SessionStore(config.db_path)
    session_id = "sess-done-gate"
    store.create_session(session_id, source="interactive")
    service = SessionRunnerService(store, config, llm=FakeLLM([AIMessage(content="ok")]))
    plan_service = PlanService(
        store,
        registry,
        session_id=session_id,
        workspace=tmp_path / "data",
        read_roots=(tmp_path / "data", registry.path),
        limits=PlanLimits(max_parallel=1, memory_budget_gb=16.0),
        step_runner=StepRunner(),
        base_work_dir=tmp_path / "work",
        owner_instance_id="owner-gate",
        boot_id="boot-gate",
    )
    plan = plan_service.compile_single("step-a")
    plan_service.save(plan)
    ledger = RunLedger(store, owner_instance_id="owner-old", boot_id="boot-old")
    record = ledger.prepare(plan, plan.steps[0], 1, tmp_path / "work" / "old")
    ledger.mark_running(record.run_id, 4242)
    ledger.freeze_outputs(record.run_id, {})
    ledger.mark_verification(record.run_id, VerificationState.VERIFIED)
    ledger.finish(record.run_id, RunState.VERIFIED_WITHOUT_EXIT_CODE)

    # Task 9: done requires the crate and report keys; a finalizer stand-in
    # must return them (the real one writes the artifacts).
    service._finalize_provenance = lambda *args, **kwargs: ProvenanceResult(  # type: ignore[method-assign]
        crate_key="crate", report_key="report"
    )
    snapshot = SimpleNamespace(
        values={
            "pipeline": "step-a",
            "run_result": {"run_id": "r1", "work_dir": str(tmp_path), "exit_code": 0},
        }
    )
    service._finish(
        session_id,
        snapshot,
        (
            AnalysisSpec.model_validate(
                {
                    "schema_version": 1,
                    "pipeline": "step-a",
                    "session": session_id,
                    "inputs": {},
                }
            ),
            None,
            registry,
        ),
    )

    # The graph text claims success; the ledger says a run still needs a human.
    assert store.get_session(session_id)["status"] == "failed"
    errors = [event for event in service.events.replay(session_id) if event.kind == "error"]
    assert errors and errors[-1].payload["code"] == "unverified_run"

    # Control: the same drive without that record reaches done.
    control = "sess-done-gate-control"
    store.create_session(control, source="interactive")
    service._finish(
        control,
        SimpleNamespace(values={"run_result": {"run_id": "r2", "exit_code": 0}}),
        (
            AnalysisSpec.model_validate(
                {
                    "schema_version": 1,
                    "pipeline": "step-a",
                    "session": control,
                    "inputs": {},
                }
            ),
            None,
            registry,
        ),
    )
    assert store.get_session(control)["status"] == "done"


# --- the agent runtime through the same executor (Task 6c) --------------------

#: A one-step proposal the agent may send: no literal inputs, a registry pipeline.
AGENT_PROPOSAL = {"goal": "QC the reads", "steps": [{"id": "step-a", "pipeline": "step-a"}]}


def agent_config(tmp_path: Path, registry: RegistryIndex, **overrides: Any) -> Any:
    """A config whose agent path plans against the tmp registry and work dir."""
    from loom.core.config import LoomConfig

    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    return LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        artifact_root=str(tmp_path / "runs"),
        registry_path=str(registry.path),
        references_path=str(tmp_path / "references"),
        data_roots=[str(data)],
        nextflow=NextflowConfig(work_dir=str(tmp_path / "work"), max_concurrent_runs=2),
        agent_loop=overrides.pop("agent_loop", True),
        agent_mode=overrides.pop("agent_mode", "auto"),
        agent_profiling=False,
        **overrides,
    )


def agent_session(
    tmp_path: Path,
    registry: RegistryIndex,
    runner: Any,
    *,
    runtime: str | None = "agent",
    session_id: str = SESSION_ID,
    status: str = "pending",
    **overrides: Any,
):
    """A session service whose agent path runs plans through the injected runner."""
    from loom.server.runner_service import SessionRunnerService
    from tests.conftest import FakeLLM

    config = agent_config(tmp_path, registry, **overrides)
    store = SessionStore(config.db_path)
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    (data / "s1.fastq.gz").write_bytes(b"")
    store.create_session(
        session_id,
        source="interactive",
        task_text="посчитай QC",
        data_dir=str(data),
        mode="explore",
        runtime=runtime,
    )
    if status != "pending":
        store.update_status(session_id, status)
    service = SessionRunnerService(
        store,
        config,
        llm=FakeLLM([AIMessage(content="ok")]),
        step_runner=runner,
    )
    return config, store, service


def scripted_decider(decisions: list[Any]) -> Any:
    """A decider answering in order, repeating the last decision."""
    from loom.agent.loop import ModelDecision

    calls = {"n": 0}

    def decide(observations: list[str]) -> ModelDecision:
        index = min(calls["n"], len(decisions) - 1)
        calls["n"] += 1
        return decisions[index]

    return decide


def test_an_agent_session_runs_its_plan_through_the_one_executor(tmp_path: Path) -> None:
    """run_plan compiles, saves and executes through PlanService, not a launcher."""
    from loom.agent.loop import ModelDecision

    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner()
    _config, store, service = agent_session(tmp_path, registry, runner)
    decider = scripted_decider(
        [
            ModelDecision(thought="QC", tool="run_plan", arguments={"proposal": AGENT_PROPOSAL}),
            ModelDecision(thought="итог", final="QC готов"),
        ]
    )
    service._build_decider = lambda session_id, task, tools: decider  # type: ignore[method-assign]
    try:
        service._execute_inner(SESSION_ID, "start")
    finally:
        service.shutdown()

    assert [call["pipeline"] for call in runner.calls] == ["step-a"]
    assert [call["kind"] for call in runner.calls] == ["pipeline"]
    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "done"
    # The agent's run is a durable, verified RunRecord of this session.
    ledger = RunLedger(store, owner_instance_id="test", boot_id="test")
    records = ledger.runs_for_session(SESSION_ID)
    assert len(records) == 1
    assert records[0].state is RunState.SUCCEEDED
    assert records[0].verification_state is VerificationState.VERIFIED
    actions = [row["action"] for row in store.decisions(SESSION_ID)]
    assert "run_plan" in actions and actions[-1] == "final"


def test_agent_progress_keeps_the_pipeline_progress_payload(tmp_path: Path) -> None:
    """The bar is fed by the PlanRun step, not by the deleted run_dag."""
    from loom.agent.loop import ModelDecision

    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner()
    _config, store, service = agent_session(tmp_path, registry, runner)
    decider = scripted_decider(
        [
            ModelDecision(thought="QC", tool="run_plan", arguments={"proposal": AGENT_PROPOSAL}),
            ModelDecision(thought="итог", final="готово"),
        ]
    )
    service._build_decider = lambda session_id, task, tools: decider  # type: ignore[method-assign]
    try:
        service._execute_inner(SESSION_ID, "start")
    finally:
        service.shutdown()

    events = [
        event for event in store.get_events(SESSION_ID) if event["kind"] == "pipeline_progress"
    ]
    assert len(events) == 1
    payload = json.loads(events[0]["payload"])
    assert payload == {
        "step": "step-a",
        "status": "ok",
        "completed_steps": 1,
        "total_steps": 1,
        "percent": 100,
    }


def test_an_invalid_agent_proposal_creates_no_run_record(tmp_path: Path) -> None:
    from loom.agent.loop import ModelDecision

    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner()
    _config, store, service = agent_session(tmp_path, registry, runner)
    decider = scripted_decider(
        [
            ModelDecision(
                thought="?",
                tool="run_plan",
                arguments={"proposal": {"goal": "x", "steps": [{"id": "a", "pipeline": "ghost"}]}},
            ),
            ModelDecision(thought="итог", final="пайплайна нет"),
        ]
    )
    service._build_decider = lambda session_id, task, tools: decider  # type: ignore[method-assign]
    try:
        service._execute_inner(SESSION_ID, "start")
    finally:
        service.shutdown()

    assert runner.calls == []
    ledger = RunLedger(store, owner_instance_id="test", boot_id="test")
    assert ledger.runs_for_session(SESSION_ID) == []
    row = next(item for item in store.decisions(SESSION_ID) if item["tool"] == "run_plan")
    assert row["outcome"] == "error"
    # The tool said *why*: an unknown pipeline is a structured refusal.
    step = next(
        json.loads(event["payload"])
        for event in store.get_events(SESSION_ID)
        if event["kind"] == "agent_step" and json.loads(event["payload"]).get("tool") == "run_plan"
    )
    assert step["error_code"] == "invalid_plan"
    assert "ghost" in step["observation"]


def test_an_agent_session_with_an_unverified_run_never_reaches_done(tmp_path: Path) -> None:
    """The done gate reads the ledger: a run awaiting a human is not done."""
    from loom.agent.loop import ModelDecision

    class LostExitCode(StepRunner):
        def run(self, step, inputs, token, *, run_id: str, work_dir: Path) -> StepExecution:
            result = super().run(step, inputs, token, run_id=run_id, work_dir=work_dir)
            return StepExecution(
                state=RunState.SUCCEEDED, exit_code=None, work_dir=result.work_dir, pid=4242
            )

    registry = write_registry(tmp_path / "pipelines")
    _config, store, service = agent_session(tmp_path, registry, LostExitCode())
    decider = scripted_decider(
        [
            ModelDecision(thought="QC", tool="run_plan", arguments={"proposal": AGENT_PROPOSAL}),
            ModelDecision(thought="итог", final="готово"),
        ]
    )
    service._build_decider = lambda session_id, task, tools: decider  # type: ignore[method-assign]
    try:
        service._execute_inner(SESSION_ID, "start")
    finally:
        service.shutdown()

    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "failed"
    errors = [
        json.loads(event["payload"])
        for event in store.get_events(SESSION_ID)
        if event["kind"] == "error"
    ]
    assert errors and errors[-1]["code"] == "unverified_run"


# --- the runtime marker decides the path, never a plan or a transcript --------


def test_session_runtime_records_the_agent_and_graph_decisions(tmp_path: Path) -> None:
    from loom.server.runner_service import session_runtime

    registry = write_registry(tmp_path / "pipelines")
    config = agent_config(tmp_path, registry)

    assert session_runtime(config, agent_mode="auto", chain=None) == "agent"
    assert session_runtime(config, agent_mode="manual", chain=None) == "agent"
    # Explore is an agent mode (research first, compute behind approval).
    assert session_runtime(config, agent_mode="explore", chain=None) == "agent"
    # A chain is planned execution and stays on the graph runtime.
    assert session_runtime(config, agent_mode="auto", chain="demo") == "graph"
    # The deployment switch wins over the operator's mode.
    from loom.core.config import LoomConfig

    off = LoomConfig(db_path=str(tmp_path / "off.db"), agent_loop=False)
    assert session_runtime(off, agent_mode="auto", chain=None) == "graph"


def test_a_session_without_a_runtime_marker_pauses_for_hitl(tmp_path: Path) -> None:
    """No marker means no guess: the session stops for a human (fail closed)."""
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner()
    _config, store, service = agent_session(tmp_path, registry, runner, runtime=None)
    try:
        service._execute_inner(SESSION_ID, "start")
    finally:
        service.shutdown()

    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "waiting_hitl"
    pending = store.get_pending(SESSION_ID)
    assert pending is not None and pending["type"] == "manual_review"
    content = json.loads(pending["content"])
    assert content["reason"] == "runtime_unknown"
    assert runner.calls == []
    assert [event["kind"] for event in store.get_events(SESSION_ID)] == ["hitl_pending"]


def test_a_resumed_agent_session_routes_on_the_marker_not_the_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from loom.agent.loop import ModelDecision

    registry = write_registry(tmp_path / "pipelines")
    _config, store, service = agent_session(tmp_path, registry, StepRunner(), status="running")
    decider = scripted_decider([ModelDecision(thought="итог", final="готово")])
    service._build_decider = lambda session_id, task, tools: decider  # type: ignore[method-assign]

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a resumed agent session must not enter the graph")

    monkeypatch.setattr(service, "_load_context", boom)
    try:
        service._execute_inner(SESSION_ID, "resume")
    finally:
        service.shutdown()

    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "done"


def test_a_resumed_graph_session_routes_on_the_marker_not_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = write_registry(tmp_path / "pipelines")
    _config, store, service = agent_session(
        tmp_path, registry, StepRunner(), runtime="graph", status="running"
    )

    calls: list[str] = []
    monkeypatch.setattr(service, "_run_agent", lambda session_id: calls.append(session_id))
    try:
        service._execute_inner(SESSION_ID, "resume")
    finally:
        service.shutdown()

    # The graph path owns the session; it fails here because the session has no
    # checkpoint to resume from (nothing ran before the restart).
    assert calls == []
    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "failed"


def test_the_runtime_marker_survives_a_reopen_and_still_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart reads the marker from the row, not from a plan or transcript."""
    from loom.agent.loop import ModelDecision
    from loom.server.runner_service import SessionRunnerService
    from tests.conftest import FakeLLM

    registry = write_registry(tmp_path / "pipelines")
    config = agent_config(tmp_path, registry)
    first = SessionStore(config.db_path)
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    first.create_session(
        SESSION_ID,
        source="interactive",
        task_text="посчитай QC",
        data_dir=str(data),
        mode="explore",
        runtime="agent",
    )
    first.update_status(SESSION_ID, "running")
    first.close()

    reopened = SessionStore(config.db_path)
    assert reopened.get_session(SESSION_ID)["runtime"] == "agent"
    service = SessionRunnerService(reopened, config, llm=FakeLLM([AIMessage(content="ok")]))
    decider = scripted_decider([ModelDecision(thought="итог", final="готово")])
    service._build_decider = lambda session_id, task, tools: decider  # type: ignore[method-assign]

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the graph must not take a resumed agent session")

    monkeypatch.setattr(service, "_load_context", boom)
    try:
        service._execute_inner(SESSION_ID, "resume")
        # The loop ran to its own final answer; the graph would have failed here.
        session = reopened.get_session(SESSION_ID)
        assert session is not None and session["status"] == "done"
    finally:
        service.shutdown()
        reopened.close()


def test_the_api_records_the_runtime_at_creation_and_enqueue(tmp_path: Path) -> None:
    """The creator writes the marker; a later chain submission corrects it."""
    from fastapi.testclient import TestClient

    from loom.server.api import create_app

    registry = write_registry(tmp_path / "pipelines")
    config = agent_config(tmp_path, registry)
    app = create_app(config)
    client = TestClient(app)
    try:
        created = client.post(
            "/sessions",
            json={"task_text": "посчитай QC", "agent_mode": "auto"},
        )
        assert created.status_code == 201, created.text
        session_id = created.json()["session_id"]
        assert app.state.store.get_session(session_id)["runtime"] == "agent"

        gated = client.post(
            "/sessions",
            json={"task_text": "посчитай QC", "agent_mode": "explore"},
        )
        assert gated.status_code == 201, gated.text
        # Explore is an agent mode: research first, compute behind approval.
        assert app.state.store.get_session(gated.json()["session_id"])["runtime"] == "agent"

        # A manifest that names a chain is planned execution, not the loop: the
        # enqueue path corrects the marker written at creation.
        submitted = client.post(
            f"/sessions/{session_id}/task",
            json={"analysis_yaml": CHAIN_MANIFEST},
        )
        assert submitted.status_code == 200, submitted.text
        assert app.state.store.get_session(session_id)["runtime"] == "graph"
    finally:
        app.state.service.shutdown()
        app.state.store.close()


# --- a legacy transcript still renders after the tools were removed ----------


def test_a_legacy_wait_run_and_read_logs_transcript_still_renders(tmp_path: Path) -> None:
    """Old decision rows and events survive: the UI/transcript path has no filter."""
    from fastapi.testclient import TestClient

    from loom.server.api import create_app

    registry = write_registry(tmp_path / "pipelines")
    config = agent_config(tmp_path, registry)
    store = SessionStore(config.db_path)
    session_id = "sess-legacy-transcript"
    store.create_session(session_id, source="interactive", runtime="agent")
    legacy = [
        ("run_pipeline", "run-42"),
        ("wait_run", "run-42"),
        ("read_logs", "run-42"),
    ]
    for tool, run_id in legacy:
        store.record_decision(
            session_id,
            kind="tool_call",
            tool=tool,
            action=tool,
            outcome="ok",
            rationale=f"{tool} {run_id}",
        )
        store.append_event(  # the same payload the live chain rendered
            session_id,
            "agent_step",
            json.dumps({"node": tool, "tool": tool, "outcome": "ok", "run_id": run_id}),
        )
    app = create_app(config)
    try:
        response = TestClient(app).get(f"/sessions/{session_id}/observations")
        assert response.status_code == 200
        tools = [row["tool"] for row in response.json()["decisions"]]
        assert tools == ["run_pipeline", "wait_run", "read_logs"]
        events = [
            json.loads(event["payload"])
            for event in store.get_events(session_id)
            if event["kind"] == "agent_step"
        ]
        assert [event["tool"] for event in events] == ["run_pipeline", "wait_run", "read_logs"]
        assert all(event["run_id"] == "run-42" for event in events)
    finally:
        app.state.service.shutdown()
        app.state.store.close()
        store.close()


def test_agent_progress_counts_a_skipped_step_as_completed(tmp_path: Path) -> None:
    """The bar reaches 100 even when a failed producer skips its dependent."""
    from loom.agent.loop import ModelDecision

    proposal = {
        "goal": "QC then quantify",
        "steps": [
            {"id": "a", "pipeline": "step-a"},
            {"id": "b", "pipeline": "step-b", "needs": ["a"]},
        ],
    }
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner(fail=frozenset({"step-a"}))
    _config, store, service = agent_session(tmp_path, registry, runner)
    decider = scripted_decider(
        [
            ModelDecision(thought="QC", tool="run_plan", arguments={"proposal": proposal}),
            ModelDecision(thought="итог", final="QC не прошёл"),
        ]
    )
    service._build_decider = lambda session_id, task, tools: decider  # type: ignore[method-assign]
    try:
        service._execute_inner(SESSION_ID, "start")
    finally:
        service.shutdown()

    payloads = [
        json.loads(event["payload"])
        for event in store.get_events(SESSION_ID)
        if event["kind"] == "pipeline_progress"
    ]
    assert payloads == [
        {"step": "a", "status": "failed", "completed_steps": 1, "total_steps": 2, "percent": 50},
        {"step": "b", "status": "skipped", "completed_steps": 2, "total_steps": 2, "percent": 100},
    ]


def test_an_agent_repair_reaches_the_session_as_an_event(tmp_path: Path) -> None:
    """A matched failure is repaired by a revision the session hears about."""
    from loom.agent.loop import ModelDecision

    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner(fail=frozenset({"step-a"}), fail_times=1, oom=True)
    _config, store, service = agent_session(tmp_path, registry, runner)
    decider = scripted_decider(
        [
            ModelDecision(
                thought="QC",
                tool="run_plan",
                arguments={"proposal": AGENT_PROPOSAL},
            ),
            ModelDecision(thought="итог", final="QC готов"),
        ]
    )
    service._build_decider = lambda session_id, task, tools: decider  # type: ignore[method-assign]
    try:
        service._execute_inner(SESSION_ID, "start")
    finally:
        service.shutdown()

    assert [call["kind"] for call in runner.calls] == ["pipeline", "repair"]
    records = [
        json.loads(event["payload"])
        for event in store.get_events(SESSION_ID)
        if event["kind"] == "intervention"
    ]
    assert len(records) == 1
    assert records[0]["strategy"] == "oom"
    assert records[0]["after"]["kind"] == "repair"
    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "done"


def test_an_agent_session_whose_plan_failed_is_not_done(tmp_path: Path) -> None:
    """A failed analysis is a failed session, exactly like the graph path.

    The graph fails a session whose run_result exit code is not 0 before its
    done gate; the agent path must agree. A terminal-but-unverified FAILED
    record is not a success, whatever the model writes in its final answer.
    """
    from loom.agent.loop import ModelDecision

    registry = write_registry(tmp_path / "pipelines")
    _config, store, service = agent_session(
        tmp_path, registry, StepRunner(fail=frozenset({"step-a"}))
    )
    decider = scripted_decider(
        [
            ModelDecision(
                thought="QC",
                tool="run_plan",
                arguments={"proposal": AGENT_PROPOSAL},
            ),
            ModelDecision(thought="итог", final="QC готов"),
        ]
    )
    service._build_decider = lambda session_id, task, tools: decider  # type: ignore[method-assign]
    try:
        service._execute_inner(SESSION_ID, "start")
    finally:
        service.shutdown()

    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "failed"
    kinds = [event["kind"] for event in store.get_events(SESSION_ID)]
    assert "done" not in kinds
    errors = [
        json.loads(event["payload"])
        for event in store.get_events(SESSION_ID)
        if event["kind"] == "error"
    ]
    assert errors and errors[-1]["code"] == "plan_failed"
    # The ledger still holds the evidence: the run is a terminal failure.
    ledger = RunLedger(store, owner_instance_id="test", boot_id="test")
    records = ledger.runs_for_session(SESSION_ID)
    assert len(records) == 1
    assert records[0].state is RunState.FAILED


def test_an_agent_session_with_an_unrepaired_root_failure_is_not_done(tmp_path: Path) -> None:
    """A repair revision must not hide a still-failed root step.

    Step a fails with an unrecognised error (never repaired), step b fails once
    with an OOM (repaired in revision 2). The merged root projection is FAILED,
    so the session is failed even though the ACTIVE plan is the repair.
    """
    from loom.agent.loop import ModelDecision

    proposal = {
        "goal": "two steps",
        "steps": [
            {"id": "a", "pipeline": "step-a"},
            {"id": "b", "pipeline": "step-b"},
        ],
    }
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner(
        fail=frozenset({"step-a", "step-b"}),
        fail_times=1,
        oom_pipelines=frozenset({"step-b"}),
    )
    _config, store, service = agent_session(tmp_path, registry, runner)
    decider = scripted_decider(
        [
            ModelDecision(thought="два шага", tool="run_plan", arguments={"proposal": proposal}),
            ModelDecision(thought="итог", final="готово"),
        ]
    )
    service._build_decider = lambda session_id, task, tools: decider  # type: ignore[method-assign]
    try:
        service._execute_inner(SESSION_ID, "start")
    finally:
        service.shutdown()

    # The repair really ran: b has a second, successful record.
    ledger = RunLedger(store, owner_instance_id="test", boot_id="test")
    records = ledger.runs_for_session(SESSION_ID)
    assert [(record.step_id, record.revision) for record in records].count(("b", 2)) == 1
    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "failed"
    kinds = [event["kind"] for event in store.get_events(SESSION_ID)]
    assert "done" not in kinds
    errors = [
        json.loads(event["payload"])
        for event in store.get_events(SESSION_ID)
        if event["kind"] == "error"
    ]
    assert errors and errors[-1]["code"] == "plan_failed"


def test_an_agent_session_with_a_later_recordless_failure_is_not_done(tmp_path: Path) -> None:
    """A later run_plan that leaves no record must not erase an earlier failure.

    The second proposal carries an input that exists at compile time but not at
    execution time, so the executor fails the step before the write-ahead
    record (invalid_inputs). The earlier failed plan is still the outcome.
    """
    from loom.agent.loop import ModelDecision

    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner(fail=frozenset({"step-a"}))
    _config, store, service = agent_session(tmp_path, registry, runner)
    missing = tmp_path / "data" / "missing.fastq"
    second = {
        "goal": "again",
        "steps": [
            {"id": "a", "pipeline": "step-a", "inputs": {"in": str(missing)}},
        ],
    }
    decider = scripted_decider(
        [
            ModelDecision(thought="QC", tool="run_plan", arguments={"proposal": AGENT_PROPOSAL}),
            ModelDecision(thought="ещё раз", tool="run_plan", arguments={"proposal": second}),
            ModelDecision(thought="итог", final="готово"),
        ]
    )
    service._build_decider = lambda session_id, task, tools: decider  # type: ignore[method-assign]
    try:
        service._execute_inner(SESSION_ID, "start")
    finally:
        service.shutdown()

    # The second plan left no record; the first failed plan still decides.
    ledger = RunLedger(store, owner_instance_id="test", boot_id="test")
    records = ledger.runs_for_session(SESSION_ID)
    assert len(records) == 1 and records[0].state is RunState.FAILED
    session = store.get_session(SESSION_ID)
    assert session is not None and session["status"] == "failed"
    assert "done" not in [event["kind"] for event in store.get_events(SESSION_ID)]


def test_a_refused_later_execution_keeps_the_last_projected_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An execution that raises before any record must not erase the evidence."""
    registry = write_registry(tmp_path / "pipelines")
    service = make_service(tmp_path, registry, StepRunner(fail=frozenset({"step-a"})))
    plan = service.compile_single("step-a")
    service.save(plan)
    first, _ = service.execute_with_repairs(plan)
    assert first.status is PlanStatus.FAILED

    stale = service.compile_single("step-a")
    service.save(stale)

    def refuse(*args: object, **kwargs: object) -> object:
        # The stored revision no longer re-validates (a drifted registry, a
        # changed manifest): execute refuses before any write-ahead record.
        raise ValueError("pipeline content hash does not match the registry manifest")

    monkeypatch.setattr(service, "execute", refuse)
    with pytest.raises(ValueError, match="content hash"):
        service.execute_with_repairs(stale)

    assert service.last_run == first


# --- the lineage root across a resumed service (Task 7 fix round 1) ----------


def resumed_service(tmp_path: Path, registry: RegistryIndex, runner: Any) -> PlanService:
    """A second PlanService on the same database: the state a resume starts from."""
    return PlanService(
        SessionStore(str(tmp_path / "loom.db")),
        registry,
        session_id=SESSION_ID,
        workspace=tmp_path / "data",
        read_roots=(tmp_path / "data", registry.path),
        limits=PlanLimits(max_parallel=2, memory_budget_gb=64.0),
        step_runner=runner,
        base_work_dir=tmp_path / "work",
        owner_instance_id="owner-resume",
        boot_id="boot-resume",
    )


def test_a_resumed_service_projects_the_ledger_without_a_persisted_root(
    tmp_path: Path,
) -> None:
    """A service that executed nothing here still reports the session outcome."""
    registry = write_registry(tmp_path / "pipelines")
    first = make_service(tmp_path, registry, StepRunner())
    plan = first.compile_single("step-a")
    first.save(plan)
    first.execute_with_repairs(plan)
    assert first.root_reference == (plan.plan_id, plan.revision)

    resumed = resumed_service(tmp_path, registry, StepRunner())
    outcome = resumed.session_outcome()

    assert outcome is not None
    assert outcome.status is PlanStatus.SUCCEEDED
    assert outcome.plan_id == plan.plan_id
    assert resumed.root_reference is None


def test_a_resumed_service_projects_a_repair_from_its_root(tmp_path: Path) -> None:
    """The active plan is the repair (another plan_id): its root is found anyway."""
    registry = write_registry(tmp_path / "pipelines")
    first = make_service(
        tmp_path, registry, StepRunner(fail=frozenset({"step-a"}), fail_times=1, oom=True)
    )
    plan = first.compile_single("step-a")
    first.save(plan)
    first.execute_with_repairs(plan)
    active = first.active()
    assert active is not None and active.created_by == "repair"
    assert active.plan_id != plan.plan_id

    resumed = resumed_service(tmp_path, registry, StepRunner())
    outcome = resumed.session_outcome()

    assert outcome is not None
    assert outcome.status is PlanStatus.SUCCEEDED
    assert outcome.plan_id == plan.plan_id
    assert [step.status for step in outcome.steps] == [StepStatus.SUCCEEDED]
