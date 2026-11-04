"""The real Nextflow launcher behind the agent's pipeline tools (§6).

No real Nextflow here: the launch function is replaced by a fake "nextflow"
subprocess, so waiting, log collection and process-group cancellation are
exercised for real while the suite stays in milliseconds.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from loom.agent.launcher import ThreadedLauncher
from loom.agent.nextflow_worker import NextflowLauncher, build_pipeline_launcher
from loom.core.config import LoomConfig
from loom.runner.nextflow import RunHandle

ROOT = Path(__file__).resolve().parents[1]

#: One fake launch: write the declared outputs, then run this script.
SUCCESS_SCRIPT = "print('fake nextflow: all processes done'); raise SystemExit(0)"
FAILURE_SCRIPT = "print('fake nextflow: task failed'); raise SystemExit(3)"
HANG_SCRIPT = "import time; print('fake nextflow: running'); time.sleep(60)"


def make_config(tmp_path: Path, **overrides: Any) -> LoomConfig:
    return LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        artifact_root=str(tmp_path / "runs"),
        agent_loop=True,
        agent_mode="auto",
        **overrides,
    )


def fake_runner(script: str, outputs: dict[str, str] | None = None):
    """A runner look-alike: a real subprocess, the declared files on disk."""

    def run(request, config, *, run_id: str, work_dir, resume: bool) -> RunHandle:
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        for relative, body in (outputs or {}).items():
            target = work_dir / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body, encoding="utf-8")
        log = (work_dir / "runner.log").open("w", encoding="utf-8")
        try:
            process = subprocess.Popen(
                [sys.executable, "-c", textwrap.dedent(script)],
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
            command=["nextflow", "run", "fake.nf"],
            process=process,
        )

    return run


def wait_status(launcher: ThreadedLauncher, run_id: str, timeout: float = 10.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = launcher.status(run_id)
        assert state is not None
        if state.status != "running":
            return state.status
        time.sleep(0.01)
    return "timeout"


def test_a_successful_run_reports_done_with_the_results_in_the_logs(tmp_path: Path) -> None:
    launcher = NextflowLauncher(
        make_config(tmp_path),
        work_root=tmp_path / "work",
        runner=fake_runner(
            SUCCESS_SCRIPT,
            {"results/qc/summary.tsv": "sample\tq30_fraction\nEC1\t0.99\n"},
        ),
    )

    run_id = launcher.launch("fastq-qc-local", {}, {})
    assert wait_status(launcher, run_id) == "done"

    state = launcher.status(run_id)
    assert state is not None and state.exit_code == 0
    logs = launcher.logs(run_id)
    assert "fake nextflow: all processes done" in logs
    # The agent cannot read the work dir: the declared outputs are inlined.
    assert "q30_fraction" in logs and "EC1" in logs


def test_a_failing_run_reports_the_exit_code(tmp_path: Path) -> None:
    launcher = NextflowLauncher(
        make_config(tmp_path), work_root=tmp_path / "work", runner=fake_runner(FAILURE_SCRIPT)
    )

    run_id = launcher.launch("fastq-qc-local", {}, {})
    assert wait_status(launcher, run_id) == "failed"
    state = launcher.status(run_id)
    assert state is not None and state.exit_code == 3


def test_an_unknown_pipeline_fails_at_launch_not_in_the_background(tmp_path: Path) -> None:
    launcher = NextflowLauncher(make_config(tmp_path), work_root=tmp_path / "work")

    with pytest.raises(KeyError):
        launcher.launch("ghost-pipeline", {}, {})


def test_a_runner_crash_is_a_failed_run_not_a_thread_leak(tmp_path: Path) -> None:
    def boom(request, config, *, run_id, work_dir, resume):
        raise RuntimeError("nextflow binary not found")

    launcher = NextflowLauncher(make_config(tmp_path), work_root=tmp_path / "work", runner=boom)

    run_id = launcher.launch("fastq-qc-local", {}, {})
    assert wait_status(launcher, run_id) == "failed"
    state = launcher.status(run_id)
    assert state is not None and "nextflow binary not found" in (state.error or "")


def test_cancel_sends_sigterm_to_the_process_group(tmp_path: Path) -> None:
    launcher = NextflowLauncher(
        make_config(tmp_path), work_root=tmp_path / "work", runner=fake_runner(HANG_SCRIPT)
    )

    run_id = launcher.launch("fastq-qc-local", {}, {})
    time.sleep(0.3)  # let the subprocess start
    launcher.cancel(run_id)

    assert wait_status(launcher, run_id, timeout=15) == "cancelled"
    state = launcher.status(run_id)
    assert state is not None and state.exit_code not in (0, None)

    # A cancel of a finished run is a no-op, not an error.
    launcher.cancel(run_id)


def test_unknown_run_ids_are_reported_like_the_threaded_launcher(tmp_path: Path) -> None:
    launcher = NextflowLauncher(make_config(tmp_path), work_root=tmp_path / "work")

    assert launcher.status("missing") is None
    assert launcher.logs("missing") == ""
    launcher.cancel("missing")  # no-op


TRACE_HEADER = "task_id\tprocess\ttag\tstatus\t%cpu\ttime\tpeak_rss_mib\n"
TRACE_ROW = "1\tFASTQ_TRIM\tEC1\tCOMPLETED\t250.0%\t1.2s\t512.5 MB\n"

#: A fake Nextflow that writes one trace row, then lingers so the poller sees it.
TRACE_SCRIPT = (
    "import pathlib, time\n"
    "trace = pathlib.Path('trace.txt')\n"
    f"trace.write_text({TRACE_HEADER!r})\n"
    "with trace.open('a') as handle:\n"
    f"    handle.write({TRACE_ROW!r})\n"
    "time.sleep(0.3)\n"
    "print('fake nextflow: trace written')\n"
)

#: Same, but the process hangs: a cancel must stop the poller with it.
TRACE_THEN_HANG_SCRIPT = (
    "import pathlib, time\n"
    "trace = pathlib.Path('trace.txt')\n"
    f"trace.write_text({TRACE_HEADER!r})\n"
    "with trace.open('a') as handle:\n"
    f"    handle.write({TRACE_ROW!r})\n"
    "print('fake nextflow: running')\n"
    "time.sleep(60)\n"
)


def wait_for_progress(seen: list[tuple[str, Any]], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not seen:
        time.sleep(0.01)
    assert seen, "no pipeline_progress reached the sink"


def test_the_agent_launcher_tails_the_trace_for_the_owning_session(tmp_path: Path) -> None:
    seen: list[tuple[str, Any]] = []
    launcher = NextflowLauncher(
        make_config(tmp_path),
        work_root=tmp_path / "work",
        runner=fake_runner(TRACE_SCRIPT),
        on_progress=lambda session_id, event: seen.append((session_id, event)),
        trace_interval_s=0.01,
    )

    run_id = launcher.launch_for_session("fastq-qc-local", {}, {}, session_id="s1")
    assert wait_status(launcher, run_id) == "done"

    assert [session for session, _event in seen] == ["s1"]
    event = seen[0][1]
    assert (event.process, event.tag, event.status) == ("FASTQ_TRIM", "EC1", "COMPLETED")
    assert (event.percent_cpu, event.peak_rss, event.elapsed) == (250.0, 512.5, "1.2s")


def test_cancel_stops_the_trace_poller(tmp_path: Path) -> None:
    seen: list[tuple[str, Any]] = []
    launcher = NextflowLauncher(
        make_config(tmp_path),
        work_root=tmp_path / "work",
        runner=fake_runner(TRACE_THEN_HANG_SCRIPT),
        on_progress=lambda session_id, event: seen.append((session_id, event)),
        trace_interval_s=0.01,
    )

    run_id = launcher.launch_for_session("fastq-qc-local", {}, {}, session_id="cancel-session")
    wait_for_progress(seen)
    launcher.cancel(run_id)
    assert wait_status(launcher, run_id, timeout=15) == "cancelled"

    published = len(seen)
    time.sleep(0.2)  # several poll intervals after the cancel
    assert len(seen) == published
    assert not any(
        thread.name == "loom-trace-cancel-session" and thread.is_alive()
        for thread in threading.enumerate()
    )


def test_a_run_shorter_than_the_poll_interval_still_publishes_its_rows(tmp_path: Path) -> None:
    """A 0.3 s run ends before the 5 s poll: its rows are flushed on exit."""
    seen: list[tuple[str, Any]] = []
    launcher = NextflowLauncher(
        make_config(tmp_path),
        work_root=tmp_path / "work",
        runner=fake_runner(TRACE_SCRIPT),
        on_progress=lambda session_id, event: seen.append((session_id, event)),
    )

    run_id = launcher.launch_for_session("fastq-qc-local", {}, {}, session_id="s1")
    assert wait_status(launcher, run_id) == "done"

    assert [event.process for _session, event in seen] == ["FASTQ_TRIM"]


def test_progress_never_crosses_sessions(tmp_path: Path) -> None:
    seen: list[tuple[str, Any]] = []
    launcher = NextflowLauncher(
        make_config(tmp_path),
        work_root=tmp_path / "work",
        runner=fake_runner(TRACE_SCRIPT),
        on_progress=lambda session_id, event: seen.append((session_id, event)),
        trace_interval_s=0.01,
    )

    first = launcher.launch_for_session("fastq-qc-local", {}, {}, session_id="s1")
    second = launcher.launch_for_session("fastq-qc-local", {}, {}, session_id="s2")
    assert wait_status(launcher, first) == "done"
    assert wait_status(launcher, second) == "done"

    assert {session for session, _event in seen} == {"s1", "s2"}
    assert len(seen) == 2  # one trace row per run, each for its own session


def test_the_launcher_without_a_sink_publishes_nothing(tmp_path: Path) -> None:
    launcher = NextflowLauncher(
        make_config(tmp_path), work_root=tmp_path / "work", runner=fake_runner(TRACE_SCRIPT)
    )

    run_id = launcher.launch_for_session("fastq-qc-local", {}, {}, session_id="s1")
    assert wait_status(launcher, run_id) == "done"
    assert launcher._sessions == {}


def test_the_service_routes_agent_progress_to_the_owning_session(tmp_path: Path) -> None:
    from loom.runner.stream import TraceEvent
    from loom.server.runner_service import SessionRunnerService
    from loom.server.store import SessionStore

    config = make_config(tmp_path)
    store = SessionStore(config.db_path)
    launcher = NextflowLauncher(
        config,
        work_root=tmp_path / "work",
        runner=fake_runner(TRACE_SCRIPT),
        trace_interval_s=0.01,
    )
    service = SessionRunnerService(store, config, pipeline_launcher=launcher, trace_interval_s=0.01)
    store.create_session("s1", source="test", mode="explore")
    store.create_session("s2", source="test", mode="explore")
    try:
        assert launcher.on_progress == service._publish_pipeline_progress
        run_id = launcher.launch_for_session("fastq-qc-local", {}, {}, session_id="s1")
        assert wait_status(launcher, run_id) == "done"

        mine = [row for row in store.get_events("s1") if row["kind"] == "pipeline_progress"]
        assert len(mine) == 1
        payload = json.loads(mine[0]["payload"])
        assert payload == {
            "process": "FASTQ_TRIM",
            "tag": "EC1",
            "status": "COMPLETED",
            "percent_cpu": 250.0,
            "peak_rss": 512.5,
            "elapsed": "1.2s",
        }
        assert [row for row in store.get_events("s2") if row["kind"] == "pipeline_progress"] == []

        # A cancelled session never gets late progress for a run that outlives it.
        service.cancel_session("s2")
        service._publish_pipeline_progress(
            "s2",
            TraceEvent(
                process="FASTQ_TRIM",
                tag="",
                status="COMPLETED",
                percent_cpu=None,
                peak_rss=None,
                elapsed="1s",
                raw="",
            ),
        )
        assert [row for row in store.get_events("s2") if row["kind"] == "pipeline_progress"] == []
    finally:
        service.shutdown()
        store.close()


def test_the_launcher_reuses_the_run_map_of_the_threaded_contract(tmp_path: Path) -> None:
    launcher = NextflowLauncher(
        make_config(tmp_path), work_root=tmp_path / "work", runner=fake_runner(SUCCESS_SCRIPT)
    )
    assert launcher.work_root == tmp_path / "work"

    first = launcher.launch("fastq-qc-local", {}, {})
    second = launcher.launch("fastq-trim-local", {}, {})

    assert first != second
    assert wait_status(launcher, first) == "done"
    assert wait_status(launcher, second) == "done"


def test_production_wiring_builds_a_launcher(tmp_path: Path) -> None:
    from loom.server.api import create_app

    config = make_config(tmp_path)
    app = create_app(config)
    try:
        launcher = app.state.service._pipeline_launcher
        assert isinstance(launcher, NextflowLauncher)
        assert launcher.work_root == Path(config.nextflow.work_dir) / "agent"
        assert isinstance(build_pipeline_launcher(config), NextflowLauncher)
    finally:
        app.state.store.close()


def test_the_agent_loop_runs_pipelines_through_the_real_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end agent path: registry -> launcher -> fake nextflow -> report."""
    import re

    from loom.agent.loop import ModelDecision
    from loom.server.runner_service import SessionRunnerService
    from loom.server.store import SessionStore

    config = make_config(tmp_path)
    store = SessionStore(config.db_path)
    launcher = NextflowLauncher(
        config,
        work_root=tmp_path / "work",
        runner=fake_runner(
            SUCCESS_SCRIPT,
            {"results/qc/summary.tsv": "sample\tq30_fraction\nEC1\t0.99\n"},
        ),
    )
    service = SessionRunnerService(store, config, pipeline_launcher=launcher)
    data = tmp_path / "data"
    data.mkdir()
    (data / "EC1_R1.fastq.gz").write_bytes(b"")
    store.create_session(
        "s1", source="test", task_text="посчитай QC", data_dir=str(data), mode="explore"
    )

    def run_id_of(text: str) -> str:
        match = re.search(r"run-[0-9a-f]+", text)
        assert match is not None, text
        return match.group(0)

    step = {"n": 0}

    def decide(observations: list[str]) -> ModelDecision:
        step["n"] += 1
        if step["n"] == 1:
            return ModelDecision(
                thought="QC", tool="run_pipeline", arguments={"pipeline": "fastq-qc-local"}
            )
        if step["n"] == 2:
            return ModelDecision(
                thought="жду",
                tool="wait_run",
                arguments={"run_id": run_id_of(observations[-1]), "timeout_s": 10},
            )
        if step["n"] == 3:
            return ModelDecision(
                thought="логи",
                tool="read_logs",
                arguments={"run_id": run_id_of(observations[-2])},
            )
        return ModelDecision(thought="итог", final="QC готов: Q30 0.99, адаптеров нет")

    monkeypatch.setattr(service, "_build_decider", lambda session_id, task, registry: decide)
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    actions = [row["action"] for row in store.decisions("s1")]
    assert {"run_pipeline", "wait_run", "read_logs", "final"} <= set(actions)
    assert any(state.status == "done" for state in launcher._runs.values())
    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"
    assert {row["kind"] for row in store.get_artifacts("s1")} >= {"report", "ro_crate"}


def test_the_pipeline_guide_names_local_pipelines_and_their_input_keys(tmp_path: Path) -> None:
    """The loop has to know which names and input keys actually run on this host."""
    from loom.server.runner_service import SessionRunnerService
    from loom.server.store import SessionStore

    config = make_config(tmp_path)
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    try:
        guide = service._pipeline_guide()
    finally:
        service.shutdown()
        store.close()

    assert "fastq-trim-local" in guide
    assert "inputs: fastq" in guide
    assert "params: min_quality=20, min_length=50" in guide
    # A remote nf-core pipeline needs images; qc-fastq takes a samplesheet, not
    # a FASTQ folder. Neither may be advertised for the demo.
    assert "bacass" not in guide
    assert "qc-fastq" not in guide


def test_the_agent_prompt_carries_the_profile_card(tmp_path: Path) -> None:
    from loom.server.runner_service import SessionRunnerService
    from loom.server.store import SessionStore

    config = make_config(tmp_path)
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    store.create_session("p1", source="test", mode="explore")
    store.set_fact(
        "p1",
        "profile_report",
        {
            "report": {
                "data_dir": "/data/x",
                "kind": "wgs",
                "layout": "paired",
                "n_samples": 2,
                "read_length": 60,
                "q30_fraction": 0.98,
                "gc_fraction": 0.5,
                "risks": [{"level": "warning", "code": "adapters_present", "message": "adapters"}],
                "summary": ["два образца"],
            }
        },
    )
    try:
        card = service._profile_summary("p1")
        missing = service._profile_summary("nope")
    finally:
        service.shutdown()
        store.close()

    assert card is not None
    assert "образцов: 2" in card and "Q30: 0.98" in card
    assert "adapters_present" in card and "два образца" in card
    assert missing is None
