"""The agent's plan tools: run_plan and read_run (spec section 6).

Every call goes through the real ToolDispatcher and the real PlanService: the
tool contract (strict args, structured result) and the execution contract
(compile -> save -> execute, write-ahead records, verified outputs) are pinned
together, because the whole point of the tools is that the agent has no second
launch path.
"""

from __future__ import annotations

import time
from pathlib import Path

from loom.agent.jobs import JobRegistry
from loom.agent.tools.base import ToolDispatcher, ToolRegistry, ToolResult
from loom.agent.tools.pipeline import MAX_LOG_CHARS, PipelineTools
from loom.execution.service import PlanService
from tests.test_plan_wiring import (
    SESSION_ID,
    StepRunner,
    make_service,
    write_registry,
)

PROPOSAL = {
    "goal": "QC the reads, then quantify",
    "steps": [
        {"id": "a", "pipeline": "step-a"},
        {"id": "b", "pipeline": "step-b", "needs": ["a"]},
    ],
}


def tools_for(
    tmp_path: Path,
    runner: StepRunner | None = None,
    *,
    jobs: JobRegistry | None = None,
    session_id: str | None = None,
) -> tuple[PipelineTools, PlanService, StepRunner]:
    """The plan tools bound to a real PlanService over a tmp registry."""
    registry = write_registry(tmp_path / "pipelines")
    step_runner = runner or StepRunner()
    service = make_service(tmp_path, registry, step_runner)
    return (
        PipelineTools(plan_service=service, jobs=jobs, session_id=session_id),
        service,
        step_runner,
    )


def wait_for_job(jobs: JobRegistry, job_id: str, *, deadline_s: float = 10) -> dict:
    """Poll one background job until it leaves 'running'."""
    limit = time.time() + deadline_s
    while time.time() < limit:
        status = jobs.status(job_id)
        if status["status"] != "running":
            return status
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} is still running")


def call(tools: PipelineTools, name: str, arguments: dict) -> ToolResult:
    """Every tool call here goes through the real dispatcher, not the handler."""
    registry = ToolRegistry()
    tools.register(registry)
    return ToolDispatcher().run(registry.get(name), arguments)


def runs(service: PlanService) -> list:
    return service.records()


# --- run_plan -----------------------------------------------------------------


def test_run_plan_compiles_and_executes_the_proposal(tmp_path: Path) -> None:
    tools, service, runner = tools_for(tmp_path)

    result = call(tools, "run_plan", {"proposal": PROPOSAL})

    assert result.ok, result.error
    # The plan went through the one compile -> save -> execute path.
    active = service.active()
    assert active is not None and active.created_by == "proposal"
    assert [call["pipeline"] for call in runner.calls] == ["step-a", "step-b"]
    # The result carries the plan identity, every step and its run.
    assert result.data["plan_id"] == active.plan_id
    assert result.data["revision"] == active.revision
    assert result.data["status"] == "succeeded"
    assert [step["id"] for step in result.data["steps"]] == ["a", "b"]
    assert [step["status"] for step in result.data["steps"]] == ["succeeded", "succeeded"]
    for step, launched in zip(result.data["steps"], runner.calls, strict=True):
        assert step["run_id"] == launched["run_id"]
        assert step["work_dir"] == str(launched["work_dir"])
        assert step["exit_code"] == 0
    # The top-level run id is a real ledger run the model can read back.
    assert result.run_id == runner.calls[0]["run_id"]
    assert result.summary and "succeeded" in result.summary


def test_run_plan_rejects_an_injected_plan_field(tmp_path: Path) -> None:
    """Identity, limits and policy are server-owned: the args model refuses them."""
    tools, service, runner = tools_for(tmp_path)
    for field, value in (
        ("session_id", "other"),
        ("plan_id", "plan-" + "a" * 64),
        ("revision", 7),
        ("limits", {"max_parallel": 99, "memory_budget_gb": 999.0}),
        ("policy", "anything"),
        ("plan_hash", "b" * 64),
    ):
        injected = {**PROPOSAL, field: value}

        result = call(tools, "run_plan", {"proposal": injected})

        assert result.ok is False, field
        assert result.error_code == "invalid_arguments", field
    assert runner.calls == []
    assert runs(service) == []


def test_an_invalid_proposal_is_an_error_and_creates_no_run_record(tmp_path: Path) -> None:
    tools, service, runner = tools_for(tmp_path)
    proposal = {"goal": "ghost", "steps": [{"id": "a", "pipeline": "no-such-pipeline"}]}

    result = call(tools, "run_plan", {"proposal": proposal})

    assert result.ok is False
    assert result.error_code == "invalid_plan"
    assert "no-such-pipeline" in (result.error or "")
    assert runner.calls == []
    assert runs(service) == []  # no plan, no RunRecord, no side effect


def test_run_plan_refuses_to_replace_a_plan_with_an_open_run(tmp_path: Path) -> None:
    """An open RunRecord of the session blocks a new revision (fail closed)."""
    from loom.execution.ledger import RunLedger

    tools, service, runner = tools_for(tmp_path)
    plan = service.compile_single("step-a")
    service.save(plan)
    ledger = RunLedger(service.store, owner_instance_id="owner-other", boot_id="boot-other")
    ledger.prepare(plan, plan.steps[0], 1, tmp_path / "work" / "open")

    result = call(tools, "run_plan", {"proposal": PROPOSAL})

    assert result.ok is False
    assert result.error_code == "plan_conflict"
    assert runner.calls == []


def test_a_failed_plan_is_a_structured_failure_not_a_crash(tmp_path: Path) -> None:
    tools, _service, runner = tools_for(tmp_path, StepRunner(fail=frozenset({"step-a"})))

    result = call(tools, "run_plan", {"proposal": PROPOSAL})

    assert result.ok is False
    assert result.error_code == "plan_failed"
    assert "step 'a'" in (result.error or "")
    assert "runner_failed" in (result.error or "")
    # The step detail is still there: the model reports, it does not guess.
    assert [(step["id"], step["status"]) for step in result.data["steps"]] == [
        ("a", "failed"),
        ("b", "skipped"),
    ]
    assert runner.calls and runner.calls[0]["pipeline"] == "step-a"


def test_run_plan_reports_every_finished_step(tmp_path: Path) -> None:
    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner()
    service = make_service(tmp_path, registry, runner)
    seen: list[tuple[int, int, str]] = []
    tools = PipelineTools(
        plan_service=service,
        on_step_done=lambda completed, total, step, execution: seen.append(
            (completed, total, step.id)
        ),
    )

    result = call(tools, "run_plan", {"proposal": PROPOSAL})

    assert result.ok, result.error
    assert seen == [(1, 2, "a"), (2, 2, "b")]


# --- read_run -----------------------------------------------------------------


def test_read_run_returns_the_status_outputs_and_a_bounded_log_tail(tmp_path: Path) -> None:
    tools, _service, runner = tools_for(tmp_path)
    launched = call(tools, "run_plan", {"proposal": PROPOSAL})
    run_id = launched.run_id
    assert run_id is not None
    work_dir = next(call["work_dir"] for call in runner.calls if call["run_id"] == run_id)
    # A real log tail: the marker is the end of a file longer than the cap.
    (work_dir / "runner.log").write_text("x" * (MAX_LOG_CHARS * 2) + "TAIL-MARKER")

    result = call(tools, "read_run", {"run_id": run_id})

    assert result.ok, result.error
    assert result.data["state"] == "succeeded"
    assert result.data["verification"] == "verified"
    assert result.data["exit_code"] == 0
    assert result.data["plan_id"] == launched.data["plan_id"]
    outputs = result.data["outputs"]
    assert [item["path"] for item in outputs] == [str(work_dir / "results" / "step-a.txt")]
    assert outputs[0]["sha256"]
    # Every step of the plan revision is listed with its own outcome.
    assert [step["step_id"] for step in result.data["steps"]] == ["a", "b"]
    assert all(step["exit_code"] == 0 for step in result.data["steps"])
    # The tail is bounded and ends at the end of the file.
    assert len(result.data["log_tail"]) <= MAX_LOG_CHARS
    assert result.data["log_tail"].endswith("TAIL-MARKER")


def test_read_run_of_an_unknown_run_id_is_an_error(tmp_path: Path) -> None:
    tools, _service, _runner = tools_for(tmp_path)

    result = call(tools, "read_run", {"run_id": "run-ghost"})

    assert result.ok is False
    assert result.error_code == "unknown_run"
    assert "run-ghost" in (result.error or "")
    assert result.data == {}


def test_read_run_accepts_the_plan_id_from_run_plan(tmp_path: Path) -> None:
    """run_plan returns plan-<hex>; echoing it back must read the plan's runs."""
    tools, _service, _runner = tools_for(tmp_path)
    launched = call(tools, "run_plan", {"proposal": PROPOSAL})
    plan_id = launched.data["plan_id"]
    assert plan_id.startswith("plan-")

    result = call(tools, "read_run", {"run_id": plan_id})

    assert result.ok, result.error
    assert result.data["plan_id"] == plan_id
    assert result.data["revision"] == launched.data["revision"]
    assert result.data["state"] == "succeeded"
    assert result.run_id == launched.run_id
    assert [step["step_id"] for step in result.data["steps"]] == ["a", "b"]
    assert all(step["exit_code"] == 0 for step in result.data["steps"])
    work_dirs = {step["step_id"]: step["work_dir"] for step in result.data["steps"]}
    assert [item["path"] for item in result.data["outputs"]] == [
        str(Path(work_dirs["a"]) / "results" / "step-a.txt"),
        str(Path(work_dirs["b"]) / "results" / "step-b.txt"),
    ]
    assert "succeeded" in (result.summary or "")


def test_read_run_of_a_plan_with_no_runs_is_explicit(tmp_path: Path) -> None:
    tools, service, _runner = tools_for(tmp_path)
    plan = service.compile_single("step-a")
    service.save(plan)

    result = call(tools, "read_run", {"run_id": plan.plan_id})

    assert result.ok is False
    assert result.error_code == "plan_has_no_runs"
    assert plan.plan_id in (result.error or "")
    assert "no runs yet" in (result.error or "")


def test_read_run_of_an_unknown_plan_id_is_an_error(tmp_path: Path) -> None:
    tools, _service, _runner = tools_for(tmp_path)
    plan_id = "plan-" + "a" * 64

    result = call(tools, "read_run", {"run_id": plan_id})

    assert result.ok is False
    assert result.error_code == "unknown_run"
    assert plan_id in (result.error or "")


def test_read_run_never_reads_another_sessions_run(tmp_path: Path) -> None:
    tools, _service, _runner = tools_for(tmp_path)
    foreign = make_service(
        tmp_path,
        write_registry(tmp_path / "foreign"),
        StepRunner(),
        session_id="sess-foreign",
    )
    plan = foreign.compile_single("step-a")
    foreign.save(plan)
    foreign_run = foreign.execute(plan)

    result = call(tools, "read_run", {"run_id": foreign_run.steps[0].run_id})

    assert result.ok is False
    assert result.error_code == "unknown_run"


def test_read_run_reports_a_failed_step_with_its_error(tmp_path: Path) -> None:
    tools, _service, _runner = tools_for(tmp_path, StepRunner(fail=frozenset({"step-a"})))
    launched = call(tools, "run_plan", {"proposal": PROPOSAL})
    assert launched.run_id is not None

    result = call(tools, "read_run", {"run_id": launched.run_id})

    assert result.ok, result.error  # reading a failed run is a successful read
    assert result.data["state"] == "failed"
    assert result.data["exit_code"] == 1
    assert result.data["error_code"] == "runner_failed"
    assert result.data["error"] == "the pipeline failed"
    assert result.data["outputs"] == []
    assert result.data["steps"][0]["state"] == "failed"
    assert result.data["session_id"] == SESSION_ID


# --- background execution -----------------------------------------------------


def test_run_plan_background_returns_a_job_and_finishes_it(tmp_path: Path) -> None:
    """A long plan detaches: the turn gets a job id, the job closes on completion."""
    jobs = JobRegistry()
    tools, service, runner = tools_for(tmp_path, jobs=jobs, session_id=SESSION_ID)

    result = call(tools, "run_plan", {"proposal": PROPOSAL, "background": True})

    assert result.ok
    assert result.data["background"] is True
    job_id = result.data["job_id"]
    assert job_id in result.output
    status = wait_for_job(jobs, job_id)
    assert status["status"] == "done"
    assert status["exit_code"] == 0
    assert "succeeded" in status["output_tail"]
    # The plan really ran off the caller's thread: one RunRecord per step.
    assert len({record.plan_id for record in runs(service)}) == 1
    assert [call["step"] for call in runner.calls] == ["a", "b"]


def test_run_plan_background_without_a_registry_is_refused(tmp_path: Path) -> None:
    """No job registry: the honest answer is a refusal, not a silent sync run."""
    tools, _service, runner = tools_for(tmp_path)

    result = call(tools, "run_plan", {"proposal": PROPOSAL, "background": True})

    assert not result.ok
    assert result.error_code == "background_unavailable"
    assert runner.calls == []  # nothing started behind the model's back


def test_run_plan_background_closes_the_job_as_failed(tmp_path: Path) -> None:
    """A failed run is a failed job, so the wake turn can say what happened."""
    jobs = JobRegistry()
    tools, _service, _runner = tools_for(
        tmp_path, StepRunner(fail=frozenset({"step-b"})), jobs=jobs, session_id=SESSION_ID
    )

    result = call(tools, "run_plan", {"proposal": PROPOSAL, "background": True})
    status = wait_for_job(jobs, result.data["job_id"])

    assert status["status"] == "failed"
    assert status["exit_code"] == 1
    assert "failed" in status["output_tail"].lower()
