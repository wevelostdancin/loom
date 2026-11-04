"""Background pipeline launcher used by the run_pipeline tool (§6)."""

from __future__ import annotations

import time
from pathlib import Path

from loom.agent.launcher import ThreadedLauncher


def wait_done(launcher: ThreadedLauncher, run_id: str, timeout: float = 2.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = launcher.status(run_id).status
        if status != "running":
            return status
        time.sleep(0.01)
    return "timeout"


def test_launch_runs_the_worker_in_the_background() -> None:
    seen: list[tuple[str, dict, dict]] = []

    def worker(run_id, pipeline, params, inputs):
        seen.append((pipeline, dict(params), dict(inputs)))
        time.sleep(0.03)
        return 0, "assembled"

    launcher = ThreadedLauncher(worker)
    run_id = launcher.launch("bacass", {"assembler": "unicycler"}, {})

    assert launcher.status(run_id).status == "running"
    assert wait_done(launcher, run_id) == "done"
    state = launcher.status(run_id)
    assert state.exit_code == 0
    assert "assembled" in launcher.logs(run_id)
    assert seen == [("bacass", {"assembler": "unicycler"}, {})]


def test_a_failing_worker_is_a_failed_run_not_a_crash() -> None:
    def worker(run_id, pipeline, params, inputs):
        raise RuntimeError("no docker")

    launcher = ThreadedLauncher(worker)
    run_id = launcher.launch("bacass", {}, {})

    assert wait_done(launcher, run_id) == "failed"
    assert "no docker" in (launcher.status(run_id).error or "")


def test_unknown_run_id_is_reported(tmp_path: Path) -> None:
    launcher = ThreadedLauncher(lambda *args: (0, ""))

    assert launcher.status("missing") is None
    assert launcher.logs("missing") == ""
