"""Durable background jobs: a persistent log, an on-disk manifest and recovery.

The mini registry stays process-local unless a log_dir is supplied (backwards
compatibility: the temp file is still removed when the job ends). With a
log_dir the full stdout/stderr survives the process, status()/tail() can read
more than the in-memory tail, and a restart can recover the records — a job the
manifest still calls "running" is reported as "orphaned", never as "done".
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

import loom.agent.jobs as jobs_module
from loom.agent.jobs import JobRecord, JobRegistry, notify_job_done
from loom.store import SessionStore


def wait_for_status(jobs: JobRegistry, job_id: str, *, deadline_s: float = 10) -> dict:
    """Poll one job until it leaves 'running' (the waiter thread flips it)."""
    limit = time.time() + deadline_s
    while time.time() < limit:
        status = jobs.status(job_id)
        assert status is not None
        if status["status"] != "running":
            return status
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} is still running")


def make_store(tmp_path: Path) -> SessionStore:
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("s1", source="test", task_text="x", mode="explore", runtime="agent")
    return store


def test_a_durable_job_keeps_its_full_log_on_disk(tmp_path: Path) -> None:
    """With log_dir the whole log stays at <log_dir>/<job_id>.log after the job ends."""
    log_dir = tmp_path / "logs"
    jobs = JobRegistry(log_dir=log_dir)

    started = jobs.start(
        session_id=None, command="echo first; echo second", cwd=tmp_path, timeout_s=10
    )
    status = wait_for_status(jobs, started.job_id)

    log_path = Path(status["log_path"] or "")
    assert log_path == (log_dir / f"{started.job_id}.log").resolve()
    assert log_path.is_file(), "the durable log must not be deleted when the job ends"
    text = log_path.read_text(encoding="utf-8")
    assert "first" in text and "second" in text
    assert jobs.get(started.job_id).log_path == str(log_path)


def test_without_log_dir_the_temp_log_is_still_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Backwards compatibility: no log_dir keeps the temp file + deletion behaviour."""
    created: list[Path] = []

    def fake_mkstemp(*, prefix: str, suffix: str) -> tuple[int, str]:
        path = tmp_path / f"{prefix}compat{suffix}"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        created.append(path)
        return descriptor, str(path)

    monkeypatch.setattr(jobs_module.tempfile, "mkstemp", fake_mkstemp)
    jobs = JobRegistry()

    started = jobs.start(session_id=None, command="echo legacy", cwd=tmp_path, timeout_s=10)
    status = wait_for_status(jobs, started.job_id)

    assert created, "the legacy mode must still use a temp file"
    assert not created[0].exists(), "the legacy mode must still remove the temp log"
    assert status["log_path"] is None
    assert jobs.get(started.job_id).log_path is None
    assert "legacy" in status["output_tail"], "the in-memory tail stays the fallback"


def test_tail_reads_the_persisted_file_beyond_the_memory_tail(tmp_path: Path) -> None:
    """tail() serves more than OUTPUT_TAIL_CHARS from the durable file."""
    log_dir = tmp_path / "logs"
    jobs = JobRegistry(log_dir=log_dir)
    command = "printf 'a%.0s' $(seq 1 6000); echo; echo tail-marker"

    started = jobs.start(session_id=None, command=command, cwd=tmp_path, timeout_s=30)
    wait_for_status(jobs, started.job_id)

    assert len(jobs.get(started.job_id).output_tail) <= jobs_module.OUTPUT_TAIL_CHARS
    whole = jobs.tail(started.job_id, limit=8000)
    assert whole is not None
    assert len(whole) > jobs_module.OUTPUT_TAIL_CHARS
    assert "tail-marker" in whole
    short = jobs.tail(started.job_id, limit=10)
    assert short is not None and "marker" in short
    assert whole.endswith(short), "a smaller limit is the suffix of the larger one"
    assert jobs.tail("unknown-job") is None


def test_recover_turns_a_running_job_into_orphaned(tmp_path: Path) -> None:
    """A manifest entry still marked running belongs to a dead process: orphaned."""
    log_dir = tmp_path / "logs"
    jobs = JobRegistry(log_dir=log_dir)

    started = jobs.start(session_id="s1", command="sleep 3", cwd=tmp_path, timeout_s=30)
    manifest = json.loads((log_dir / "jobs.json").read_text(encoding="utf-8"))
    assert manifest["jobs"][0]["status"] == "running"

    recovered = JobRegistry.recover(log_dir)

    assert [record.job_id for record in recovered] == [started.job_id]
    assert recovered[0].status == "orphaned"
    assert recovered[0].log_path == str((log_dir / f"{started.job_id}.log").resolve())


def test_recover_keeps_a_finished_job_done(tmp_path: Path) -> None:
    """The manifest of a finished job recovers its real outcome, not 'orphaned'."""
    log_dir = tmp_path / "logs"
    jobs = JobRegistry(log_dir=log_dir)

    started = jobs.start(session_id="s1", command="echo hi", cwd=tmp_path, timeout_s=10)
    wait_for_status(jobs, started.job_id)

    recovered = JobRegistry.recover(log_dir)

    assert len(recovered) == 1
    record = recovered[0]
    assert record.job_id == started.job_id
    assert record.status == "done"
    assert record.exit_code == 0
    assert record.session_id == "s1"
    assert "hi" in record.output_tail
    assert record.finished_at is not None
    assert record.log_path is not None


def test_the_manifest_is_replaced_atomically(tmp_path: Path) -> None:
    """A reader never sees a half-written manifest; no temp file is left behind."""
    log_dir = tmp_path / "logs"
    jobs = JobRegistry(log_dir=log_dir)

    started = jobs.start(session_id=None, command="echo ok", cwd=tmp_path, timeout_s=10)
    wait_for_status(jobs, started.job_id)

    assert {path.name for path in log_dir.iterdir()} == {
        "jobs.json",
        f"{started.job_id}.log",
    }
    manifest = json.loads((log_dir / "jobs.json").read_text(encoding="utf-8"))
    assert manifest["version"] == 1
    entry = manifest["jobs"][0]
    assert entry["job_id"] == started.job_id
    assert entry["status"] == "done"
    assert entry["log_path"] == str((log_dir / f"{started.job_id}.log").resolve())


def test_recover_without_a_manifest_returns_nothing(tmp_path: Path) -> None:
    """A fresh (or wiped) log dir is not an error: there is nothing to recover."""
    log_dir = tmp_path / "logs"
    log_dir.mkdir()

    assert JobRegistry.recover(log_dir) == []


def test_recover_tolerates_a_corrupt_manifest(tmp_path: Path) -> None:
    """A truncated manifest must not crash startup."""
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "jobs.json").write_text("{not json", encoding="utf-8")

    assert JobRegistry.recover(log_dir) == []


def test_notify_job_done_carries_the_log_path(tmp_path: Path) -> None:
    """The Inbox payload points at the durable log, without changing the store API."""
    store = make_store(tmp_path)
    job = JobRecord(
        job_id="j1",
        session_id="s1",
        command="echo hi",
        cwd=str(tmp_path),
        started_at="2026-01-01T00:00:00+00:00",
        status="done",
        exit_code=0,
        finished_at="2026-01-01T00:00:01+00:00",
        log_path="/tmp/j1.log",
    )

    notify_job_done(store, job)

    notices = [item for item in store.list_hitl_inbox() if item["pending_type"] == "job_done"]
    assert len(notices) == 1
    payload = json.loads(notices[0]["pending_content"])
    assert payload["job_id"] == "j1"
    assert payload["log_path"] == "/tmp/j1.log"


def test_on_finished_fires_after_on_done_even_when_on_done_raises(tmp_path: Path) -> None:
    """on_finished is a separate wake-up hook: a broken on_done must not silence it."""
    events: list[tuple[str, str]] = []

    def on_done(job: JobRecord) -> None:
        events.append(("done", job.status))
        raise RuntimeError("journal is down")

    def on_finished(job: JobRecord) -> None:
        events.append(("finished", job.status))

    jobs = JobRegistry(on_done=on_done, on_finished=on_finished)

    started = jobs.start(session_id=None, command="echo hi", cwd=tmp_path, timeout_s=10)
    wait_for_status(jobs, started.job_id)

    # The status flips before the waiter thread runs the completion hooks; wait
    # for both hook events instead of racing them.
    deadline = time.time() + 10
    while len(events) < 2 and time.time() < deadline:
        time.sleep(0.02)

    assert events == [("done", "done"), ("finished", "done")]


def test_durable_mode_does_not_change_the_concurrency_cap(tmp_path: Path) -> None:
    """The cap stays a registry-level fact in both modes."""
    jobs = JobRegistry(log_dir=tmp_path / "logs", max_jobs=1)
    first = jobs.start(session_id=None, command="sleep 2", cwd=tmp_path, timeout_s=30)

    with pytest.raises(jobs_module.JobLimitError):
        jobs.start(session_id=None, command="sleep 2", cwd=tmp_path, timeout_s=30)

    assert jobs.get(first.job_id) is not None
