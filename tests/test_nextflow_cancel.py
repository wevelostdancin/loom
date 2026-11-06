"""Orphan-safe cancellation: kill a Nextflow run by its durable launch record.

The tests start real local processes in their own session, so process-group
semantics (SIGTERM first, SIGKILL escalation) are exercised for real.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from loom.execution.nextflow_runner import cancel_work_dir, process_start_time

pytestmark = pytest.mark.skipif(
    not hasattr(os, "killpg"), reason="process groups are unsupported on this platform"
)

SLEEP = "import time; time.sleep(300)"
IGNORE_TERM = (
    "import pathlib, signal, sys, time;"
    " signal.signal(signal.SIGTERM, signal.SIG_IGN);"
    " pathlib.Path(sys.argv[1]).write_text('ready');"
    " time.sleep(300)"
)


@pytest.fixture
def attributed(monkeypatch) -> None:
    """Pin the OS probes: ps/proc may be unavailable in the test sandbox."""
    monkeypatch.setattr(
        "loom.execution.nextflow_runner.process_cmdline",
        lambda pid: "nextflow run demo.nf",
    )
    monkeypatch.setattr(
        "loom.execution.nextflow_runner.process_start_time", lambda pid: "start-now"
    )


def spawn(script: str, *extra: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", script, *extra], start_new_session=True)


def write_launch(
    work_dir: Path,
    pid: int,
    *,
    start_time: str | None = None,
    run_id: str = "run-1",
) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "nextflow.pid").write_text(str(pid), encoding="utf-8")
    payload = {
        "run_id": run_id,
        "pid": pid,
        "start_time": start_time if start_time is not None else process_start_time(pid),
    }
    (work_dir / "launch.json").write_text(json.dumps(payload), encoding="utf-8")
    (work_dir / "launch.lock").write_text("", encoding="utf-8")


def kill(process: subprocess.Popen[bytes]) -> None:
    with pytest.raises(subprocess.TimeoutExpired):
        process.wait(timeout=0)
    process.kill()
    process.wait(timeout=10)


def test_cancel_work_dir_kills_the_process_group(tmp_path: Path, attributed, monkeypatch) -> None:
    monkeypatch.setattr("loom.execution.nextflow_runner._KILL_TIMEOUT_S", 0.2)
    process = spawn(SLEEP, "nextflow-fake")
    work_dir = tmp_path / "work"
    write_launch(work_dir, process.pid)

    assert cancel_work_dir(work_dir, grace_s=0.2) is True
    assert process.poll() is not None
    assert not (work_dir / "launch.json").exists()
    assert not (work_dir / "launch.lock").exists()


def test_cancel_escalates_to_sigkill_when_sigterm_is_ignored(
    tmp_path: Path, attributed, monkeypatch
) -> None:
    monkeypatch.setattr("loom.execution.nextflow_runner._KILL_TIMEOUT_S", 0.2)
    marker = tmp_path / "ready"
    process = spawn(IGNORE_TERM, str(marker))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not marker.exists():
        time.sleep(0.01)
    assert marker.exists(), "the fake process never installed its SIGTERM handler"
    work_dir = tmp_path / "work"
    write_launch(work_dir, process.pid)
    started = time.monotonic()

    assert cancel_work_dir(work_dir, grace_s=0.2) is True
    elapsed = time.monotonic() - started

    assert elapsed < 15
    assert process.poll() is not None
    assert process.returncode == -signal.SIGKILL


def test_missing_metadata_is_a_safe_noop(tmp_path: Path) -> None:
    assert cancel_work_dir(tmp_path / "empty") is False


def test_unparseable_metadata_is_a_safe_noop(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "launch.json").write_text("{not json", encoding="utf-8")

    assert cancel_work_dir(work_dir) is False


def test_a_recycled_pid_is_not_killed(tmp_path: Path, attributed) -> None:
    process = spawn(SLEEP, "nextflow-fake")
    try:
        work_dir = tmp_path / "work"
        write_launch(work_dir, process.pid, start_time="Thu Jan  1 00:00:00 1970")

        assert cancel_work_dir(work_dir) is False
        assert process.poll() is None
    finally:
        kill(process)


def test_a_foreign_command_line_is_not_killed(tmp_path: Path, attributed, monkeypatch) -> None:
    monkeypatch.setattr(
        "loom.execution.nextflow_runner.process_cmdline",
        lambda pid: "python -c import time; time.sleep(300)",
    )
    process = spawn(SLEEP)  # no "nextflow" in the command line
    try:
        work_dir = tmp_path / "work"
        write_launch(work_dir, process.pid)

        assert cancel_work_dir(work_dir) is False
        assert process.poll() is None
    finally:
        kill(process)


def test_a_dead_pid_is_a_safe_noop(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    write_launch(work_dir, 999999)

    assert cancel_work_dir(work_dir) is False
    assert not (work_dir / "launch.json").exists()


def test_cleanup_is_idempotent(tmp_path: Path, attributed, monkeypatch) -> None:
    monkeypatch.setattr("loom.execution.nextflow_runner._KILL_TIMEOUT_S", 0.2)
    process = spawn(SLEEP, "nextflow-fake")
    work_dir = tmp_path / "work"
    write_launch(work_dir, process.pid)

    assert cancel_work_dir(work_dir, grace_s=0.2) is True
    assert process.poll() is not None
    assert cancel_work_dir(work_dir) is False
