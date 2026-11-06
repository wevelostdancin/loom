"""Orphan-safe cancellation: kill a Nextflow run by its durable launch record.

The tests start real local processes in their own session. They are detached
(fork + setsid) so they are not children of the test process: a killed process
is reaped by init, which is exactly the restart case cancel_work_dir exists for.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from loom.execution import nextflow_runner
from loom.execution.nextflow_runner import cancel_work_dir

pytestmark = pytest.mark.skipif(
    not hasattr(os, "killpg"), reason="process groups are unsupported on this platform"
)

SLEEP = "import time; time.sleep(300)"


def spawn_detached(script: str) -> int:
    """Start a session-leader process that is not a child of the test."""
    code = (
        "import os, sys\n"
        "pid = os.fork()\n"
        "if pid:\n"
        "    print(pid, flush=True)\n"
        "    sys.exit(0)\n"
        "os.setsid()\n" + script + "\n"
    )
    launcher = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        line = (launcher.stdout.readline() or "").strip()
        launcher.wait(timeout=10)
    finally:
        launcher.stdout.close()
    return int(line)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_dead(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.02)
    return not alive(pid)


def kill_quiet(pid: int) -> None:
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)
    wait_dead(pid, timeout=10)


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


def write_launch(
    work_dir: Path,
    pid: int,
    *,
    start_time: str | None = None,
    cmdline: str | None = None,
    run_id: str = "run-1",
    legacy_pid: bool = False,
) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    if legacy_pid:
        (work_dir / "nextflow.pid").write_text(str(pid), encoding="utf-8")
    payload = {
        "run_id": run_id,
        "pid": pid,
        "start_time": (
            nextflow_runner.process_start_time(pid) if start_time is None else start_time
        ),
        "cmdline": nextflow_runner.process_cmdline(pid) if cmdline is None else cmdline,
    }
    (work_dir / "launch.json").write_text(json.dumps(payload), encoding="utf-8")
    (work_dir / "launch.lock").write_text("", encoding="utf-8")


def test_cancel_works_from_launch_json_without_the_legacy_pid(tmp_path: Path, attributed) -> None:
    pid = spawn_detached(SLEEP)
    work_dir = tmp_path / "work"
    write_launch(work_dir, pid)  # no nextflow.pid: the durable record is enough

    assert cancel_work_dir(work_dir, grace_s=0.2) is True
    assert wait_dead(pid)
    assert not (work_dir / "launch.json").exists()
    assert not (work_dir / "launch.lock").exists()


def test_cancel_escalates_to_sigkill_when_sigterm_is_handled(tmp_path: Path, attributed) -> None:
    ready = tmp_path / "ready"
    marker = tmp_path / "term"
    script = (
        "import pathlib, signal, time;"
        f" signal.signal(signal.SIGTERM, lambda *a: pathlib.Path({str(marker)!r}).write_text('term'));"
        f" pathlib.Path({str(ready)!r}).write_text('ready');"
        " time.sleep(300)"
    )
    pid = spawn_detached(script)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not ready.exists():
        time.sleep(0.01)
    assert ready.exists(), "the fake process never installed its SIGTERM handler"
    work_dir = tmp_path / "work"
    write_launch(work_dir, pid)
    started = time.monotonic()

    assert cancel_work_dir(work_dir, grace_s=0.2) is True
    elapsed = time.monotonic() - started

    assert marker.exists(), "SIGTERM was never delivered"
    assert wait_dead(pid), "the process survived SIGKILL"
    assert elapsed >= 0.2


def test_missing_metadata_is_a_safe_noop(tmp_path: Path) -> None:
    assert cancel_work_dir(tmp_path / "empty") is False


def test_unparseable_metadata_is_a_safe_noop(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / "launch.json").write_text("{not json", encoding="utf-8")

    assert cancel_work_dir(work_dir) is False
    # HITL: an unreadable record is never a reason to delete the evidence.
    assert (work_dir / "launch.json").exists()


def test_a_recycled_pid_is_not_killed(tmp_path: Path, attributed) -> None:
    pid = spawn_detached(SLEEP)
    try:
        work_dir = tmp_path / "work"
        write_launch(work_dir, pid, start_time="Thu Jan  1 00:00:00 1970")

        assert cancel_work_dir(work_dir) is False
        assert alive(pid)
    finally:
        kill_quiet(pid)


def test_a_foreign_command_line_is_not_killed(tmp_path: Path, attributed, monkeypatch) -> None:
    monkeypatch.setattr(
        "loom.execution.nextflow_runner.process_cmdline",
        lambda pid: "python -c import time; time.sleep(300)",
    )
    pid = spawn_detached(SLEEP)
    try:
        work_dir = tmp_path / "work"
        write_launch(work_dir, pid, cmdline="python -c import time; time.sleep(300)")

        assert cancel_work_dir(work_dir) is False
        assert alive(pid)
    finally:
        kill_quiet(pid)


def test_an_unattributable_live_pid_is_not_killed_and_keeps_its_record(
    tmp_path: Path, attributed
) -> None:
    pid = spawn_detached(SLEEP)
    try:
        work_dir = tmp_path / "work"
        write_launch(work_dir, pid, start_time="", cmdline="")

        assert cancel_work_dir(work_dir) is False
        assert alive(pid)
        # Recovery needs the only record of this live process.
        assert (work_dir / "launch.json").exists()
        assert (work_dir / "launch.lock").exists()
    finally:
        kill_quiet(pid)


def test_a_dead_pid_is_a_safe_noop(tmp_path: Path, monkeypatch) -> None:
    # 999999 can be a live pid on Linux: pin liveness instead of guessing a pid.
    monkeypatch.setattr("loom.execution.nextflow_runner._pid_alive", lambda pid: False)
    work_dir = tmp_path / "work"
    write_launch(work_dir, 999999)

    assert cancel_work_dir(work_dir) is False
    assert not (work_dir / "launch.json").exists()


def test_a_foreign_run_id_is_refused(tmp_path: Path, attributed) -> None:
    pid = spawn_detached(SLEEP)
    try:
        work_dir = tmp_path / "work"
        write_launch(work_dir, pid, run_id="run-1")

        assert cancel_work_dir(work_dir, expected_run_id="run-2") is False
        assert alive(pid)
        assert (work_dir / "launch.json").exists()
    finally:
        kill_quiet(pid)


def test_the_record_survives_when_the_process_cannot_be_killed(
    tmp_path: Path, attributed, monkeypatch
) -> None:
    monkeypatch.setattr("loom.execution.nextflow_runner._launch_liveness", lambda meta: "live")
    monkeypatch.setattr("loom.execution.nextflow_runner._wait_until_dead", lambda *a: False)
    monkeypatch.setattr("os.getpgid", lambda pid: pid)
    monkeypatch.setattr("os.killpg", lambda pgid, sig: None)
    work_dir = tmp_path / "work"
    write_launch(work_dir, os.getpid())

    assert cancel_work_dir(work_dir, grace_s=0.1) is False
    assert (work_dir / "launch.json").exists()
    assert (work_dir / "launch.lock").exists()


def test_cleanup_is_idempotent(tmp_path: Path, attributed) -> None:
    pid = spawn_detached(SLEEP)
    work_dir = tmp_path / "work"
    write_launch(work_dir, pid)

    assert cancel_work_dir(work_dir, grace_s=0.2) is True
    assert wait_dead(pid)
    assert cancel_work_dir(work_dir) is False


def test_a_launcher_that_execs_java_stays_live(tmp_path: Path, attributed, monkeypatch) -> None:
    # nextflow's launcher execs java: the command line legitimately changes,
    # the start time does not. A different cmdline must not mark the run dead.
    monkeypatch.setattr(
        "loom.execution.nextflow_runner.process_cmdline",
        lambda pid: "java -cp nextflow.jar nextflow.cli.Launcher run demo.nf",
    )
    pid = spawn_detached(SLEEP)
    work_dir = tmp_path / "work"
    write_launch(work_dir, pid, cmdline="bash /opt/nextflow run demo.nf")

    assert cancel_work_dir(work_dir, grace_s=0.2) is True
    assert wait_dead(pid)


def test_an_unknown_liveness_is_not_proof_of_death(tmp_path: Path, attributed, monkeypatch) -> None:
    calls = {"n": 0}

    def liveness(meta) -> str:
        calls["n"] += 1
        return "live" if calls["n"] == 1 else "unknown"

    monkeypatch.setattr("loom.execution.nextflow_runner._launch_liveness", liveness)
    monkeypatch.setattr("loom.execution.nextflow_runner._KILL_TIMEOUT_S", 0.1)
    monkeypatch.setattr("os.getpgid", lambda pid: pid)
    monkeypatch.setattr("os.killpg", lambda pgid, sig: None)
    work_dir = tmp_path / "work"
    write_launch(work_dir, os.getpid())

    assert cancel_work_dir(work_dir, grace_s=0.1) is False
    assert (work_dir / "launch.json").exists()
    assert (work_dir / "launch.lock").exists()


def probe_identity(monkeypatch, tmp_path: Path, pid: int) -> tuple[str, str]:
    """Read a live pid's real identity with the real product probes.

    Linux answers from /proc; macOS answers from `ps -o lstart=` and
    `ps -o command=`. A sandboxed test runner can deny exec of the setuid
    /bin/ps, which would leave both probes unattributable and hide the bug this
    test exists for. Only in that case a PATH shim stands in for the OS tool, so
    the product probe layer (subprocess + parsing), the liveness classification
    and the cancel path still run for real against a real live pid. Wherever the
    real tool answers, the shim is never installed.
    """
    start = nextflow_runner.process_start_time(pid)
    cmdline = nextflow_runner.process_cmdline(pid)
    if start and cmdline:
        return start, cmdline
    shim_dir = tmp_path / "os-shim"
    shim_dir.mkdir()
    shim = shim_dir / "ps"
    shim.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *lstart=*) echo "shim-start-time" ;;\n'
        '  *command=*) echo "python -c import time; time.sleep(300)" ;;\n'
        "  *) exit 1 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ['PATH']}")
    start = nextflow_runner.process_start_time(pid)
    cmdline = nextflow_runner.process_cmdline(pid)
    assert start and cmdline, "the OS probe could not answer even with the shim"
    return start, cmdline


def test_a_live_pid_with_a_real_cmdline_that_lacks_nextflow_is_unknown(
    tmp_path: Path, monkeypatch
) -> None:
    # The start time is the only exec-stable identity: the launcher execs java,
    # so the command line legitimately stops looking like nextflow, and a probe
    # can even truncate it. None of that may turn a proven-live run into "dead".
    pid = spawn_detached(SLEEP)
    try:
        start_time, cmdline = probe_identity(monkeypatch, tmp_path, pid)
        assert start_time, "the real start-time probe must answer for a live pid"
        assert "nextflow" not in cmdline.lower()
        # The probe is exec-stable: a second look returns the same identity.
        assert nextflow_runner.process_start_time(pid) == start_time

        meta = {"pid": pid, "start_time": start_time, "cmdline": cmdline}
        # Identity is proven by the start time; the cmdline cannot veto it.
        assert nextflow_runner._launch_liveness(meta) == "unknown"

        work_dir = tmp_path / "work"
        write_launch(work_dir, pid, start_time=start_time, cmdline=cmdline)

        assert cancel_work_dir(work_dir, grace_s=0.2) is False
        assert alive(pid)
        # The only record of a live run must survive the refusal.
        assert (work_dir / "launch.json").exists()
        assert (work_dir / "launch.lock").exists()
    finally:
        kill_quiet(pid)


def test_the_start_time_probe_pins_timezone_and_locale(monkeypatch) -> None:
    # launch.json is compared after a restart, possibly under another TZ or
    # locale: an unpinned "ps -o lstart=" string would mismatch, the live run
    # would be judged dead and its only record deleted without a signal.
    captured: dict = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(args, 0, stdout="Thu Nov  6 10:00:00 2026\n", stderr="")

    class NoProc:
        @staticmethod
        def read_text(*args, **kwargs) -> str:
            raise OSError("no /proc on this platform")

    monkeypatch.setattr("loom.execution.nextflow_runner.Path", lambda path: NoProc())
    monkeypatch.setattr("loom.execution.nextflow_runner.subprocess.run", fake_run)

    assert nextflow_runner.process_start_time(os.getpid()) == "Thu Nov  6 10:00:00 2026"
    env = captured["env"]
    assert env is not None, "the probe must pin the environment it formats the time in"
    assert env["TZ"] == "UTC"
    assert env["LC_ALL"] == "C"
    # Merged over os.environ, not replaced: the probe still finds ps.
    assert env.get("PATH") == os.environ.get("PATH")

    def failing_run(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="ps: no such process")

    monkeypatch.setattr("loom.execution.nextflow_runner.subprocess.run", failing_run)
    assert nextflow_runner.process_start_time(os.getpid()) is None
