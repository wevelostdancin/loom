"""NextflowStepRunner: one plan step launched with a durable launch intent.

No real Nextflow here: the launch function is replaced by a fake "nextflow"
subprocess, so the lock lifecycle, launch.json and cancellation are exercised
for real while the suite stays fast.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from loom.core.config import NextflowConfig
from loom.execution.executor import CancellationToken, StepRunner
from loom.execution.models import PlanStep, RunState
from loom.execution.nextflow_runner import NextflowStepRunner
from loom.registry.loader import PipelineSpec
from loom.runner.nextflow import RunHandle


def pipeline_spec(
    name: str = "demo",
    *,
    reference_required: bool = False,
    profile: str | None = None,
) -> PipelineSpec:
    nextflow: dict[str, object] = {
        "pipeline": "pipelines/local/demo.nf",
        "revision": "v1",
    }
    if profile is not None:
        nextflow["profile"] = profile
    return PipelineSpec.model_validate(
        {
            "schema_version": 1,
            "name": name,
            "version": "1.0.0",
            "description": "demo pipeline",
            "analysis_type": "preprocessing",
            "organism_scope": [],
            "input_types": ["fastq"],
            "reference_required": reference_required,
            "tier": "core",
            "nextflow": nextflow,
            "parameters": [],
            "thresholds": {},
            "expected_outputs": [{"name": "out", "path": "results/out.txt", "format": "txt"}],
        }
    )


class FakeRegistry:
    def __init__(self, spec: PipelineSpec | None = None) -> None:
        self.spec = spec or pipeline_spec()
        self.requested: list[str] = []

    def require_runnable(self, name: str) -> PipelineSpec:
        self.requested.append(name)
        return self.spec


def make_step(**overrides) -> PlanStep:
    payload = {
        "id": "step",
        "pipeline": "demo",
        "params": {"min_quality": 20},
        "inputs": {"in": "/data/s.fastq"},
        "pipeline_content_hash": "a" * 64,
    }
    payload.update(overrides)
    return PlanStep(**payload)


def config(tmp_path: Path) -> NextflowConfig:
    return NextflowConfig(work_dir=str(tmp_path / "nf"), profile="docker")


def fake_launch(
    *,
    script: str = "raise SystemExit(0)",
    seen: list | None = None,
    gate: threading.Event | None = None,
    probe: Callable[[Path], dict] | None = None,
):
    """A run_pipeline look-alike: asserts the lock, starts a real subprocess."""

    def launch(request, cfg, *, run_id: str, work_dir, resume: bool, env=None) -> RunHandle:
        work_dir = Path(work_dir)
        if seen is not None:
            record = {
                "run_id": run_id,
                "work_dir": work_dir,
                "resume": resume,
                "profile": cfg.profile,
                "params": dict(request.params),
                "inputs": dict(request.inputs),
                "reference": request.reference,
                "metadata": dict(request.metadata),
                "launch_env": env,
                "lock_exists": (work_dir / "launch.lock").exists(),
                "launch_json": (
                    json.loads((work_dir / "launch.json").read_text(encoding="utf-8"))
                    if (work_dir / "launch.json").exists()
                    else None
                ),
            }
            if probe is not None:
                # Snapshot the work dir at launch time: what a pre-command
                # wrote must already be there before Nextflow starts.
                record.update(probe(work_dir))
            seen.append(record)
        if gate is not None:
            # Hold the launch so the test can read the intent record first.
            assert gate.wait(timeout=10), "the test never released the launch"
        log = (work_dir / "runner.log").open("w", encoding="utf-8")
        try:
            process = subprocess.Popen(
                [sys.executable, "-c", script, "nextflow-fake"],
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=str(work_dir),
                start_new_session=True,
            )
        finally:
            log.close()
        return RunHandle(
            run_id=run_id,
            work_dir=work_dir,
            trace_path=work_dir / "trace.txt",
            params_file=work_dir / "params.yaml",
            command=["nextflow", "run", "demo"],
            process=process,
        )

    return launch


def run_step(
    runner: NextflowStepRunner,
    work_dir: Path,
    token: CancellationToken | None = None,
    *,
    run_id: str = "run-1",
    step: PlanStep | None = None,
):
    return runner.run(
        step or make_step(),
        {"in": "/data/s.fastq"},
        token or CancellationToken(),
        run_id=run_id,
        work_dir=work_dir,
    )


def wait_for_launch_pid(work_dir: Path, timeout: float = 5.0) -> dict:
    """Poll launch.json until the post-Popen record (a real pid) is on disk.

    The runner writes the durable intent (pid null) before Popen and the real
    record afterwards, so waiting for the file alone can observe the intent.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (work_dir / "launch.json").exists():
            payload = json.loads((work_dir / "launch.json").read_text(encoding="utf-8"))
            pid = payload.get("pid")
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                return payload
        time.sleep(0.01)
    raise AssertionError("launch.json never recorded a pid")


def test_the_runner_satisfies_the_executor_protocol(tmp_path: Path) -> None:
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    assert isinstance(runner, StepRunner)


def test_a_step_launches_in_its_attempt_work_dir(tmp_path: Path, monkeypatch) -> None:
    seen: list[dict] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    work_dir = tmp_path / "work"
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    result = run_step(runner, work_dir)

    assert result.state is RunState.SUCCEEDED
    assert result.exit_code == 0
    assert result.pid is not None and result.pid > 0
    assert seen[0]["run_id"] == "run-1"
    assert seen[0]["resume"] is False
    assert seen[0]["lock_exists"] is True
    # The durable launch intent exists before the process, with a null pid.
    assert seen[0]["launch_json"] is not None
    assert seen[0]["launch_json"]["pid"] is None
    assert seen[0]["params"] == {"min_quality": 20}
    assert not (work_dir / "launch.lock").exists()
    assert not (work_dir / "launch.json").exists()


def test_a_manifest_profile_overrides_the_deployment_default(tmp_path: Path, monkeypatch) -> None:
    """The synthetic fixture pins profile=local: it must not inherit docker."""
    seen: list[dict] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    runner = NextflowStepRunner(
        FakeRegistry(pipeline_spec(profile="local")),
        config(tmp_path),
        session_id="s1",
    )

    result = run_step(runner, tmp_path / "work")

    assert result.state is RunState.SUCCEEDED
    assert seen[0]["profile"] == "local"


def test_the_session_reference_is_passed_only_when_the_pipeline_requires_one(
    tmp_path: Path, monkeypatch
) -> None:
    """A chain step without a reference must not receive the session block.

    The runner used to hand every step the session reference; a pipeline that
    does not require one then logged a warning per launch and received a
    reference block it never asked for. The pipeline spec decides.
    """
    from loom.registry.references import ReferenceEntry

    reference = ReferenceEntry(
        organism="Oryza_sativa",
        assembly="IRGSP-1.0",
        source="Ensembl Plants",
        source_release="release 59",
        sha256="a" * 64,
        annotation_quality="high",
    )
    seen: list[dict] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    runner = NextflowStepRunner(
        FakeRegistry(pipeline_spec(reference_required=False)),
        config(tmp_path),
        session_id="s1",
        reference=reference,
    )

    result = run_step(runner, tmp_path / "work")

    assert result.state is RunState.SUCCEEDED
    assert seen[0]["reference"] is None


def test_a_reference_requiring_pipeline_still_receives_the_session_reference(
    tmp_path: Path, monkeypatch
) -> None:
    from loom.registry.references import ReferenceEntry

    reference = ReferenceEntry(
        organism="Oryza_sativa",
        assembly="IRGSP-1.0",
        source="Ensembl Plants",
        source_release="release 59",
        sha256="a" * 64,
        annotation_quality="high",
    )
    seen: list[dict] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    runner = NextflowStepRunner(
        FakeRegistry(pipeline_spec(reference_required=True)),
        config(tmp_path),
        session_id="s1",
        reference=reference,
    )

    result = run_step(runner, tmp_path / "work")

    assert result.state is RunState.SUCCEEDED
    assert seen[0]["reference"] == reference


def test_a_failing_run_reports_its_exit_code(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "loom.execution.nextflow_runner.run_pipeline",
        fake_launch(script="raise SystemExit(3)"),
    )
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    result = run_step(runner, tmp_path / "work")

    assert result.state is RunState.FAILED
    assert result.exit_code == 3
    assert result.error_code == "runner_failed"


def test_launch_json_is_durable_while_the_run_is_live(tmp_path: Path, monkeypatch) -> None:
    gate = threading.Event()
    monkeypatch.setattr(
        "loom.execution.nextflow_runner.run_pipeline",
        fake_launch(script="import time; time.sleep(30)", gate=gate),
    )
    monkeypatch.setattr("loom.execution.nextflow_runner.process_start_time", lambda pid: "start-1")
    work_dir = tmp_path / "work"
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")
    token = CancellationToken()
    holder: dict = {}

    def run() -> None:
        holder["result"] = run_step(runner, work_dir, token)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (work_dir / "launch.json").exists():
            time.sleep(0.01)
        # Phase one: the intent exists before the process, with a null pid.
        intent = json.loads((work_dir / "launch.json").read_text(encoding="utf-8"))
        assert intent["run_id"] == "run-1"
        assert intent["pid"] is None
        assert (work_dir / "launch.lock").exists()
    finally:
        gate.set()
    # Phase two: the real record replaces the intent once the pid is known.
    payload = wait_for_launch_pid(work_dir)
    assert payload["run_id"] == "run-1"
    assert isinstance(payload["start_time"], str) and payload["start_time"]
    assert (work_dir / "launch.lock").exists()

    token.cancel()
    thread.join(timeout=15)

    assert holder["result"].state is RunState.CANCELLED
    assert not (work_dir / "launch.lock").exists()
    assert not (work_dir / "launch.json").exists()


def test_a_prelaunch_failure_removes_the_lock(tmp_path: Path, monkeypatch) -> None:
    def explode(request, cfg, *, run_id, work_dir, resume, env=None):
        raise ValueError("input validation failed: bad fastq")

    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", explode)
    work_dir = tmp_path / "work"
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    result = run_step(runner, work_dir)

    assert result.state is RunState.FAILED
    assert result.error_code == "prelaunch_failed"
    assert "bad fastq" in (result.error or "")
    assert not (work_dir / "launch.lock").exists()
    assert not (work_dir / "launch.json").exists()


def test_a_missing_pipeline_is_a_prelaunch_failure(tmp_path: Path, monkeypatch) -> None:
    def explode(request, cfg, *, run_id, work_dir, resume, env=None):
        raise AssertionError("must not launch an unknown pipeline")

    class UnknownRegistry:
        def require_runnable(self, name: str):
            raise KeyError(name)

    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", explode)
    runner = NextflowStepRunner(UnknownRegistry(), config(tmp_path), session_id="s1")

    result = run_step(runner, tmp_path / "work")

    assert result.state is RunState.FAILED
    assert result.error_code == "prelaunch_failed"


def test_a_lock_without_a_pid_is_interrupted_not_relaunched(tmp_path: Path, monkeypatch) -> None:
    seen: list[dict] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "launch.lock").write_text("", encoding="utf-8")
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    result = run_step(runner, work_dir)

    assert result.state is RunState.INTERRUPTED
    assert result.error_code == "open_run"
    assert seen == []
    # The lock belongs to the crashed launch; recovery must still see it.
    assert (work_dir / "launch.lock").exists()


@pytest.mark.parametrize("resume", [False, True])
def test_a_legacy_pid_marker_is_hitl_without_a_launch(
    tmp_path: Path, monkeypatch, resume: bool
) -> None:
    """A work dir with nextflow.pid but no launch.json predates the durable record.

    There is no modern liveness evidence for such a dir. Relaunching into it
    risks a duplicate Nextflow process, so the step is interrupted for an
    operator even when a resume was explicitly requested.
    """
    seen: list[dict] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait(timeout=10)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "nextflow.pid").write_text(str(gone.pid), encoding="utf-8")
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    result = runner.run(
        make_step(),
        {"in": "/data/s.fastq"},
        CancellationToken(),
        run_id="run-1",
        work_dir=work_dir,
        resume=resume,
    )

    assert result.state is RunState.INTERRUPTED
    assert result.error_code == "open_run"
    assert "nextflow.pid" in (result.error or "")
    assert seen == []
    assert not (work_dir / "launch.json").exists()
    assert not (work_dir / "launch.lock").exists()


def test_a_finished_run_is_not_launched_twice(tmp_path: Path, monkeypatch) -> None:
    """A dead launch.json record is still an existing_run, not a fresh launch."""
    seen: list[dict] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    monkeypatch.setattr("loom.execution.nextflow_runner._pid_alive", lambda pid: False)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "launch.json").write_text(
        json.dumps({"run_id": "run-0", "pid": 424242, "start_time": "gone", "cmdline": ""}),
        encoding="utf-8",
    )
    # No launch.lock: the dead record alone must still refuse a fresh launch.
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    result = run_step(runner, work_dir)

    assert result.state is RunState.INTERRUPTED
    assert result.error_code == "existing_run"
    assert seen == []


def test_cancellation_terminates_the_run(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "loom.execution.nextflow_runner.run_pipeline",
        fake_launch(script="import time; time.sleep(30)"),
    )
    work_dir = tmp_path / "work"
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")
    token = CancellationToken()
    holder: dict = {}

    def run() -> None:
        holder["result"] = run_step(runner, work_dir, token)

    thread = threading.Thread(target=run)
    thread.start()
    pid = wait_for_launch_pid(work_dir)["pid"]
    token.cancel()
    thread.join(timeout=15)

    assert holder["result"].state is RunState.CANCELLED
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_a_pre_cancelled_token_never_launches(tmp_path: Path, monkeypatch) -> None:
    seen: list[dict] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    token = CancellationToken()
    token.cancel()
    work_dir = tmp_path / "work"
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    result = run_step(runner, work_dir, token)

    assert result.state is RunState.CANCELLED
    assert seen == []
    assert not (work_dir / "launch.lock").exists()
    assert not (work_dir / "launch.json").exists()


def test_a_signalled_exit_is_not_a_plain_runner_failure(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "loom.execution.nextflow_runner.run_pipeline",
        fake_launch(script="import os, signal; os.kill(os.getpid(), signal.SIGTERM)"),
    )
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    result = run_step(runner, tmp_path / "work")

    assert result.state is RunState.FAILED
    assert result.exit_code is not None and result.exit_code < 0
    assert result.error_code == "signalled"


def test_an_existing_launch_record_is_never_launched_again(tmp_path: Path, monkeypatch) -> None:
    seen: list[dict] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "launch.json").write_text(
        json.dumps({"run_id": "run-0", "pid": None, "start_time": "", "cmdline": ""}),
        encoding="utf-8",
    )
    (work_dir / "launch.lock").write_text("", encoding="utf-8")
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    result = run_step(runner, work_dir)

    assert result.state is RunState.INTERRUPTED
    assert result.error_code == "open_run"
    assert seen == []


def test_an_unparseable_launch_record_is_hitl(tmp_path: Path, monkeypatch) -> None:
    seen: list[dict] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "launch.json").write_text("{not json", encoding="utf-8")
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    result = run_step(runner, work_dir)

    assert result.state is RunState.INTERRUPTED
    assert result.error_code == "open_run"
    assert seen == []


def test_a_manifest_error_leaves_no_launch_intent(tmp_path: Path) -> None:
    manifest = tmp_path / "broken.yaml"
    manifest.write_text("not: [valid", encoding="utf-8")
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")
    work_dir = tmp_path / "work"

    # load_pipeline -> yaml.safe_load raises yaml.parser.ParserError (a YAMLError).
    with pytest.raises(yaml.YAMLError):
        run_step(runner, work_dir, step=make_step(source=str(manifest)))

    assert not (work_dir / "launch.json").exists()
    assert not (work_dir / "launch.lock").exists()


def test_a_run_that_exceeds_the_wall_clock_cap_fails_as_timeout(
    tmp_path: Path, monkeypatch
) -> None:
    """LOOM_RUN_TIMEOUT_SECONDS bounds a plan step (Task 6b fix).

    A hung Nextflow used to own the session's concurrency slot forever: the
    runner waited without a cap. The cap is a distinct, non-retryable failure
    that still names the pid, and the timed-out process is cancelled and reaped
    (not left as an orphan writing into a reused work dir).
    """
    seen: list[dict] = []
    monkeypatch.setattr(
        "loom.execution.nextflow_runner.run_pipeline",
        fake_launch(script="import time; time.sleep(30)", seen=seen),
    )
    cfg = NextflowConfig(work_dir=str(tmp_path / "nf"), profile="docker", run_timeout_s=0.3)
    runner = NextflowStepRunner(FakeRegistry(), cfg, session_id="s1")
    work_dir = tmp_path / "work"

    started = time.monotonic()
    result = run_step(runner, work_dir)
    elapsed = time.monotonic() - started

    assert seen and seen[0]["run_id"] == "run-1"
    assert result.state is RunState.FAILED
    assert result.error_code == "timeout"
    assert result.pid is not None and result.pid > 0
    assert "did not finish within" in (result.error or "")
    # The cap (not the 30 s sleep) ended the run.
    assert elapsed < 10
    # The launch intent is gone and the process was reaped, not orphaned.
    assert not (work_dir / "launch.json").exists()
    with pytest.raises(ProcessLookupError):
        os.kill(result.pid, 0)


@pytest.mark.slow
def test_a_timeout_that_cannot_reap_the_process_keeps_its_launch_record(
    tmp_path: Path, monkeypatch
) -> None:
    """A timeout that cannot kill the process is an interrupted run, not a clean one.

    wait() raises TimeoutError before the process is reaped when SIGTERM and
    SIGKILL do not end it. Deleting launch.json/launch.lock then would destroy
    the only durable record of a live process: cancel_work_dir could not find
    it and recovery would not adopt it. The record survives, the step is
    INTERRUPTED (never success, never a clean timeout), and cleanup happens only
    after confirmed death.
    """
    processes: list[subprocess.Popen] = []

    def unkillable_launch(
        request, cfg, *, run_id: str, work_dir, resume: bool, env=None
    ) -> RunHandle:
        work_dir = Path(work_dir)
        log = (work_dir / "runner.log").open("w", encoding="utf-8")
        try:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import signal, time;"
                    " signal.signal(signal.SIGTERM, signal.SIG_IGN);"
                    " time.sleep(60)",
                    "nextflow-fake",
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=str(work_dir),
                start_new_session=True,
            )
        finally:
            log.close()
        processes.append(process)
        return RunHandle(
            run_id=run_id,
            work_dir=work_dir,
            trace_path=work_dir / "trace.txt",
            params_file=work_dir / "params.yaml",
            command=["nextflow", "run", "demo"],
            process=process,
        )

    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", unkillable_launch)
    monkeypatch.setattr("loom.runner.nextflow._kill_process_group", lambda process: None)
    monkeypatch.setattr("loom.runner.nextflow.CANCEL_GRACE_S", 0.1)
    cfg = NextflowConfig(work_dir=str(tmp_path / "nf"), profile="docker", run_timeout_s=0.2)
    runner = NextflowStepRunner(FakeRegistry(), cfg, session_id="s1")
    work_dir = tmp_path / "work"

    try:
        result = run_step(runner, work_dir)

        assert result.state is RunState.INTERRUPTED
        assert result.error_code == "timeout_unkillable"
        assert result.pid is not None and result.pid > 0
        assert "could not be killed" in (result.error or "")
        # The process is still alive: its durable launch record must survive.
        assert processes[0].poll() is None
        assert (work_dir / "launch.json").is_file()
        assert (work_dir / "launch.lock").is_file()
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


def test_a_finished_run_is_resumed_in_place_with_the_same_attempt(
    tmp_path: Path, monkeypatch
) -> None:
    """Spec 4.6: -resume re-launches the same attempt in the same work dir.

    The launch record of a finished process is dead; a resume may replace it and
    launch with -resume. No new work dir, no new run id.
    """
    seen: list[dict] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "launch.json").write_text(
        json.dumps({"run_id": "run-1", "pid": 999_999, "start_time": "start-gone", "cmdline": ""}),
        encoding="utf-8",
    )
    (work_dir / "launch.lock").write_text("", encoding="utf-8")
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    result = runner.run(
        make_step(),
        {"in": "/data/s.fastq"},
        CancellationToken(),
        run_id="run-1",
        work_dir=work_dir,
        resume=True,
    )

    assert result.state is RunState.SUCCEEDED
    assert seen and seen[0]["resume"] is True
    assert seen[0]["lock_exists"] is True
    assert seen[0]["work_dir"] == work_dir


def test_a_live_run_is_never_resumed(tmp_path: Path, monkeypatch) -> None:
    """A resume is a launch: it must not touch a process that may be alive."""
    seen: list[dict] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    monkeypatch.setattr("loom.execution.nextflow_runner.process_start_time", lambda pid: "start-1")
    monkeypatch.setattr(
        "loom.execution.nextflow_runner.process_cmdline", lambda pid: "nextflow run demo"
    )
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "launch.json").write_text(
        json.dumps(
            {
                "run_id": "run-1",
                "pid": os.getpid(),
                "start_time": "start-1",
                "cmdline": "nextflow run demo",
            }
        ),
        encoding="utf-8",
    )
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    result = runner.run(
        make_step(),
        {"in": "/data/s.fastq"},
        CancellationToken(),
        run_id="run-1",
        work_dir=work_dir,
        resume=True,
    )

    assert result.state is RunState.INTERRUPTED
    assert result.error_code == "open_run"
    assert seen == []
    assert (work_dir / "launch.json").exists()


def test_a_repair_step_passes_its_raised_memory_to_the_launcher(
    tmp_path: Path, monkeypatch
) -> None:
    """The plan asks for more memory; the launch must be told, or it is a wish."""
    seen: list = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")
    step = make_step(
        kind="repair",
        parent_run_id="run-parent",
        resources={"memory_gb": 8.0},
    )

    runner.run(
        step,
        {"in": "/data/s.fastq"},
        CancellationToken(),
        run_id="run-1",
        work_dir=tmp_path / "attempt",
    )

    assert seen and seen[0]["metadata"] == {"memory_gb": 8.0}


def test_a_normal_step_passes_no_memory_override(tmp_path: Path, monkeypatch) -> None:
    seen: list = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    runner.run(
        make_step(),
        {"in": "/data/s.fastq"},
        CancellationToken(),
        run_id="run-1",
        work_dir=tmp_path / "attempt",
    )

    assert seen and seen[0]["metadata"] == {}


# --- preparation commands (a repair step's index builds) -----------------------

#: Writes a marker into the work dir: proof the command ran there, before launch.
_PREPARE = "import pathlib; pathlib.Path('prepared.txt').write_text('ready')"


def test_pre_commands_run_before_the_nextflow_launch(tmp_path: Path, monkeypatch) -> None:
    """A repair step prepares its inputs in the attempt dir, then launches."""
    seen: list[dict] = []
    monkeypatch.setattr(
        "loom.execution.nextflow_runner.run_pipeline",
        fake_launch(
            seen=seen,
            probe=lambda work_dir: {
                "prepared": (
                    (work_dir / "prepared.txt").read_text(encoding="utf-8")
                    if (work_dir / "prepared.txt").exists()
                    else None
                )
            },
        ),
    )
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")
    step = make_step(
        kind="repair",
        parent_run_id="run-parent",
        pre_commands=((sys.executable, "-c", _PREPARE),),
    )
    work_dir = tmp_path / "work"

    result = run_step(runner, work_dir, step=step)

    assert result.state is RunState.SUCCEEDED
    # The command ran in the work dir, before Nextflow was started.
    assert seen and seen[0]["prepared"] == "ready"
    log = (work_dir / "pre_commands.log").read_text(encoding="utf-8")
    assert "[pre-command]" in log
    assert _PREPARE in log
    assert "exit 0" in log


def test_a_failing_pre_command_fails_the_step_before_any_launch(
    tmp_path: Path, monkeypatch
) -> None:
    seen: list[dict] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")
    step = make_step(
        kind="repair",
        parent_run_id="run-parent",
        pre_commands=((sys.executable, "-c", "raise SystemExit(7)"),),
    )
    work_dir = tmp_path / "work"

    result = run_step(runner, work_dir, step=step)

    assert result.state is RunState.FAILED
    assert result.error_code == "pre_command_failed"
    assert "exited with 7" in (result.error or "")
    assert seen == []  # Nextflow was never started
    assert not (work_dir / "launch.lock").exists()
    assert not (work_dir / "launch.json").exists()
    # The command and its output are in the run log (nothing truncated it).
    log = (work_dir / "runner.log").read_text(encoding="utf-8")
    assert "[pre-command]" in log
    assert "exit 7" in log


def test_a_resume_does_not_rerun_a_completed_pre_command(tmp_path: Path, monkeypatch) -> None:
    """-resume keeps the preparation a dead attempt already completed."""
    seen: list[dict] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")
    counter = tmp_path / "counter.txt"
    step = make_step(
        kind="repair",
        parent_run_id="run-parent",
        pre_commands=(
            (
                sys.executable,
                "-c",
                "import pathlib;"
                f" p = pathlib.Path({str(counter)!r});"
                " p.write_text((p.read_text() if p.exists() else '') + 'x')",
            ),
        ),
    )
    work_dir = tmp_path / "work"

    first = run_step(runner, work_dir, step=step)
    second = runner.run(
        step,
        {"in": "/data/s.fastq"},
        CancellationToken(),
        run_id="run-2",
        work_dir=work_dir,
        resume=True,
    )

    assert first.state is RunState.SUCCEEDED
    assert second.state is RunState.SUCCEEDED
    assert counter.read_text(encoding="utf-8") == "x"  # prepared once, not twice
    assert (work_dir / "pre_commands.done").is_file()
    assert len(seen) == 2


def test_a_pre_command_that_hangs_is_a_bounded_failure(tmp_path: Path, monkeypatch) -> None:
    seen: list[dict] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    runner = NextflowStepRunner(
        FakeRegistry(),
        NextflowConfig(work_dir=str(tmp_path / "nf"), profile="docker", pre_command_timeout_s=0.2),
        session_id="s1",
    )
    step = make_step(
        kind="repair",
        parent_run_id="run-parent",
        pre_commands=((sys.executable, "-c", "import time; time.sleep(30)"),),
    )

    result = run_step(runner, tmp_path / "work", step=step)

    assert result.state is RunState.FAILED
    assert result.error_code == "pre_command_failed"
    assert "timed out" in (result.error or "")
    assert seen == []


# --- #plan-31: the step's children get the allowlist, not the server env -------


def test_a_step_pre_command_uses_the_same_secret_free_env_as_nextflow(
    tmp_path: Path, monkeypatch
) -> None:
    """A REPAIR pre-command gets the allowlist plus the step env, no secrets."""
    record = tmp_path / "pre-env.txt"
    dump_env = (
        "import os, pathlib; "
        f"pathlib.Path({str(record)!r}).write_text("
        "'\\n'.join(f'{k}={v}' for k, v in sorted(os.environ.items())))"
    )
    env_root = tmp_path / "envs"
    env_dir = env_root / "bio-tools"
    (env_dir / "bin").mkdir(parents=True)
    seen: list[dict] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen=seen))
    monkeypatch.setenv("AUDIT_SECRET_TOKEN", "pre-canary")
    monkeypatch.setenv("OPENAI_API_KEY", "pre-key-canary")
    monkeypatch.setenv("NXF_PRE_FLAG", "pre-kept")
    runner = NextflowStepRunner(
        FakeRegistry(), config(tmp_path), session_id="s1", env_root=env_root
    )
    step = make_step(
        kind="repair",
        parent_run_id="run-parent",
        env="bio-tools",
        pre_commands=((sys.executable, "-c", dump_env),),
    )

    result = run_step(runner, tmp_path / "work", step=step)

    assert result.state is RunState.SUCCEEDED, result.error
    child = dict(
        line.split("=", 1)
        for line in record.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    for name in ("AUDIT_SECRET_TOKEN", "OPENAI_API_KEY"):
        assert name not in child, f"{name} leaked into the pre-command env"
    assert child["NXF_PRE_FLAG"] == "pre-kept"
    assert child["PATH"].startswith(f"{env_dir / 'bin'}{os.pathsep}")
    assert child["CONDA_PREFIX"] == str(env_dir)
    launch_env = seen[0]["launch_env"]
    assert isinstance(launch_env, dict), "run_pipeline received no explicit env mapping"
    assert "AUDIT_SECRET_TOKEN" not in launch_env
    assert launch_env["CONDA_PREFIX"] == str(env_dir)
