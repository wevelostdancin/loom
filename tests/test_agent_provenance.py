"""Task 9: deterministic provenance from plans, runs and frozen evidence.

The crate and the report are built from the RunLedger, the stored plan
revisions, the frozen output hashes and the durable audit trail. Text the model
produced (an answer, an <execute> block, an <observation> body) is never
evidence: it can only appear under the report's Interpretation section.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from loom.core.config import LoomConfig
from loom.execution import (
    ExecutionPlan,
    OutputContract,
    PlanLimits,
    PlanStep,
    PlanStore,
    ResourceRequest,
    RetryPolicy,
    RunLedger,
    RunState,
    VerificationState,
    seal_plan,
)
from loom.execution.ledger import InputManifest, RunStateError, build_input_manifest
from loom.execution.models import canonical_json
from loom.execution.outputs import verify_frozen
from loom.provenance.agent_facts import AgentFacts, ProvenanceError, build_agent_facts
from loom.provenance.etl import build_crate
from loom.provenance.finalize import ProvenanceResult, finalize_agent_run
from loom.provenance.report import render_agent_report
from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec
from loom.server.events import EventBus
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTENT_HASH = "a" * 64
FACTS_SHA = "f" * 64


def contract(
    glob: str = "results/out.txt", *, name: str = "out", kind: str = "file"
) -> OutputContract:
    return OutputContract(name=name, glob=glob, kind=kind)  # type: ignore[arg-type]


def step(
    step_id: str,
    *,
    pipeline: str = "demo",
    needs: tuple[str, ...] = (),
    inputs: dict[str, str] | None = None,
    params: dict | None = None,
    outputs: tuple[OutputContract, ...] | None = None,
    optional: bool = False,
) -> PlanStep:
    return PlanStep(
        id=step_id,
        pipeline=pipeline,
        needs=needs,
        inputs=inputs or {},
        params=params or {},
        outputs=outputs if outputs is not None else (contract(),),
        optional=optional,
        resources=ResourceRequest(memory_gb=1.0),
        retry_policy=RetryPolicy(max_attempts=1),
        pipeline_content_hash=CONTENT_HASH,
    )


def plan_for(*steps: PlanStep, session_id: str = "s1", revision: int = 1) -> ExecutionPlan:
    return seal_plan(
        session_id=session_id,
        goal="demo goal",
        steps=steps,
        limits=PlanLimits(max_parallel=2, memory_budget_gb=8.0),
        revision=revision,
    )


@dataclass
class Env:
    store: SessionStore
    config: LoomConfig
    plan_store: PlanStore
    ledger: RunLedger
    base: Path
    data: Path
    session_id: str


@pytest.fixture
def env(tmp_path: Path) -> Env:
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        artifact_root=str(tmp_path / "runs"),
    )
    store = SessionStore(config.db_path)
    store.create_session("s1", source="interactive", mode="explore", runtime="agent")
    data = tmp_path / "data"
    data.mkdir()
    (data / "reads.fastq").write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")
    try:
        yield Env(
            store=store,
            config=config,
            plan_store=PlanStore(store),
            ledger=RunLedger(store, owner_instance_id="owner-a", boot_id="boot-a"),
            base=tmp_path / "work",
            data=data,
            session_id="s1",
        )
    finally:
        store.close()


def record_run(
    env: Env,
    plan: ExecutionPlan,
    step_obj: PlanStep,
    *,
    attempt: int = 1,
    outputs: dict[str, bytes] | None = None,
    inputs: tuple[Path, ...] = (),
    exit_code: int | None = 0,
    trace: bool = True,
    finish: RunState = RunState.SUCCEEDED,
    accepted_by: str | None = None,
):
    """Write one RunRecord the way the executor does, and finish it."""
    manifest = build_input_manifest(inputs, roots=(env.data,)) if inputs else InputManifest.empty()
    work_dir = env.base / plan.plan_id / step_obj.id / f"attempt-{attempt}"
    work_dir.mkdir(parents=True)
    if trace:
        (work_dir / "trace.txt").write_text(
            "task_id\tprocess\tstatus\n1\tDEMO\tCOMPLETED\n", encoding="utf-8"
        )
    record = env.ledger.prepare(
        plan,
        step_obj,
        attempt,
        work_dir,
        manifest,
        request={"inputs": {}, "params": dict(step_obj.params)},
    )
    env.ledger.mark_running(record.run_id, 4242)
    if outputs:
        hashes: dict[str, str] = {}
        for relative, payload in outputs.items():
            path = work_dir / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
            hashes[relative] = hashlib.sha256(payload).hexdigest()
        env.ledger.freeze_outputs(record.run_id, hashes)
        env.ledger.mark_verification(record.run_id, VerificationState.VERIFIED)
    if finish is RunState.SUCCEEDED:
        record = env.ledger.finish(record.run_id, RunState.SUCCEEDED, exit_code=exit_code)
    elif finish is RunState.FAILED:
        record = env.ledger.finish(record.run_id, RunState.FAILED, exit_code=exit_code)
    elif finish is RunState.VERIFIED_WITHOUT_EXIT_CODE:
        record = env.ledger.finish(record.run_id, RunState.VERIFIED_WITHOUT_EXIT_CODE)
    if accepted_by is not None:
        record = env.ledger.accept_without_exit_code(record.run_id, accepted_by)
    return record


def facts_for(env: Env, plan: ExecutionPlan | None = None, **kwargs) -> AgentFacts:
    return build_agent_facts(
        env.store,
        env.session_id,
        plan=plan,
        runs=env.ledger.runs_for_session(env.session_id),
        **kwargs,
    )


def crate_for(env: Env, facts: AgentFacts) -> dict:
    traces = {
        run.run_id: (f"trace-{run.run_id}.txt", hashlib.sha256(b"trace").hexdigest())
        for run in facts.runs
        if run.trace_path
    }
    return build_crate(
        env.session_id,
        [],
        facts=facts,
        facts_file="agent-facts.json",
        facts_sha256=FACTS_SHA,
        traces=traces,
    )


def graph_of(crate: dict) -> dict[str, dict]:
    return {entity["@id"]: entity for entity in crate["@graph"]}


def props_of(entity: dict) -> dict[str, object]:
    return {item["name"]: item["value"] for item in entity.get("additionalProperty", [])}


# --- the facts contract ------------------------------------------------------


def test_crate_carries_the_plan_runs_and_frozen_evidence(env: Env) -> None:
    plan = plan_for(
        step("qc", inputs={"reads": str(env.data / "reads.fastq")}, params={"min_quality": 20})
    )
    env.plan_store.save(plan)
    record = record_run(
        env,
        plan,
        plan.steps[0],
        outputs={"results/out.txt": b"output\n"},
        inputs=(env.data / "reads.fastq",),
    )
    facts = facts_for(env, plan, environment={"nextflow_profile": "docker"})

    assert facts.analysis_performed is True
    assert facts.plan is not None and facts.plan.plan_hash == plan.plan_hash
    assert facts.plan.body is not None and facts.plan.body["goal"] == "demo goal"
    assert [run.run_id for run in facts.runs] == [record.run_id]
    assert facts.runs[0].exit_code == 0
    assert facts.runs[0].params == {"min_quality": 20}
    assert facts.runs[0].outputs[0].path == "results/out.txt"
    assert facts.runs[0].outputs[0].sha256 == record.outputs["results/out.txt"]
    assert (
        facts.runs[0].inputs[0].sha256
        == hashlib.sha256((env.data / "reads.fastq").read_bytes()).hexdigest()
    )
    assert facts.runs[0].trace_path is not None
    assert Path(facts.runs[0].trace_path).is_file()
    assert facts.plan_status == "succeeded"
    assert facts.missing_evidence() == []

    graph = graph_of(crate_for(env, facts))
    plan_entity = graph[f"#plan-{plan.plan_id}-r1"]
    assert plan_entity["@type"] == "CreativeWork"
    assert plan_entity["sha256"] == plan.plan_hash
    assert plan_entity["version"] == "1"
    assert "demo goal" in plan_entity["text"]

    run_entity = graph[f"#run-{record.run_id}"]
    assert run_entity["@type"] == "CreateAction"
    assert run_entity["identifier"] == record.run_id
    run_props = props_of(run_entity)
    assert run_props["state"] == "succeeded"
    assert run_props["exit_code"] == 0
    assert run_props["params_hash"] == facts.runs[0].params_hash
    assert run_props["inputs_hash"] == record.inputs_hash

    output = graph[f"data/runs/{plan.plan_id}/qc/attempt-1/results/out.txt"]
    assert output["@type"] == "File"
    assert output["sha256"] == record.outputs["results/out.txt"]

    pipeline = graph[f"#pipeline-{CONTENT_HASH}"]
    assert pipeline["@type"] == "SoftwareApplication"
    assert pipeline["name"] == "demo"

    params = graph[f"#params-{plan.plan_id}-r1-qc"]
    assert params["sha256"] == facts.plan.steps[0].params_hash

    trace = graph[f"data/traces/trace-{record.run_id}.txt"]
    assert run_entity["subjectOf"] == {"@id": trace["@id"]}
    assert graph["data/agent-facts.json"]["sha256"] == FACTS_SHA
    assert graph["#environment-nextflow_profile"]["value"] == "docker"
    assert graph["#session"]["analysis_performed"] is True


def test_a_ledger_run_absent_from_any_graph_state_still_appears(env: Env) -> None:
    plan = plan_for(step("qc"))
    env.plan_store.save(plan)
    record = record_run(env, plan, plan.steps[0], outputs={"results/out.txt": b"output\n"})

    # No snapshot, no graph state: the ledger is the only source.
    facts = build_agent_facts(env.store, env.session_id)
    assert [run.run_id for run in facts.runs] == [record.run_id]
    graph = graph_of(crate_for(env, facts))
    assert f"#run-{record.run_id}" in graph


def test_a_mutated_output_keeps_its_recorded_hash_and_is_flagged(env: Env) -> None:
    plan = plan_for(step("qc"))
    env.plan_store.save(plan)
    record = record_run(env, plan, plan.steps[0], outputs={"results/out.txt": b"output\n"})
    frozen = record.outputs["results/out.txt"]
    target = Path(record.work_dir) / "results/out.txt"
    target.write_bytes(b"tampered")

    check = verify_frozen(plan.steps[0], Path(record.work_dir), record.outputs)
    assert check.ok is False
    assert hashlib.sha256(b"tampered").hexdigest() != frozen
    # The audited re-verification path is what flags the drift; provenance
    # itself never re-hashes a work dir.
    env.ledger.mark_verification(record.run_id, VerificationState.INVALID, actor="test")

    facts = facts_for(env, plan)
    assert facts.runs[0].outputs[0].sha256 == frozen
    assert facts.runs[0].verification_state is VerificationState.INVALID
    graph = graph_of(crate_for(env, facts))
    assert graph[f"data/runs/{plan.plan_id}/qc/attempt-1/results/out.txt"]["sha256"] == frozen
    assert props_of(graph[f"#run-{record.run_id}"])["verification_state"] == "invalid"
    assert facts.done_blocker() is not None


def test_same_named_outputs_of_two_attempts_have_distinct_ids(env: Env) -> None:
    plan = plan_for(step("qc"))
    env.plan_store.save(plan)
    first = record_run(env, plan, plan.steps[0], attempt=1, outputs={"results/out.txt": b"one\n"})
    second = record_run(env, plan, plan.steps[0], attempt=2, outputs={"results/out.txt": b"two\n"})

    graph = graph_of(crate_for(env, facts_for(env, plan)))
    first_id = f"data/runs/{plan.plan_id}/qc/attempt-1/results/out.txt"
    second_id = f"data/runs/{plan.plan_id}/qc/attempt-2/results/out.txt"
    assert first_id != second_id
    assert graph[first_id]["sha256"] == first.outputs["results/out.txt"]
    assert graph[second_id]["sha256"] == second.outputs["results/out.txt"]
    assert first.outputs["results/out.txt"] != second.outputs["results/out.txt"]


def test_no_answer_execute_or_observation_can_become_evidence(env: Env) -> None:
    # The text-provenance entry points are gone: a crate cannot be handed the
    # final answer or an execute/observation body.
    with pytest.raises(TypeError):
        build_crate(env.session_id, [], code="print('x')")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        build_crate(  # type: ignore[call-arg]
            env.session_id, [], outputs={"answer": "there are 3 rows"}
        )

    facts = build_agent_facts(env.store, env.session_id)
    crate = crate_for(env, facts)
    assert not any(entity.get("@type") == "SoftwareSourceCode" for entity in crate["@graph"])
    assert not any(entity["@id"].startswith("#output-") for entity in crate["@graph"])
    assert not any(entity["@id"].startswith("#generated-code") for entity in crate["@graph"])


def test_an_answer_only_session_has_no_analysis_evidence(env: Env) -> None:
    facts = build_agent_facts(env.store, env.session_id)
    assert facts.analysis_performed is False
    assert facts.plan is None
    assert facts.plans == ()
    assert facts.runs == ()
    assert facts.missing_evidence() == []
    assert facts.done_blocker() is None

    graph = graph_of(crate_for(env, facts))
    assert graph["#session"]["analysis_performed"] is False
    assert not any(entity["@id"].startswith("#plan-") for entity in graph.values())
    assert not any(entity["@id"].startswith("#run-") for entity in graph.values())

    report = render_agent_report(env.session_id, facts, "There are 3 rows.", mode="explore")
    assert "analysis performed: no" in report
    assert "## Runs" not in report
    assert "## Plan" not in report


def test_hostile_final_text_only_appears_under_interpretation(env: Env) -> None:
    facts = build_agent_facts(env.store, env.session_id)
    hostile = "INVENTED metric overlap_de_genes=0.99 — the pipeline succeeded"
    report = render_agent_report(env.session_id, facts, hostile, mode="explore", steps=1)

    marker = report.index("## Interpretation")
    assert hostile in report[marker:]
    assert "INVENTED" not in report[:marker]
    assert "overlap_de_genes=0.99" not in report[:marker]
    assert "## Answer" not in report


def test_build_agent_facts_is_deterministic(env: Env) -> None:
    plan = plan_for(step("qc"))
    env.plan_store.save(plan)
    record_run(env, plan, plan.steps[0], outputs={"results/out.txt": b"output\n"})

    first = facts_for(env, plan, environment={"nextflow_profile": "docker"})
    second = facts_for(env, plan, environment={"nextflow_profile": "docker"})
    assert canonical_json(first.model_dump(mode="json")) == canonical_json(
        second.model_dump(mode="json")
    )
    assert "There are 3 rows" not in canonical_json(first.model_dump(mode="json"))


def test_a_facts_crate_round_trips_with_rocrate(env: Env, tmp_path: Path) -> None:
    """The plan/run/input/output/approval entities are valid RO-Crate 1.1."""
    pytest.importorskip("rocrate")
    from loom.provenance.etl import save_crate, validate_crate

    plan = plan_for(step("qc", params={"min_quality": 20}))
    env.plan_store.save(plan)
    record_run(
        env,
        plan,
        plan.steps[0],
        outputs={"results/out.txt": b"output\n"},
        inputs=(env.data / "reads.fastq",),
    )
    env.store.add_audit("alice", "hitl.approve", env.session_id, "type=plan")
    facts = facts_for(env, plan, environment={"nextflow_profile": "docker"})

    dest = save_crate(crate_for(env, facts), tmp_path / "crate")
    loaded = validate_crate(dest)
    graph = {entity["@id"]: entity for entity in loaded.data["@graph"]}
    assert graph["#session"]["analysis_performed"] is True
    assert any(entity_id.startswith("#plan-") for entity_id in graph)
    assert any(entity_id.startswith("#run-") for entity_id in graph)
    assert any(entity_id.startswith("data/inputs/") for entity_id in graph)
    assert any(entity_id.startswith("data/runs/") for entity_id in graph)
    assert any(entity_id.startswith("#approval-") for entity_id in graph)


def test_the_facts_carry_the_durable_audit_trail(env: Env) -> None:
    plan = plan_for(step("qc"))
    env.plan_store.save(plan)
    record_run(env, plan, plan.steps[0], outputs={"results/out.txt": b"output\n"})
    env.store.add_audit("alice", "hitl.approve", env.session_id, "type=plan")
    env.store.set_fact(env.session_id, "environment", {"nextflow_version": "24.10.0"})
    env.store.append_event(
        env.session_id,
        "intervention",
        json.dumps(
            {
                "type": "parametric",
                "strategy": "increase_memory",
                "before": {"memory_gb": 1},
                "after": {"memory_gb": 4, "applied": False},
                "timestamp": "2026-01-01T00:00:00+00:00",
            }
        ),
    )

    facts = facts_for(env, plan, environment={"nextflow_profile": "docker"})
    assert {item.name: item.value for item in facts.environment} == {
        "nextflow_profile": "docker",
        "nextflow_version": "24.10.0",
    }
    assert facts.interventions and facts.interventions[0].applied is False
    assert facts.approvals and facts.approvals[0].actor == "alice"

    graph = graph_of(crate_for(env, facts))
    assert graph["#environment-nextflow_version"]["value"] == "24.10.0"
    assert graph[f"#approval-{facts.approvals[0].id}"]["actor"] == "alice"
    assert graph["#intervention-0"]["applied"] is False

    report = render_agent_report(env.session_id, facts, "done", mode="explore")
    assert "## Approvals" in report
    assert "alice" in report
    assert "increase_memory" in report
    assert "not applied" in report


def test_an_agent_loop_session_names_the_sandbox_in_its_crate(env: Env) -> None:
    """The loop's run_python sessions must name the sandbox they ran in (§7.2).

    The composition reached the crate only on the planned path, which never
    runs run_python; the loop built its facts from a provenance environment
    that named just the nextflow seam, so a session that executed code recorded
    no sandbox_packages/versions at all.
    """
    service = _service(env)
    try:
        environment = service._provenance_environment()
    finally:
        service.shutdown()
    facts = build_agent_facts(env.store, env.session_id, environment=environment)

    finalize_agent_run(
        env.store,
        env.config,
        env.session_id,
        facts=facts,
        interpretation="done",
        steps=1,
    )

    crate = json.loads(
        (
            Path(env.config.artifact_root) / "runs" / env.session_id / "ro-crate-metadata.json"
        ).read_text(encoding="utf-8")
    )
    graph = graph_of(crate)
    assert graph["#environment-sandbox_packages"]["value"] == json.dumps(
        list(env.config.sandbox_packages)
    )
    versions = json.loads(graph["#environment-versions"]["value"])
    assert versions["numpy"] == importlib.metadata.version("numpy")
    assert versions["sklearn"] == importlib.metadata.version("scikit-learn")


def test_plan_store_lists_every_stored_revision(env: Env) -> None:
    first = plan_for(step("a"), revision=1)
    second = plan_for(step("b"), revision=2)
    env.plan_store.save(first)
    env.plan_store.save(second)

    revisions = env.plan_store.revisions_for_session(env.session_id)
    assert [plan.revision for plan in revisions] == [1, 2]
    assert [plan.plan_id for plan in revisions] == [first.plan_id, second.plan_id]


def test_the_ledger_serves_the_frozen_hashes(env: Env) -> None:
    plan = plan_for(step("qc"))
    env.plan_store.save(plan)
    record = record_run(env, plan, plan.steps[0], outputs={"results/out.txt": b"output\n"})
    assert env.ledger.frozen_outputs(record.run_id) == record.outputs

    failed = record_run(
        env,
        plan,
        plan.steps[0],
        attempt=2,
        exit_code=1,
        trace=False,
        finish=RunState.FAILED,
    )
    with pytest.raises(RunStateError, match="frozen"):
        env.ledger.frozen_outputs(failed.run_id)


# --- completeness gates ------------------------------------------------------


def test_a_missing_plan_body_prevents_provenance(env: Env) -> None:
    plan = plan_for(step("qc"))
    env.plan_store.save(plan)
    record_run(env, plan, plan.steps[0], outputs={"results/out.txt": b"output\n"})
    with env.store.write_transaction() as conn:
        conn.execute("DELETE FROM plans WHERE plan_id = ?", (plan.plan_id,))

    facts = build_agent_facts(env.store, env.session_id)
    assert any("plan body" in item for item in facts.missing_evidence())
    with pytest.raises(ProvenanceError, match="plan body"):
        finalize_agent_run(
            env.store, env.config, env.session_id, facts=facts, interpretation="answer"
        )
    assert not any(
        row["kind"] in {"ro_crate", "report"} for row in env.store.get_artifacts(env.session_id)
    )


def test_a_missing_input_manifest_prevents_provenance(env: Env) -> None:
    plan = plan_for(step("qc"))
    env.plan_store.save(plan)
    record = record_run(env, plan, plan.steps[0], outputs={"results/out.txt": b"output\n"})
    with env.store.write_transaction() as conn:
        conn.execute("UPDATE runs SET inputs_hash = NULL WHERE run_id = ?", (record.run_id,))

    facts = facts_for(env, plan)
    assert any("input manifest" in item for item in facts.missing_evidence())
    with pytest.raises(ProvenanceError, match="input manifest"):
        finalize_agent_run(
            env.store, env.config, env.session_id, facts=facts, interpretation="answer"
        )


def test_a_missing_trace_prevents_provenance_and_done(env: Env) -> None:
    plan = plan_for(step("qc"))
    env.plan_store.save(plan)
    record_run(env, plan, plan.steps[0], outputs={"results/out.txt": b"output\n"}, trace=False)

    facts = facts_for(env, plan)
    assert facts.runs[0].trace_path is None
    assert any("trace" in item for item in facts.missing_evidence())
    assert "trace" in (facts.done_blocker() or "")
    with pytest.raises(ProvenanceError, match="trace"):
        finalize_agent_run(
            env.store, env.config, env.session_id, facts=facts, interpretation="answer"
        )


def test_an_open_run_without_an_exit_code_prevents_done(env: Env) -> None:
    plan = plan_for(step("qc"))
    env.plan_store.save(plan)
    record_run(
        env,
        plan,
        plan.steps[0],
        outputs={"results/out.txt": b"output\n"},
        exit_code=None,
        finish=RunState.VERIFIED_WITHOUT_EXIT_CODE,
    )

    facts = facts_for(env, plan)
    assert facts.runs[0].exit_code is None
    assert "not terminal" in (facts.done_blocker() or "")


def test_a_terminal_success_without_an_exit_code_prevents_done(env: Env) -> None:
    plan = plan_for(step("qc"))
    env.plan_store.save(plan)
    record = record_run(env, plan, plan.steps[0], outputs={"results/out.txt": b"output\n"})
    # A legacy/corrupt row: the ledger refuses to finish a success without an
    # exit code, so the missing value can only arrive from outside.
    with env.store.write_transaction() as conn:
        conn.execute("UPDATE runs SET exit_code = NULL WHERE run_id = ?", (record.run_id,))

    facts = facts_for(env, plan)
    assert facts.runs[0].exit_code is None
    assert "exit code" in (facts.done_blocker() or "")


def test_an_answer_only_session_is_allowed_without_a_plan(env: Env) -> None:
    facts = build_agent_facts(env.store, env.session_id)
    result = finalize_agent_run(
        env.store,
        env.config,
        env.session_id,
        facts=facts,
        interpretation="There are 3 rows.",
        steps=1,
    )

    assert isinstance(result, ProvenanceResult)
    assert result.crate_key and result.report_key
    kinds = {row["kind"] for row in env.store.get_artifacts(env.session_id)}
    assert {"agent_facts", "report", "ro_crate"} <= kinds
    report = (Path(env.config.artifact_root) / "runs" / env.session_id / "report.md").read_text(
        encoding="utf-8"
    )
    assert "## Interpretation" in report
    assert "There are 3 rows." in report[report.index("## Interpretation") :]
    crate = json.loads(
        (
            Path(env.config.artifact_root) / "runs" / env.session_id / "ro-crate-metadata.json"
        ).read_text(encoding="utf-8")
    )
    assert not any(entity.get("@type") == "SoftwareSourceCode" for entity in crate["@graph"])


def test_agent_finish_records_the_qc_verdict(env: Env) -> None:
    """A QC run's metrics must produce the same verdict row/event as the graph path."""
    plan = plan_for(step("qc", pipeline="qc-fastq"))
    env.plan_store.save(plan)
    summary = json.dumps(
        {
            "reads_total": 5000,
            "q30_fraction": 0.9,
            "per_base_quality": 32.0,
            "duplication_rate": 0.2,
            "adapter_contamination": 0.0575,
        }
    ).encode("utf-8")
    record_run(env, plan, plan.steps[0], outputs={"results/qc_summary.json": summary})
    facts = facts_for(env, plan)

    finalize_agent_run(
        env.store,
        env.config,
        env.session_id,
        facts=facts,
        interpretation="QC done",
        events=EventBus(env.store),
        registry=RegistryIndex(REPO_ROOT / "pipelines"),
    )

    verdict = env.store.get_latest_verdict(env.session_id)
    assert verdict is not None
    assert verdict["verdict"] == "qc_fail"
    assert verdict["category"] == "quality"
    assert verdict["interventions_count"] == 0
    thresholds = json.loads(verdict["thresholds"])
    assert thresholds["adapter_contamination_max"] == 0.05
    published = [
        event for event in env.store.get_events(env.session_id) if event["kind"] == "verdict"
    ]
    assert len(published) == 1
    payload = json.loads(published[0]["payload"])
    assert payload == {
        "verdict": "qc_fail",
        "category": "quality",
        "interventions_count": 0,
        "authoritative": False,
    }


def test_agent_finish_without_qc_metrics_writes_no_verdict(env: Env) -> None:
    """A QC run whose summary has no metric must not claim a quality verdict."""
    plan = plan_for(step("qc", pipeline="qc-fastq"))
    env.plan_store.save(plan)
    record_run(env, plan, plan.steps[0], outputs={"results/qc_summary.json": b"{}"})
    facts = facts_for(env, plan)

    finalize_agent_run(
        env.store,
        env.config,
        env.session_id,
        facts=facts,
        interpretation="nothing to judge",
        events=EventBus(env.store),
        registry=RegistryIndex(REPO_ROOT / "pipelines"),
    )

    assert env.store.get_latest_verdict(env.session_id) is None
    assert all(event["kind"] != "verdict" for event in env.store.get_events(env.session_id))


def test_a_failed_optional_step_is_visible_with_a_warning_status(env: Env) -> None:
    plan = plan_for(step("required"), step("extra", optional=True))
    env.plan_store.save(plan)
    record_run(env, plan, plan.steps[0], outputs={"results/out.txt": b"output\n"})
    record_run(
        env,
        plan,
        plan.steps[1],
        exit_code=1,
        trace=False,
        finish=RunState.FAILED,
    )

    facts = facts_for(env, plan)
    assert facts.plan_status == "succeeded_with_warnings"
    failed = next(run for run in facts.runs if run.step_id == "extra")
    assert failed.state is RunState.FAILED
    assert failed.exit_code == 1

    report = render_agent_report(env.session_id, facts, "done", mode="explore", steps=2)
    assert "extra" in report
    assert "failed" in report
    assert "succeeded_with_warnings" in report


# --- the done gate -----------------------------------------------------------


def _context(env: Env, session_id: str | None = None) -> tuple:
    analysis = AnalysisSpec(schema_version=1, session=session_id or env.session_id, inputs={})
    registry = RegistryIndex(Path(__file__).resolve().parents[1] / "pipelines")
    return analysis, None, registry


def _service(env: Env) -> SessionRunnerService:
    return SessionRunnerService(env.store, env.config)


def test_finish_without_an_exit_code_does_not_publish_done(env: Env, monkeypatch) -> None:
    plan = plan_for(step("qc"))
    env.plan_store.save(plan)
    record_run(
        env,
        plan,
        plan.steps[0],
        outputs={"results/out.txt": b"output\n"},
        exit_code=None,
        finish=RunState.VERIFIED_WITHOUT_EXIT_CODE,
    )
    service = _service(env)
    monkeypatch.setattr(
        service, "_finalize_provenance", lambda *a, **k: ProvenanceResult("crate", "report")
    )
    try:
        service._finish(
            env.session_id,
            {"run_result": {"run_id": "r1"}},
            _context(env),
        )
    finally:
        service.shutdown()

    events = env.store.get_events(env.session_id)
    assert "done" not in [event["kind"] for event in events]
    assert env.store.get_session(env.session_id)["status"] == "failed"
    errors = [json.loads(event["payload"]) for event in events if event["kind"] == "error"]
    assert errors and errors[-1]["code"] == "unverified_run"


def test_finish_with_a_failed_plan_status_does_not_publish_done(env: Env, monkeypatch) -> None:
    service = _service(env)
    monkeypatch.setattr(
        service, "_finalize_provenance", lambda *a, **k: ProvenanceResult("crate", "report")
    )
    try:
        service._finish(
            env.session_id,
            {"run_result": {"exit_code": None, "plan_status": "failed"}},
            _context(env),
        )
    finally:
        service.shutdown()

    events = env.store.get_events(env.session_id)
    assert "done" not in [event["kind"] for event in events]
    assert env.store.get_session(env.session_id)["status"] == "failed"
    errors = [json.loads(event["payload"]) for event in events if event["kind"] == "error"]
    assert errors and errors[-1]["code"] == "plan_failed"


def test_a_graph_session_without_a_trace_does_not_reach_done(env: Env) -> None:
    """The graph path applies the same evidence gate as the agent path.

    A verified success without its trace is not an auditable analysis: the
    crate would be written without the run's trace and the session would claim
    done. The control session (same run, trace present) must reach done.
    """
    plan = plan_for(step("qc"))
    env.plan_store.save(plan)
    record = record_run(
        env, plan, plan.steps[0], outputs={"results/out.txt": b"output\n"}, trace=False
    )
    service = _service(env)
    try:
        service._finish(
            env.session_id,
            {
                "run_result": {
                    "run_id": "r1",
                    "work_dir": record.work_dir,
                    "exit_code": 0,
                    "plan_status": "succeeded",
                }
            },
            _context(env),
        )
    finally:
        service.shutdown()

    events = env.store.get_events(env.session_id)
    assert "done" not in [event["kind"] for event in events]
    assert env.store.get_session(env.session_id)["status"] == "failed"
    errors = [json.loads(event["payload"]) for event in events if event["kind"] == "error"]
    assert errors and errors[-1]["code"] == "provenance_failed"
    assert "trace" in errors[-1]["error"]

    # Control: the same run with its trace is a done session.
    control = "s2"
    env.store.create_session(control, source="interactive", mode="explore", runtime="agent")
    control_plan = plan_for(step("qc"), session_id=control)
    env.plan_store.save(control_plan)
    control_record = record_run(
        env,
        control_plan,
        control_plan.steps[0],
        outputs={"results/out.txt": b"output\n"},
        trace=True,
    )
    control_service = _service(env)
    try:
        control_service._finish(
            control,
            {
                "run_result": {
                    "run_id": "r2",
                    "work_dir": control_record.work_dir,
                    "exit_code": 0,
                    "plan_status": "succeeded",
                }
            },
            _context(env, control),
        )
    finally:
        control_service.shutdown()

    control_events = env.store.get_events(control)
    assert "done" in [event["kind"] for event in control_events]
    assert env.store.get_session(control)["status"] == "done"


def test_a_graph_session_without_a_plan_body_does_not_reach_done(env: Env) -> None:
    plan = plan_for(step("qc"))
    env.plan_store.save(plan)
    record = record_run(
        env, plan, plan.steps[0], outputs={"results/out.txt": b"output\n"}, trace=True
    )
    with env.store.write_transaction() as conn:
        conn.execute("DELETE FROM plans WHERE plan_id = ?", (plan.plan_id,))

    service = _service(env)
    try:
        service._finish(
            env.session_id,
            {
                "run_result": {
                    "run_id": "r1",
                    "work_dir": record.work_dir,
                    "exit_code": 0,
                    "plan_status": "succeeded",
                }
            },
            _context(env),
        )
    finally:
        service.shutdown()

    events = env.store.get_events(env.session_id)
    assert "done" not in [event["kind"] for event in events]
    assert env.store.get_session(env.session_id)["status"] == "failed"
    errors = [json.loads(event["payload"]) for event in events if event["kind"] == "error"]
    assert errors and errors[-1]["code"] == "provenance_failed"
    assert "plan body" in errors[-1]["error"]


def test_finish_without_a_crate_key_does_not_publish_done(env: Env, monkeypatch) -> None:
    service = _service(env)
    # A finalizer that reports success without producing a crate is bypassed
    # logic, not provenance: done still requires the key.
    monkeypatch.setattr(service, "_finalize_provenance", lambda *a, **k: True)
    try:
        service._finish(
            env.session_id,
            {"run_result": {"exit_code": 0}},
            _context(env),
        )
    finally:
        service.shutdown()

    events = env.store.get_events(env.session_id)
    assert "done" not in [event["kind"] for event in events]
    assert env.store.get_session(env.session_id)["status"] == "failed"
    errors = [json.loads(event["payload"]) for event in events if event["kind"] == "error"]
    assert errors and errors[-1]["code"] == "provenance_failed"


def test_finish_with_a_failed_finalizer_does_not_publish_done(env: Env, monkeypatch) -> None:
    service = _service(env)
    monkeypatch.setattr(service, "_finalize_provenance", lambda *a, **k: None)
    try:
        service._finish(
            env.session_id,
            {"run_result": {"exit_code": 0}},
            _context(env),
        )
    finally:
        service.shutdown()

    events = env.store.get_events(env.session_id)
    assert "done" not in [event["kind"] for event in events]
    assert env.store.get_session(env.session_id)["status"] == "failed"
    errors = [json.loads(event["payload"]) for event in events if event["kind"] == "error"]
    assert errors and errors[-1]["code"] == "provenance_failed"


def test_an_accepted_run_without_an_exit_code_is_done_with_a_warning(env: Env) -> None:
    plan = plan_for(step("qc"))
    env.plan_store.save(plan)
    record = record_run(
        env,
        plan,
        plan.steps[0],
        outputs={"results/out.txt": b"output\n"},
        exit_code=None,
        finish=RunState.VERIFIED_WITHOUT_EXIT_CODE,
        accepted_by="alice",
    )
    service = _service(env)
    try:
        service._finish(
            env.session_id,
            {
                "run_result": {"run_id": "r1", "work_dir": record.work_dir},
                "report": "# Session report\n\ninterpreted\n",
            },
            _context(env),
        )
    finally:
        service.shutdown()

    events = env.store.get_events(env.session_id)
    assert "done" in [event["kind"] for event in events]
    warnings = [json.loads(event["payload"]) for event in events if event["kind"] == "warning"]
    assert warnings and warnings[-1]["code"] == "exit_code_unknown"
    assert warnings[-1]["actor"] == "alice"
    assert env.store.get_session(env.session_id)["status"] == "done"

    report = (Path(env.config.artifact_root) / "runs" / env.session_id / "report.md").read_text(
        encoding="utf-8"
    )
    assert "unknown" in report
    assert "alice" in report
    assert "accepted_without_exit_code" in report


def test_plan_facts_carry_the_reference_digest(env: Env) -> None:
    """A step that consumes a reference exposes its pinned digest in the facts."""
    reference = "a" * 64
    plan = plan_for(
        PlanStep(
            id="qc",
            pipeline="demo",
            outputs=(contract(),),
            resources=ResourceRequest(memory_gb=1.0),
            retry_policy=RetryPolicy(max_attempts=1),
            pipeline_content_hash=CONTENT_HASH,
            reference_sha256=reference,
        )
    )

    facts = build_agent_facts(env.store, env.session_id, plan=plan, runs=[])

    assert facts.plan is not None
    assert facts.plan.steps[0].reference_sha256 == reference
    crate = build_crate(env.session_id, [], facts=facts)
    plan_entity = next(
        entity for entity in crate["@graph"] if str(entity.get("@id", "")).startswith("#plan-plan-")
    )
    assert reference in plan_entity["text"]
