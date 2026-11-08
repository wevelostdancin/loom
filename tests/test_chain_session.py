"""Planned execution: a chain named by the manifest runs inside a session (S6a).

The manifest names the chain explicitly (``chain: <id>``): with two chains of
the same data kind there is no honest automatic choice, so the id is the
operator's decision (docs/superpowers/specs/2026-11-04-planned-execution-design.md).
These tests pin the deterministic driver's execution contract, the progress
percent, the per-step provenance and the failure semantics.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from loom.app.plan_driver import Gates, PlanDriver
from loom.chains.registry import load_chain_by_id
from loom.core.config import LoomConfig, NextflowConfig
from loom.execution.executor import StepExecution
from loom.execution.models import PlanLimits, RunState
from loom.execution.service import PlanService
from loom.provenance.artifacts import LocalStore
from loom.provenance.finalize import finalize_provenance
from loom.provenance.report import render_interpretation_report
from loom.queue.worker import run_once
from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec
from loom.server.api import create_app
from loom.server.events import EventBus
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore
from tests.conftest import FakeLLM

#: One parseable Nextflow trace row — the process name is filled per step.
TRACE = (
    "task_id\thash\tprocess\ttag\tstatus\t%cpu\tpeak_rss\ttime\n"
    "1\t0x1\t{process}\t-\tCOMPLETED\t100.0%\t16 MB\t1s\n"
)

PIPELINE_TEMPLATE = """\
schema_version: 1
name: {name}
version: 1.0.0
description: {name} step of the demo chain
analysis_type: preprocessing
organism_scope: []
input_types: [fastq]
reference_required: false
tier: optional
nextflow:
  pipeline: demo/steps
  revision: "demo-v1"
parameters: []
thresholds: {{}}
expected_outputs:
  - name: out
    path: results/{name}.txt
    format: txt
"""

CHAIN_MANIFEST = """\
schema_version: 1
session: sess-chain
chain: demo
inputs: {}
follow_up: null
"""

ANALYSIS = AnalysisSpec.model_validate(yaml.safe_load(CHAIN_MANIFEST))


def write_registry(root: Path, *, steps: list[dict] | None = None) -> RegistryIndex:
    """A two-step registry: ``step-a`` then ``step-b``, plus the demo chain."""
    for name in ("step-a", "step-b"):
        directory = root / name
        directory.mkdir(parents=True)
        (directory / "pipeline.yaml").write_text(
            PIPELINE_TEMPLATE.format(name=name), encoding="utf-8"
        )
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


class ChainRunner:
    """Fake StepRunner: writes each step's declared outputs and one trace row."""

    def __init__(self, *, fail: frozenset[str] = frozenset()) -> None:
        self.calls: list[dict] = []
        self.fail = fail

    def run(self, step, inputs, token, *, run_id: str, work_dir: Path) -> StepExecution:
        directory = Path(work_dir)
        directory.mkdir(parents=True, exist_ok=True)
        self.calls.append(
            {
                "pipeline": step.pipeline,
                "run_id": run_id,
                "work_dir": str(directory),
                "inputs": dict(inputs),
                "params": dict(step.params),
            }
        )
        (directory / "trace.txt").write_text(
            TRACE.format(process=step.pipeline.upper()), encoding="utf-8"
        )
        for expected in step.outputs:
            target = directory / expected.glob.replace("*", "out")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("output\n", encoding="utf-8")
        if step.pipeline in self.fail:
            return StepExecution(
                state=RunState.FAILED,
                exit_code=1,
                work_dir=directory,
                error_code="runner_failed",
                error="the pipeline failed",
            )
        return StepExecution(state=RunState.SUCCEEDED, exit_code=0, work_dir=directory, pid=4242)


#: Run id of the manual run_result fixture (finalize aggregation test).
RUN_ID = "sess-chain-1-20260101T000000-deadbeef"


def make_plan_service(registry: RegistryIndex, runner: ChainRunner, tmp_path: Path) -> PlanService:
    """The session PlanService the driver executes through."""
    config = NextflowConfig(work_dir=str(tmp_path / "work"), max_concurrent_runs=2)
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("sess-chain-1", source="interactive")
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    return PlanService(
        store,
        registry,
        session_id="sess-chain-1",
        workspace=data,
        read_roots=(data, registry.path),
        limits=PlanLimits(max_parallel=2, memory_budget_gb=64.0),
        step_runner=runner,
        base_work_dir=config.work_dir,
        owner_instance_id="owner-chain-test",
        boot_id="boot-chain-test",
    )


def make_driver(
    registry: RegistryIndex,
    runner: ChainRunner,
    tmp_path: Path,
    *,
    progress: list[dict] | None = None,
    gates: Gates | None = None,
    analysis: AnalysisSpec = ANALYSIS,
    state: dict | None = None,
    plan_service: PlanService | None = None,
    plans: list | None = None,
) -> PlanDriver:
    chain = load_chain_by_id(registry.path, "demo")
    if gates is None:
        gates = Gates(
            approve_plan=analysis.hitl.approve_plan,
            approve_params=analysis.hitl.approve_params,
            approve_conclusion=analysis.hitl.approve_conclusion,
        )
    return PlanDriver(
        session_id="sess-chain-1",
        analysis=analysis,
        pipeline=registry.require_runnable(chain.steps[0].pipeline),
        reference=None,
        registry=registry,
        chain=chain,
        nextflow_config=NextflowConfig(work_dir=str(tmp_path / "work"), max_concurrent_runs=2),
        plan_service=plan_service or make_plan_service(registry, runner, tmp_path),
        gates=gates,
        data_dir=str(tmp_path / "data"),
        state=state,
        on_progress=(progress.append if progress is not None else None),
        on_plan_saved=(plans.append if plans is not None else None),
    )


def drive(driver: PlanDriver, **kwargs) -> dict:
    """Run to completion, approving every gate the manifest asks for."""
    outcome = driver.run(**kwargs)
    while outcome.pending is not None:
        outcome = driver.run(approved_type=str(outcome.pending["type"]))
    assert outcome.finished
    return outcome.values


def test_a_two_step_chain_reports_fifty_then_hundred_percent(tmp_path: Path) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = ChainRunner()
    progress: list[dict] = []
    driver = make_driver(registry, runner, tmp_path, progress=progress)

    values = drive(driver)

    run_result = values["run_result"]
    assert run_result["exit_code"] == 0
    assert run_result["chain"] == "demo"
    assert [step["id"] for step in run_result["steps"]] == ["a", "b"]
    assert [step["status"] for step in run_result["steps"]] == ["ok", "ok"]
    assert all(step["exit_code"] == 0 for step in run_result["steps"])
    assert [call["pipeline"] for call in runner.calls] == ["step-a", "step-b"]
    # Each step is its own write-ahead run in its own attempt directory, and
    # the run ids are the ones the ledger assigned (the projection reports them).
    assert [call["run_id"] for call in runner.calls] == [
        step["run_id"] for step in run_result["steps"]
    ]
    assert [Path(call["work_dir"]).parent.name for call in runner.calls] == ["a", "b"]
    assert all(Path(call["work_dir"]).name == "attempt-1" for call in runner.calls)
    # The second step consumed the first step's resolved expected output.
    assert runner.calls[1]["inputs"]["in"] == str(
        Path(runner.calls[0]["work_dir"]) / "results" / "step-a.txt"
    )
    # Percent = finished steps / total steps: 1/2 then 2/2.
    assert [payload["percent"] for payload in progress] == [50, 100]
    assert progress[0] == {
        "step": "a",
        "status": "ok",
        "completed_steps": 1,
        "total_steps": 2,
        "percent": 50,
    }
    assert progress[1]["step"] == "b"
    # The report names the chain steps the driver ran.
    assert "## Chain steps" in values["report"]
    assert "`a`" in values["report"] and "`b`" in values["report"]


def test_a_required_step_failure_skips_dependents_and_fails_the_run(tmp_path: Path) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = ChainRunner(fail=frozenset({"step-a"}))
    progress: list[dict] = []
    driver = make_driver(registry, runner, tmp_path, progress=progress)

    values = drive(driver)

    run_result = values["run_result"]
    assert run_result["exit_code"] == 1
    assert [(step["id"], step["status"]) for step in run_result["steps"]] == [
        ("a", "failed"),
        ("b", "skipped"),
    ]
    # The dependent step never ran; a skipped step still counts as progress.
    assert [call["pipeline"] for call in runner.calls] == ["step-a"]
    assert [payload["percent"] for payload in progress] == [50, 100]
    assert progress[-1]["status"] == "skipped"


def test_an_optional_step_failure_keeps_the_chain_going(tmp_path: Path) -> None:
    registry = write_registry(
        tmp_path / "pipelines",
        steps=[
            {"id": "a", "pipeline": "step-a", "optional": True},
            {"id": "b", "pipeline": "step-b"},
        ],
    )
    runner = ChainRunner(fail=frozenset({"step-a"}))
    driver = make_driver(registry, runner, tmp_path)

    values = drive(driver)

    assert values["run_result"]["exit_code"] == 0
    assert [(step["id"], step["status"]) for step in values["run_result"]["steps"]] == [
        ("a", "failed"),
        ("b", "ok"),
    ]
    # a and b are independent here, and the PlanExecutor starts independent
    # steps concurrently (docs/agent-auto.md §3.5): only "both ran" is contracted.
    assert sorted(call["pipeline"] for call in runner.calls) == ["step-a", "step-b"]


def test_re_entry_reuses_the_finished_steps_instead_of_relaunching(tmp_path: Path) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = ChainRunner()
    driver = make_driver(registry, runner, tmp_path)

    values = drive(driver)
    # A restart resumes from the run phase: the stored revision is loaded and
    # its succeeded RunRecords are reused (frozen output hashes match), so no
    # second launch happens and no second plan is compiled.
    resumed = dict(values)
    resumed["phase"] = "run"
    second = drive(
        make_driver(
            registry,
            runner,
            tmp_path,
            state=resumed,
            plan_service=driver._service,
        )
    )

    assert [call["pipeline"] for call in runner.calls] == ["step-a", "step-b"]
    assert second["run_result"]["steps"] == values["run_result"]["steps"]


def test_the_params_gate_pauses_before_the_plan_is_compiled(tmp_path: Path) -> None:
    """The manifest's params approval is a driver pause, not a graph node."""
    from loom.registry.loader import HitlSpec

    registry = write_registry(tmp_path / "pipelines")
    runner = ChainRunner()
    gated = ANALYSIS.model_copy(update={"hitl": HitlSpec(approve_params=True)})
    driver = make_driver(registry, runner, tmp_path, analysis=gated)

    first = driver.run()

    assert first.pending is not None
    assert first.pending["type"] == "params"
    assert first.pending["content"]["params"] == {}
    assert first.values.get("active_plan") is None  # nothing compiled yet
    assert runner.calls == []

    second = driver.run(approved_type="params")

    assert second.finished
    assert [call["pipeline"] for call in runner.calls] == ["step-a", "step-b"]


def test_the_conclusion_gate_pauses_after_the_report_is_rendered(tmp_path: Path) -> None:
    from loom.registry.loader import HitlSpec

    registry = write_registry(tmp_path / "pipelines")
    runner = ChainRunner()
    gated = ANALYSIS.model_copy(update={"hitl": HitlSpec(approve_conclusion=True)})
    driver = make_driver(registry, runner, tmp_path, analysis=gated)

    first = driver.run()

    assert first.pending is not None
    assert first.pending["type"] == "conclusion"
    assert "## Chain steps" in first.pending["content"]["report"]
    assert first.finished is False

    second = driver.run(approved_type="conclusion")

    assert second.finished
    assert second.values["report"] == first.pending["content"]["report"]


def test_finalize_aggregates_every_step_trace_into_one_crate(tmp_path: Path) -> None:
    registry = write_registry(tmp_path / "pipelines")
    pipeline = registry.require_runnable("step-a")
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        registry_path=str(registry.path),
        artifact_root=str(tmp_path / "runs"),
    )
    store = SessionStore(config.db_path)
    session_id = "sess-chain-provenance"
    store.create_session(session_id, source="interactive")
    work_dir = tmp_path / "work" / RUN_ID
    steps: list[dict] = []
    for step_id, process in (("a", "STEP-A"), ("b", "STEP-B")):
        directory = work_dir / step_id
        directory.mkdir(parents=True)
        (directory / "trace.txt").write_text(TRACE.format(process=process), encoding="utf-8")
        steps.append(
            {
                "id": step_id,
                "status": "ok",
                "run_id": f"{RUN_ID}-{step_id}",
                "work_dir": str(directory),
                "exit_code": 0,
            }
        )
    values = {
        "params": {"min_length": 50},
        "run_result": {
            "run_id": RUN_ID,
            "work_dir": str(work_dir),
            "exit_code": 0,
            "chain": "demo",
            "steps": steps,
        },
        "report": render_interpretation_report(
            {"verdict_hint": "ran", "key_findings": [], "caveats": []},
            pipeline="demo",
            run_id=RUN_ID,
            exit_code=0,
            resumed=False,
            steps=steps,
        ),
    }
    events = EventBus(store)

    finalize_provenance(
        store,
        events,
        config,
        session_id,
        values,
        (ANALYSIS, pipeline, registry),
    )

    artifacts = LocalStore(config.artifact_root)
    rows = store.get_artifacts(session_id)
    trace_keys = [row["minio_key"] for row in rows if row["kind"] == "trace"]
    assert len(trace_keys) == 2
    assert {Path(key).name for key in trace_keys} == {"trace-a.txt", "trace-b.txt"}
    report_key = next(row["minio_key"] for row in rows if row["kind"] == "report")
    report = artifacts.read_bytes(report_key).decode("utf-8")
    assert "## Chain steps" in report
    assert "`a`" in report and "`b`" in report
    assert str(work_dir / "b") in report
    crate_key = next(row["minio_key"] for row in rows if row["kind"] == "ro_crate")
    crate = json.loads(artifacts.read_bytes(crate_key))
    graph = {entity.get("@type"): [] for entity in crate["@graph"]}
    for entity in crate["@graph"]:
        graph.setdefault(entity.get("@type"), []).append(entity)
    # Every step's trace rows are actions in the one crate; every trace file is
    # part of it (the "hasPart" list points at the File entities).
    assert {action["name"] for action in graph["CreateAction"]} == {"STEP-A", "STEP-B"}
    # The step traces plus the stored agent-facts document (Task 9) are the
    # crate's files; the facts carry the session metadata even without a run.
    assert {item["name"] for item in graph["File"]} == {
        "trace-a.txt",
        "trace-b.txt",
        "agent-facts.json",
    }
    has_part = next(entity["hasPart"] for entity in crate["@graph"] if entity.get("@id") == "./")
    assert {item["@id"] for item in has_part} == {
        "data/trace-a.txt",
        "data/trace-b.txt",
        "data/agent-facts.json",
    }


def wait_for_status(
    store: SessionStore, session_id: str, statuses: set[str], timeout: float = 10.0
) -> str:
    deadline = time.time() + timeout
    status = ""
    while time.time() < deadline:
        status = store.get_session(session_id)["status"]
        if status in statuses:
            return status
        time.sleep(0.05)
    raise AssertionError(f"status did not reach {statuses}: last={status!r}")


def make_service(tmp_path: Path, *, fail: frozenset[str] = frozenset()):
    registry = write_registry(tmp_path / "pipelines")
    data = tmp_path / "data"
    data.mkdir()
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        registry_path=str(registry.path),
        artifact_root=str(tmp_path / "runs"),
        data_roots=[str(data)],
        nextflow=NextflowConfig(work_dir=str(tmp_path / "work")),
    )
    store = SessionStore(config.db_path)
    runner = ChainRunner(fail=fail)
    service = SessionRunnerService(
        store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>chain done</solution>")]),
        step_runner=runner,
    )
    return config, store, service, runner, data


def submit_chain_session(client: TestClient, data: Path) -> str:
    created = client.post(
        "/sessions",
        json={"analysis_yaml": CHAIN_MANIFEST, "data_dir": str(data)},
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id"]
    accepted = client.post(f"/sessions/{session_id}/task", json={"analysis_yaml": CHAIN_MANIFEST})
    assert accepted.status_code == 200, accepted.text
    return session_id


def test_an_api_session_runs_the_chain_its_manifest_names(tmp_path: Path) -> None:
    config, store, service, runner, data = make_service(tmp_path)
    client = TestClient(create_app(config, service=service))

    session_id = submit_chain_session(client, data)
    assert run_once(store, service, config) is True
    assert wait_for_status(store, session_id, {"done", "failed"}) == "done"

    percentages = [
        event.payload["percent"]
        for event in service.events.replay(session_id)
        if event.kind == "pipeline_progress" and "percent" in event.payload
    ]
    assert percentages == [50, 100]
    assert [call["pipeline"] for call in runner.calls] == ["step-a", "step-b"]

    report = client.get(f"/sessions/{session_id}/report")
    assert report.status_code == 200
    assert "## Chain steps" in report.text
    assert "`a`" in report.text and "`b`" in report.text
    assert "synthetic" not in report.text.lower()
    # The chain itself is a recorded fact the UI/explore report can read back.
    assert store.get_fact(session_id, "chain")["id"] == "demo"


def test_a_failed_required_step_writes_provenance_before_the_failed_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, store, service, runner, data = make_service(tmp_path, fail=frozenset({"step-a"}))
    client = TestClient(create_app(config, service=service))
    session_id = submit_chain_session(client, data)

    at_failure: dict[str, list[str]] = {}
    original = store.update_status

    def spy(target: str, status: str) -> None:
        if status == "failed":
            at_failure["kinds"] = [row["kind"] for row in store.get_artifacts(target)]
        original(target, status)

    monkeypatch.setattr(store, "update_status", spy)

    assert run_once(store, service, config) is True
    assert wait_for_status(store, session_id, {"done", "failed"}) == "failed"
    # The report (and the crate) existed when the terminal status was written,
    # mirroring _finish; the dependent step was skipped, not launched.
    assert "report" in at_failure["kinds"]
    assert "ro_crate" in at_failure["kinds"]
    assert [call["pipeline"] for call in runner.calls] == ["step-a"]
    assert client.get(f"/sessions/{session_id}/report").status_code == 200


def test_an_unknown_chain_is_a_clear_422(tmp_path: Path) -> None:
    config, _store, service, _runner, data = make_service(tmp_path)
    client = TestClient(create_app(config, service=service))
    manifest = CHAIN_MANIFEST.replace("chain: demo", "chain: ghost")

    response = client.post("/sessions", json={"analysis_yaml": manifest, "data_dir": str(data)})

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert "unknown chain 'ghost'" in detail
    assert "demo" in detail  # the message names the chains that do exist


def test_a_manifest_cannot_name_both_a_pipeline_and_a_chain(tmp_path: Path) -> None:
    config, _store, service, _runner, data = make_service(tmp_path)
    client = TestClient(create_app(config, service=service))
    manifest = CHAIN_MANIFEST.replace("chain: demo", "pipeline: step-a\nchain: demo")

    response = client.post("/sessions", json={"analysis_yaml": manifest, "data_dir": str(data)})

    assert response.status_code == 422
    assert "either 'pipeline' or 'chain'" in response.json()["detail"]


def test_the_deterministic_driver_announces_every_saved_plan(tmp_path: Path) -> None:
    """The macro plan must exist for reproduce sessions too, not only agent runs."""
    registry = write_registry(tmp_path / "pipelines")
    runner = ChainRunner()
    plans: list = []
    driver = make_driver(registry, runner, tmp_path, plans=plans)

    drive(driver)

    assert plans, "the driver must report the plan it saved"
    plan = plans[-1]
    assert plan.session_id == "sess-chain-1"
    assert [step.id for step in plan.steps] == ["a", "b"]
    assert [step.pipeline for step in plan.steps] == ["step-a", "step-b"]


def test_a_broken_plan_sink_does_not_stop_the_drive(tmp_path: Path) -> None:
    """An observer must never fail the run it observes."""
    registry = write_registry(tmp_path / "pipelines")
    runner = ChainRunner()
    driver = make_driver(registry, runner, tmp_path, plans=None)

    def explode(plan) -> None:
        raise RuntimeError("the journal is down")

    driver._on_plan_saved = explode

    values = drive(driver)

    assert values["run_result"]["exit_code"] == 0
    assert values["active_plan"]
