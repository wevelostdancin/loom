"""Background jobs and the task tools (Task 6a, spec §2.5).

bash(background=true) starts a job and returns its id; read_job polls it;
a finished job pings the Inbox and the journal. The registry is
process-local on purpose — see the module docstring.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

import loom.agent.jobs as jobs_module
from loom.agent.jobs import JobLimitError, JobRegistry, notify_job_done
from loom.agent.tools.base import ToolDispatcher, ToolRegistry
from loom.agent.tools.shell import ShellTools
from loom.agent.tools.tasks import TaskTools
from loom.store import SessionStore


def make_store(tmp_path: Path) -> SessionStore:
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("s1", source="test", task_text="x", mode="explore", runtime="agent")
    return store


def wait_for_status(jobs: JobRegistry, job_id: str, *, deadline_s: float = 10) -> dict:
    """Poll one job until it leaves 'running' (the waiter thread flips it)."""
    limit = time.time() + deadline_s
    while time.time() < limit:
        status = jobs.status(job_id)
        if status["status"] != "running":
            return status
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} is still running")


def test_process_local_jobs_are_documented() -> None:
    """(д) The mini-version limit must be visible where it is implemented."""
    assert "process-local" in jobs_module.__doc__


@pytest.mark.slow
def test_running_for_session_returns_only_live_jobs_of_that_session(tmp_path: Path) -> None:
    """A session's in-flight jobs: never another session's, never a finished one."""
    jobs = JobRegistry()
    first = jobs.start(session_id="s1", command="sleep 1", cwd=tmp_path, timeout_s=30)
    second = jobs.start(session_id="s1", command="sleep 1", cwd=tmp_path, timeout_s=30)
    other = jobs.start(session_id="s2", command="sleep 1", cwd=tmp_path, timeout_s=30)

    running = jobs.running_for_session("s1")
    assert [job.job_id for job in running] == [first.job_id, second.job_id]
    assert [job.job_id for job in jobs.running_for_session("s2")] == [other.job_id]
    assert jobs.running_for_session("s3") == []

    # The result is a snapshot: a caller may keep it without touching the registry.
    running.clear()
    assert len(jobs.running_for_session("s1")) == 2

    for job in (first, second, other):
        wait_for_status(jobs, job.job_id)
    assert jobs.running_for_session("s1") == [], "a finished job is not running any more"


def test_background_bash_returns_a_job_id_and_read_job_polls_it(
    tmp_path: Path,
) -> None:
    """(в) background bash -> job_id; read_job follows it to completion."""
    store = make_store(tmp_path)
    jobs = JobRegistry(on_done=lambda job: notify_job_done(store, job))
    shell = ShellTools(workspace=tmp_path, session_id="s1", jobs=jobs)
    tasks = TaskTools(store=store, session_id="s1", jobs=jobs)

    started = shell.run(
        {"command": "sleep 0.5; echo готово", "cwd": None, "timeout": 30, "background": True}
    )

    assert started.ok
    job_id = started.data["job_id"]
    assert job_id in started.output
    polling = tasks.read_job({"id": job_id})
    assert polling.ok
    assert json.loads(polling.output)["status"] == "running"

    status = wait_for_status(jobs, job_id)

    assert status["status"] == "done"
    assert status["exit_code"] == 0
    assert "готово" in status["output_tail"]
    final = tasks.read_job({"id": job_id})
    assert json.loads(final.output) == status


def test_a_failed_job_reports_its_exit_code(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    jobs = JobRegistry(on_done=lambda job: notify_job_done(store, job))
    shell = ShellTools(workspace=tmp_path, session_id="s1", jobs=jobs)

    started = shell.run({"command": "exit 3", "cwd": None, "timeout": 10, "background": True})

    status = wait_for_status(jobs, started.data["job_id"])
    assert status["status"] == "failed"
    assert status["exit_code"] == 3
    journal = [row for row in store.decisions("s1") if row["action"] == "job_done"]
    assert journal and journal[0]["outcome"] == "error"


def test_a_finished_job_reaches_the_journal_and_the_inbox(tmp_path: Path) -> None:
    """(в) Job completion -> journal row (tool_call/job_done) + Inbox notice."""
    store = make_store(tmp_path)
    jobs = JobRegistry(on_done=lambda job: notify_job_done(store, job))
    shell = ShellTools(workspace=tmp_path, session_id="s1", jobs=jobs)

    started = shell.run({"command": "echo готово", "cwd": None, "timeout": 10, "background": True})
    wait_for_status(jobs, started.data["job_id"])

    journal = [
        row
        for row in store.decisions("s1")
        if row["kind"] == "tool_call" and row["action"] == "job_done"
    ]
    assert len(journal) == 1
    assert journal[0]["tool"] == "bash"
    assert journal[0]["outcome"] == "ok"
    notices = [item for item in store.list_hitl_inbox() if item["pending_type"] == "job_done"]
    assert len(notices) == 1
    payload = json.loads(notices[0]["pending_content"])
    assert payload["job_id"] == started.data["job_id"]
    assert payload["exit_code"] == 0


def test_the_registry_caps_concurrent_jobs_at_eight(tmp_path: Path) -> None:
    jobs = JobRegistry()
    shell = ShellTools(workspace=tmp_path, session_id="s1", jobs=jobs)
    for _ in range(8):
        assert shell.run({"command": "sleep 2", "cwd": None, "timeout": 30, "background": True}).ok

    overflow = shell.run({"command": "sleep 2", "cwd": None, "timeout": 30, "background": True})

    assert not overflow.ok
    assert "8" in (overflow.error or "")


def test_read_job_refuses_an_unknown_id(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    tasks = TaskTools(store=store, session_id="s1", jobs=JobRegistry())

    result = tasks.read_job({"id": "nope"})

    assert not result.ok
    assert "unknown job" in (result.error or "")


def test_todo_write_records_the_session_todo_list(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    tasks = TaskTools(store=store, session_id="s1", jobs=JobRegistry())

    result = tasks.write_todos(
        {
            "items": [
                {"text": "сделать X", "status": "pending"},
                {"text": "сделать Y", "status": "done"},
            ]
        }
    )

    assert result.ok
    assert store.get_fact("s1", "todo_state") == {
        "items": [
            {"text": "сделать X", "status": "pending"},
            {"text": "сделать Y", "status": "done"},
        ]
    }


def test_todo_write_accepts_an_item_in_progress(tmp_path: Path) -> None:
    """An agent that started a step says so: in_progress is a todo status."""
    store = make_store(tmp_path)
    registry = ToolRegistry()
    TaskTools(store=store, session_id="s1", jobs=JobRegistry()).register(registry)

    result = ToolDispatcher().run(
        registry.get("todo_write"),
        {
            "items": [
                {"text": "сделать X", "status": "in_progress"},
                {"text": "сделать Y", "status": "done"},
                {"text": "сделать Z", "status": "pending"},
            ]
        },
    )

    assert result.ok
    assert store.get_fact("s1", "todo_state") == {
        "items": [
            {"text": "сделать X", "status": "in_progress"},
            {"text": "сделать Y", "status": "done"},
            {"text": "сделать Z", "status": "pending"},
        ]
    }
    # The summary counts closed items only: in_progress is not done.
    assert result.summary == "todo_write: 3 items (1 done)"


def test_todo_write_rejects_items_its_schema_refuses(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    registry = ToolRegistry()
    TaskTools(store=store, session_id="s1", jobs=JobRegistry()).register(registry)

    result = ToolDispatcher().run(
        registry.get("todo_write"), {"items": [{"text": "x", "status": "в работе"}]}
    )

    assert not result.ok
    assert result.error_code == "invalid_arguments"


# --- external jobs (async compute) -------------------------------------------


def test_an_external_job_finishes_once_and_fires_both_hooks(tmp_path: Path) -> None:
    """A plan run owns its lifecycle: finish() closes it and fires the hooks."""
    done: list[str] = []
    finished: list[str] = []
    jobs = JobRegistry(
        on_done=lambda job: done.append(job.job_id),
        on_finished=lambda job: finished.append(job.job_id),
    )

    job = jobs.start_external(session_id="s1", label="run_plan p1 rev 1")
    assert job.external and job.status == "running"
    assert jobs.status(job.job_id)["external"] is True

    jobs.finish(job.job_id, exit_code=0, tail="plan p1: succeeded")

    status = jobs.status(job.job_id)
    assert status["status"] == "done"
    assert status["exit_code"] == 0
    assert "succeeded" in status["output_tail"]
    assert done == [job.job_id]
    assert finished == [job.job_id]


def test_finishing_an_external_job_twice_never_wakes_twice(tmp_path: Path) -> None:
    """A late duplicate completion (a retry, a shutdown race) is a no-op."""
    finished: list[str] = []
    jobs = JobRegistry(on_finished=lambda job: finished.append(job.job_id))
    job = jobs.start_external(session_id="s1", label="run_plan p1 rev 1")

    jobs.finish(job.job_id, exit_code=1, tail="boom")
    jobs.finish(job.job_id, exit_code=0, tail="late success")

    status = jobs.status(job.job_id)
    assert status["status"] == "failed"
    assert status["exit_code"] == 1
    assert finished == [job.job_id]


def test_an_external_job_counts_toward_the_concurrency_limit(tmp_path: Path) -> None:
    jobs = JobRegistry(max_jobs=1)
    jobs.start_external(session_id="s1", label="run_plan p1 rev 1")

    with pytest.raises(JobLimitError):
        jobs.start_external(session_id="s1", label="run_plan p2 rev 1")

    jobs.finish(jobs._jobs[next(iter(jobs._jobs))].job_id, exit_code=0)
    assert jobs.start_external(session_id="s1", label="run_plan p2 rev 1").external
