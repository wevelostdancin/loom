"""The session runs its plans through one executor (spec section 4).

Every analytical path compiles an ExecutionPlan, saves it through PlanStore and
executes it through the one PlanExecutor. These tests pin the session-level
contract around that executor: the agent's run_plan is a write-ahead RunRecord,
the done gate reads the ledger (not a transcript), a failed plan is repaired by
a new immutable revision, and the projected outcome survives a resumed service.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from langchain_core.messages import AIMessage

from loom.core.config import NextflowConfig
from loom.execution import (
    PlanLimits,
    PlanStatus,
    RunLedger,
    RunState,
    StepExecution,
    StepStatus,
    VerificationState,
)
from loom.execution.service import PlanService
from loom.provenance.finalize import ProvenanceResult
from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec
from loom.store import SessionStore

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


def chain_state(tmp_path: Path) -> dict:
    """A fresh session state: prepare_run fixes run_id/work_dir and the plans."""
    return {"messages": [], "params": {}, "error_count": 0}


def plans_in(store: SessionStore) -> int:
    with store.locked() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM plans").fetchone()
    return int(row["n"])


# --- the chain runs through the one executor -----------------------------------
# An unrecognised failure is not repaired: the run stays failed (legacy
# chain semantics; the single-pipeline manual-review gate is Task 6b).


# --- progress contract ---------------------------------------------------------


# --- resume never replans ------------------------------------------------------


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


# --- healing: a new immutable revision, never a mutation -----------------------


# --- regression: a repaired lineage must not look successful -------------------


# --- regression: the QC preflight revision stays executable -------------------


# --- regression: a repaired lineage resumes without a spurious failure --------


# --- regression: the intervention record is truthful -------------------------


# --- regression: a resumed lineage re-verifies what it trusts -----------------


# --- regression: a repair never satisfies a still-failed dependency ----------


# --- the session-level done gate reads the ledger (Task 6b) -------------------


def test_the_done_gate_refuses_done_while_a_run_awaits_a_human(tmp_path: Path) -> None:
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
    values = {
        "pipeline": "step-a",
        "run_result": {"run_id": "r1", "work_dir": str(tmp_path), "exit_code": 0},
    }
    service._finish(
        session_id,
        values,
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
        {"run_result": {"run_id": "r2", "exit_code": 0}},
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
    # The trace poller races the step callback; make it win so the filter below
    # is exercised, not left to the scheduler.
    service._trace_interval_s = 0.01
    try:
        service._execute_inner(SESSION_ID, "start")
    finally:
        service.shutdown()

    # The background trace poller may also publish a process-shaped
    # pipeline_progress row; the contract under test is the PlanRun step
    # payload the bar consumes.
    payloads = [
        json.loads(event["payload"])
        for event in store.get_events(SESSION_ID)
        if event["kind"] == "pipeline_progress"
    ]
    step_payloads = [payload for payload in payloads if "step" in payload]
    assert step_payloads == [
        {
            "step": "step-a",
            "status": "ok",
            "completed_steps": 1,
            "total_steps": 1,
            "percent": 100,
        }
    ]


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
    # The trace poller races the step callback; make it win so the filter below
    # is exercised, not left to the scheduler.
    service._trace_interval_s = 0.01
    try:
        service._execute_inner(SESSION_ID, "start")
    finally:
        service.shutdown()

    payloads = [
        payload
        for payload in (
            json.loads(event["payload"])
            for event in store.get_events(SESSION_ID)
            if event["kind"] == "pipeline_progress"
        )
        if "step" in payload
    ]
    assert payloads == [
        {"step": "a", "status": "failed", "completed_steps": 1, "total_steps": 2, "percent": 50},
        {"step": "b", "status": "skipped", "completed_steps": 2, "total_steps": 2, "percent": 100},
    ]


@pytest.mark.slow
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


@pytest.mark.slow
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
