"""Tests for the managed update pipeline (spec §2.2): preflight, backup, drain.

The git fixtures are real local repositories with a bare ``origin`` — no test
reaches the network. The API tests replace the session service, the update
script and the process-exit hook, so nothing is pulled, killed or waited on for
real.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.server.api import create_app
from loom.server.store import SCHEMA_VERSION, SessionStore
from loom.server.update import (
    UpdateError,
    backup_sqlite,
    drain,
    parse_steps,
    preflight,
)
from tests.support.fake_step_runner import graph_config, make_data_dir

# ---------------------------------------------------------------------------
# git fixtures (local bare origin; no network)
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    """Run one git command and return its trimmed stdout."""
    completed = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return completed.stdout.strip()


def _commit(repo: Path, message: str, *, filename: str, text: str) -> str:
    """Write ``filename``, commit it and return the new HEAD."""
    (repo / filename).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _push_remote_commit(work: Path, *, filename: str = "REMOTE.md", text: str = "remote\n") -> str:
    """Commit on a second clone and push, leaving ``work`` behind origin."""
    origin_url = _git(work, "remote", "get-url", "origin")
    other = work.parent / "other"
    if not other.exists():
        _git(work.parent, "clone", origin_url, str(other))
        _git(other, "config", "user.email", "t@example.com")
        _git(other, "config", "user.name", "T")
    _commit(other, "remote change", filename=filename, text=text)
    _git(other, "push", "origin", "main")
    return _git(other, "rev-parse", "HEAD")


@pytest.fixture()
def repo_with_origin(tmp_path: Path) -> Path:
    """A clean clone whose bare origin holds one commit."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")

    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "T")
    _commit(seed, "init", filename="README.md", text="one\n")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-u", "origin", "main")

    work = tmp_path / "work"
    _git(tmp_path, "clone", str(origin), str(work))
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "T")
    return work


# ---------------------------------------------------------------------------
# preflight
# ---------------------------------------------------------------------------


def test_preflight_rejects_dirty_tree(repo_with_origin: Path) -> None:
    work = repo_with_origin
    before = _git(work, "rev-parse", "HEAD")
    _push_remote_commit(work)
    (work / "README.md").write_text("local edit\n")

    with pytest.raises(UpdateError) as excinfo:
        preflight(work)

    message = str(excinfo.value).lower()
    assert "uncommitted" in message
    assert "manually" in message
    # Nothing was touched: no pull, no stash, the edit is still there.
    assert _git(work, "rev-parse", "HEAD") == before
    assert (work / "README.md").read_text() == "local edit\n"


def test_preflight_rejects_branch_divergence(repo_with_origin: Path) -> None:
    work = repo_with_origin
    _commit(work, "local change", filename="LOCAL.md", text="local\n")
    _push_remote_commit(work)
    before = _git(work, "rev-parse", "HEAD")

    with pytest.raises(UpdateError) as excinfo:
        preflight(work)

    message = str(excinfo.value).lower()
    assert "diverg" in message
    assert "manually" in message
    assert _git(work, "rev-parse", "HEAD") == before


def test_preflight_accepts_clean_fast_forwardable_checkout(repo_with_origin: Path) -> None:
    work = repo_with_origin
    remote_head = _push_remote_commit(work)

    preflight(work)

    # The fetch is metadata only: the working tree and HEAD stay where they were.
    assert _git(work, "rev-parse", "HEAD") != remote_head
    assert _git(work, "status", "--porcelain") == ""


def test_preflight_rejects_a_directory_without_git(tmp_path: Path) -> None:
    with pytest.raises(UpdateError) as excinfo:
        preflight(tmp_path)

    assert "manually" in str(excinfo.value).lower()


def test_preflight_rejects_a_repository_without_origin(tmp_path: Path) -> None:
    repo = tmp_path / "lonely"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _commit(repo, "init", filename="README.md", text="one\n")

    with pytest.raises(UpdateError) as excinfo:
        preflight(repo)

    assert "origin" in str(excinfo.value)


def test_preflight_rejects_an_unreachable_remote(repo_with_origin: Path, tmp_path: Path) -> None:
    work = repo_with_origin
    _git(work, "remote", "set-url", "origin", str(tmp_path / "nowhere.git"))

    with pytest.raises(UpdateError) as excinfo:
        preflight(work)

    assert "cannot fetch origin/main" in str(excinfo.value)


def test_preflight_rejects_a_detached_head(repo_with_origin: Path) -> None:
    work = repo_with_origin
    _git(work, "checkout", "--detach", "HEAD")

    with pytest.raises(UpdateError) as excinfo:
        preflight(work)

    assert "detached" in str(excinfo.value)


def test_preflight_reports_a_missing_git_binary(
    repo_with_origin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing_git(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", missing_git)

    with pytest.raises(UpdateError) as excinfo:
        preflight(repo_with_origin)

    assert "cannot run git" in str(excinfo.value)


# ---------------------------------------------------------------------------
# backup
# ---------------------------------------------------------------------------


def test_backup_creates_consistent_copy_and_rotates_5(tmp_path: Path) -> None:
    db = tmp_path / "loom.db"
    store = SessionStore(str(db))
    store.create_session("s0", source="test")
    backups = tmp_path / "backups"
    stop = threading.Event()

    def writer() -> None:
        index = 0
        while not stop.is_set():
            store.create_session(f"w{index}", source="test")
            index += 1

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        for _ in range(7):
            target = backup_sqlite(db, backups, keep=5)
            # Every snapshot is a readable database, even though rows were being
            # written; rotation may delete it afterwards, so read it right away.
            connection = sqlite3.connect(target)
            try:
                rows = connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            finally:
                connection.close()
            assert rows >= 1
            time.sleep(0.01)
    finally:
        stop.set()
        thread.join(timeout=5.0)
        store.close()

    kept = sorted(backups.glob("loom-*.db"))
    metas = sorted(backups.glob("loom-*.meta"))
    assert len(kept) == 5
    assert len(metas) == 5
    meta = json.loads(metas[-1].read_text())
    assert meta["schema_version"] == SCHEMA_VERSION


def test_backup_tolerates_a_database_without_a_version_table(tmp_path: Path) -> None:
    db = tmp_path / "foreign.db"
    connection = sqlite3.connect(db)
    try:
        connection.execute("CREATE TABLE events (id INTEGER PRIMARY KEY)")
        connection.execute("INSERT INTO events (id) VALUES (1)")
        connection.commit()
    finally:
        connection.close()

    target = backup_sqlite(db, tmp_path / "backups")

    snapshot = sqlite3.connect(target)
    try:
        assert snapshot.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    finally:
        snapshot.close()
    assert json.loads(target.with_suffix(".meta").read_text())["schema_version"] is None


def test_backup_rejects_a_missing_database(tmp_path: Path) -> None:
    with pytest.raises(UpdateError) as excinfo:
        backup_sqlite(tmp_path / "absent.db", tmp_path / "backups")

    # Fail-closed: a missing file is a wrong path, not "nothing to back up".
    assert "absent.db" in str(excinfo.value)
    assert "LOOM_DB_PATH" in str(excinfo.value)
    assert "nothing was updated" in str(excinfo.value)


def test_backup_rejects_a_corrupt_database(tmp_path: Path) -> None:
    db = tmp_path / "corrupt.db"
    db.write_bytes(b"this is not a sqlite database")

    with pytest.raises(UpdateError) as excinfo:
        backup_sqlite(db, tmp_path / "backups")

    assert "cannot back up" in str(excinfo.value)


def test_backup_rotation_can_be_disabled(tmp_path: Path) -> None:
    db = tmp_path / "loom.db"
    store = SessionStore(str(db))
    store.create_session("s0", source="test")
    backups = tmp_path / "backups"
    try:
        for _ in range(3):
            backup_sqlite(db, backups, keep=0)
    finally:
        store.close()

    assert len(list(backups.glob("loom-*.db"))) == 3


# ---------------------------------------------------------------------------
# drain
# ---------------------------------------------------------------------------


class FakeService:
    """A session service with scripted active sessions (drain seam)."""

    def __init__(self, active: list[str] | None = None) -> None:
        self.active = list(active or [])
        self.cancelled: list[str] = []
        self.shutdown_calls = 0

    def active_session_ids(self) -> list[str]:
        return list(self.active)

    def cancel_session(self, session_id: str) -> str:
        self.cancelled.append(session_id)
        self.active = [item for item in self.active if item != session_id]
        return "cancelled"

    def shutdown(self, wait: bool = True) -> None:
        self.shutdown_calls += 1


class ExplodingService(FakeService):
    """A service whose session query fails (an unexpected drain/update error)."""

    def active_session_ids(self) -> list[str]:
        raise RuntimeError("the store is unavailable")


class FailingCancelService(FakeService):
    """A service whose cancel races with deletion (the session is already gone)."""

    def cancel_session(self, session_id: str) -> str:
        raise ValueError(f"no such session: {session_id}")


def test_drain_waits_for_active_sessions_then_proceeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No active work: nothing to wait for and nothing to cancel.
    assert drain(FakeService(), timeout_s=0) == 0

    # One run outlives the timeout: it is cancelled through the normal path.
    service = FakeService(active=["s1"])
    started = time.monotonic()
    cancelled = drain(service, timeout_s=0.05, poll_s=0.01)

    assert cancelled == 1
    assert service.cancelled == ["s1"]
    assert time.monotonic() - started < 5.0

    # The endpoint flips maintenance first; new sessions are refused.
    app = _app(tmp_path, monkeypatch, drain_timeout_s=0)
    app.state.service = FakeService(active=["s2"])
    client = TestClient(app)

    response = client.post("/system/drain")

    assert response.status_code == 200
    assert response.json() == {"draining": True, "active_sessions": 1}
    assert app.state.draining is True
    assert app.state.service.cancelled == ["s2"]
    refused = client.post("/sessions", json={"task_text": "t"})
    assert refused.status_code == 503


def test_drain_endpoint_lifts_maintenance_when_drain_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed drain must not leave the server refusing sessions forever."""
    app = _app(tmp_path, monkeypatch, drain_timeout_s=0)
    app.state.service = ExplodingService()

    response = TestClient(app).post("/system/drain")

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert "the store is unavailable" in detail
    assert "maintenance was lifted" in detail
    assert app.state.draining is False


# ---------------------------------------------------------------------------
# POST /system/update
# ---------------------------------------------------------------------------


def _app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **overrides: object) -> FastAPI:
    """App with nextflow mocked, a tmp database and the given config overrides."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LOOM_SOURCE", "OpenAI")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    make_data_dir(tmp_path)
    return create_app(graph_config(tmp_path, **overrides))


def _wait_for(predicate: Callable[[], bool], timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition was not met within the timeout")


def test_update_endpoint_runs_script_and_requests_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path, monkeypatch)
    service = FakeService()
    app.state.service = service
    argv_file = tmp_path / "argv.txt"
    monkeypatch.setenv("UPDATE_TEST_ARGV", str(argv_file))
    script = tmp_path / "update.sh"
    script.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$@" > "$UPDATE_TEST_ARGV"\n'
        "echo '::step preflight'\n"
        "echo 'checkout is clean'\n"
        "echo '::step-ok preflight'\n"
        "echo '::step backup'\n"
        "echo 'backup: /tmp/loom.db'\n"
        "echo '::step-ok backup'\n"
        "echo '::step pull'\n"
        "echo 'Already up to date.'\n"
        "echo '::step-ok pull'\n"
    )
    app.state.update_script = script
    app.state.update_shutdown_delay_s = 0.0
    exits: list[bool] = []
    app.state.update_exit = lambda: exits.append(True)

    response = TestClient(app).post("/system/update")

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["error"] is None
    assert [step["name"] for step in payload["steps"]] == ["preflight", "backup", "pull"]
    assert all(step["ok"] for step in payload["steps"])
    assert payload["steps"][1]["log"] == "backup: /tmp/loom.db"
    # Drain already ran in-process, so the script must not drain again.
    assert argv_file.read_text().split() == ["--skip-drain"]
    # Graceful exit: the service is stopped, then the process asks to be replaced.
    _wait_for(lambda: service.shutdown_calls == 1)
    assert exits == [True]


def test_update_endpoint_reports_a_failing_step_and_keeps_serving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path, monkeypatch)
    service = FakeService()
    app.state.service = service
    script = tmp_path / "update.sh"
    script.write_text(
        "#!/usr/bin/env bash\n"
        "echo '::step preflight'\n"
        "echo 'the working tree has uncommitted changes: update manually'\n"
        "echo '::step-fail preflight the working tree has uncommitted changes'\n"
        "exit 1\n"
    )
    app.state.update_script = script
    exits: list[bool] = []
    app.state.update_exit = lambda: exits.append(True)

    response = TestClient(app).post("/system/update")

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is False
    assert "preflight" in payload["error"]
    assert payload["steps"][0] == {
        "name": "preflight",
        "ok": False,
        "log": "the working tree has uncommitted changes: update manually\n"
        "the working tree has uncommitted changes",
    }
    # Nothing was updated: the process keeps running and accepts sessions again.
    assert service.shutdown_calls == 0
    assert exits == []
    assert app.state.draining is False


def test_update_endpoint_refuses_a_container_deployment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path, monkeypatch, deploy_kind="docker")

    response = TestClient(app).post("/system/update")

    assert response.status_code == 409
    assert "docker compose" in response.json()["detail"]


def test_update_endpoint_passes_its_own_database_and_backup_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The script must snapshot the database this process serves, not an env default."""
    app = _app(tmp_path, monkeypatch)
    app.state.service = FakeService()
    env_file = tmp_path / "env.txt"
    monkeypatch.setenv("UPDATE_TEST_ENV", str(env_file))
    script = tmp_path / "update.sh"
    script.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n%s\\n" "$LOOM_DB_PATH" "$LOOM_BACKUPS_DIR" > "$UPDATE_TEST_ENV"\n'
        "echo '::step backup'\n"
        "echo '::step-ok backup'\n"
    )
    app.state.update_script = script
    app.state.update_shutdown_delay_s = 0.0
    app.state.update_exit = lambda: None

    response = TestClient(app).post("/system/update")

    assert response.status_code == 200
    assert response.json()["ok"] is True
    db_path, backups_dir = env_file.read_text().splitlines()
    # Absolute paths: the script changes into the checkout before using them.
    assert db_path == os.path.abspath(app.state.config.db_path)
    assert backups_dir == os.path.abspath(app.state.config.backups_dir)
    assert Path(db_path).is_absolute()
    assert Path(backups_dir).is_absolute()


def test_update_endpoint_resolves_a_relative_database_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative config path reaches the script absolute, independent of its cwd."""
    app = _app(tmp_path, monkeypatch, db_path="./loom.db")
    app.state.service = FakeService()
    env_file = tmp_path / "env.txt"
    monkeypatch.setenv("UPDATE_TEST_ENV", str(env_file))
    script = tmp_path / "update.sh"
    script.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n%s\\n" "$LOOM_DB_PATH" "$LOOM_BACKUPS_DIR" > "$UPDATE_TEST_ENV"\n'
        "echo '::step backup'\n"
        "echo '::step-ok backup'\n"
    )
    app.state.update_script = script
    app.state.update_shutdown_delay_s = 0.0
    app.state.update_exit = lambda: None

    response = TestClient(app).post("/system/update")

    assert response.status_code == 200
    db_path, backups_dir = env_file.read_text().splitlines()
    # The script changes into the checkout before using the paths: a relative
    # config value must be resolved against the server's cwd, not the script's.
    assert db_path == os.path.abspath("./loom.db")
    assert Path(backups_dir).is_absolute()


def test_update_endpoint_lifts_maintenance_when_cancelling_a_session_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel racing with deletion must not strand the maintenance flag."""
    app = _app(tmp_path, monkeypatch, drain_timeout_s=0)
    app.state.service = FailingCancelService(active=["gone"])
    marker = tmp_path / "ran.txt"
    monkeypatch.setenv("UPDATE_TEST_MARKER", str(marker))
    script = tmp_path / "update.sh"
    script.write_text(
        "#!/usr/bin/env bash\n"
        'printf "ran\\n" > "$UPDATE_TEST_MARKER"\n'
        "echo '::step backup'\n"
        "echo '::step-ok backup'\n"
    )
    app.state.update_script = script
    app.state.update_exit = lambda: None

    response = TestClient(app).post("/system/update")

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert "no such session" in detail
    assert "maintenance was lifted" in detail
    assert "nothing was updated" in detail
    # Nothing ran, the server keeps serving and the lock is free again.
    assert not marker.exists()
    assert app.state.draining is False
    assert app.state.update_lock.acquire(blocking=False) is True
    app.state.update_lock.release()


def test_update_endpoint_lifts_maintenance_when_drain_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unexpected error must not leave the server refusing sessions forever."""
    app = _app(tmp_path, monkeypatch, drain_timeout_s=0)
    app.state.service = ExplodingService()
    marker = tmp_path / "ran.txt"
    monkeypatch.setenv("UPDATE_TEST_MARKER", str(marker))
    script = tmp_path / "update.sh"
    script.write_text(
        "#!/usr/bin/env bash\n"
        'printf "ran\\n" > "$UPDATE_TEST_MARKER"\n'
        "echo '::step backup'\n"
        "echo '::step-ok backup'\n"
    )
    app.state.update_script = script
    app.state.update_exit = lambda: None

    response = TestClient(app).post("/system/update")

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert "the store is unavailable" in detail
    assert "maintenance was lifted" in detail
    assert "nothing was updated" in detail
    # Nothing ran, the server keeps serving and the lock is free again.
    assert not marker.exists()
    assert app.state.draining is False
    assert app.state.update_lock.acquire(blocking=False) is True
    app.state.update_lock.release()


def test_update_endpoint_reports_an_unschedulable_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The update landed but the restart timer failed: say so, do not stay drained."""
    app = _app(tmp_path, monkeypatch)
    app.state.service = FakeService()
    script = tmp_path / "update.sh"
    script.write_text("#!/usr/bin/env bash\necho '::step pull'\necho '::step-ok pull'\n")
    app.state.update_script = script
    app.state.update_shutdown_delay_s = 0.0

    class BrokenTimer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(api_module.threading, "Timer", BrokenTimer)

    response = TestClient(app).post("/system/update")

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert "can't start new thread" in detail
    assert "restart the server manually" in detail
    assert app.state.draining is False
    assert app.state.update_lock.acquire(blocking=False) is True
    app.state.update_lock.release()


def test_parse_steps_reads_markers_and_failure() -> None:
    steps = parse_steps(
        "::step preflight\nclean\n::step-ok preflight\n"
        "::step pull\n::step-fail pull git pull --ff-only failed\n"
    )

    assert [(step.name, step.ok) for step in steps] == [("preflight", True), ("pull", False)]
    assert steps[0].log == "clean"
    assert steps[1].log == "git pull --ff-only failed"


def test_parse_steps_reports_an_unterminated_step_as_failed() -> None:
    # The script died mid-step: a half-run step is never reported as success.
    steps = parse_steps("::step sync\nuv sync started\n")

    assert [(step.name, step.ok, step.log) for step in steps] == [
        ("sync", False, "uv sync started")
    ]
