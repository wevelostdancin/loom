"""End-to-end tests for ``scripts/update.sh`` (spec §2.2).

Every test builds a real local checkout with a bare ``origin`` and runs the real
script through bash. ``uv`` is stubbed on PATH (no network, no dependency sync)
and drain is skipped: the script's step ordering, fail-closed preflight and
pull/sync behaviour are what these tests pin.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.server.api import create_app
from loom.server.store import SessionStore
from loom.server.update import parse_steps
from tests.support.fake_step_runner import graph_config

REPO_ROOT = Path(__file__).resolve().parents[1]
UPDATE_SCRIPT = REPO_ROOT / "scripts" / "update.sh"


def _git(cwd: Path, *args: str) -> str:
    """Run one git command and return its trimmed stdout."""
    completed = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return completed.stdout.strip()


def _push_remote_commit(work: Path) -> str:
    """Commit on a second clone and push, leaving ``work`` one commit behind."""
    other = work.parent / "other"
    if not other.exists():
        _git(work.parent, "clone", _git(work, "remote", "get-url", "origin"), str(other))
        _git(other, "config", "user.email", "t@example.com")
        _git(other, "config", "user.name", "T")
    (other / "REMOTE.md").write_text("remote\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-m", "remote change")
    _git(other, "push", "origin", "main")
    return _git(other, "rev-parse", "HEAD")


@pytest.fixture()
def update_checkout(tmp_path: Path) -> Path:
    """A clean clone of a bare origin that already contains the update script."""
    assert UPDATE_SCRIPT.is_file(), f"missing {UPDATE_SCRIPT}"
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")

    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "T")
    (seed / "scripts").mkdir()
    shutil.copy2(UPDATE_SCRIPT, seed / "scripts" / "update.sh")
    (seed / "README.md").write_text("one\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "init")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-u", "origin", "main")

    work = tmp_path / "work"
    _git(tmp_path, "clone", str(origin), str(work))
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "T")
    return work


def _run_script(
    work: Path,
    tmp_path: Path,
    *args: str,
    env_overrides: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the checkout's own script with a stubbed ``uv`` and a tmp database."""
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir(exist_ok=True)
    uv = stub_bin / "uv"
    uv.write_text('#!/usr/bin/env bash\necho "stub uv $*"\nexit 0\n')
    uv.chmod(0o755)
    environment = {
        **os.environ,
        "PATH": f"{stub_bin}{os.pathsep}{os.environ['PATH']}",
        # The script prefers the checkout venv; the fixture checkout has none.
        "LOOM_PYTHON": sys.executable,
        "LOOM_URL": "http://127.0.0.1:9",  # nothing listens; drain is skipped
        "LOOM_DB_PATH": str(tmp_path / "loom.db"),
        "LOOM_ARTIFACT_ROOT": str(tmp_path / "runs"),
        **(env_overrides or {}),
    }
    return subprocess.run(
        ["bash", str(work / "scripts" / "update.sh"), *args],
        cwd=work,
        capture_output=True,
        text=True,
        env=environment,
        timeout=120,
        check=False,
    )


def _make_database(path: Path) -> None:
    """A real store database (schema, schema_version) with one row."""
    store = SessionStore(str(path))
    try:
        store.create_session("s1", source="test")
    finally:
        store.close()


def test_script_pulls_and_syncs_on_clean_repo(update_checkout: Path, tmp_path: Path) -> None:
    work = update_checkout
    remote_head = _push_remote_commit(work)
    _make_database(tmp_path / "loom.db")

    completed = _run_script(work, tmp_path, "--skip-drain")

    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, output
    assert "::step pull" in output
    assert "::step-ok pull" in output
    assert "::step sync" in output
    assert "::step-ok sync" in output
    assert _git(work, "rev-parse", "HEAD") == remote_head
    # The server parses exactly these markers into the update response.
    assert [(step.name, step.ok) for step in parse_steps(completed.stdout)] == [
        ("preflight", True),
        ("backup", True),
        ("drain", True),
        ("pull", True),
        ("sync", True),
    ]
    # The backup step ran before the pull and left one snapshot plus its metadata.
    backups = list((tmp_path / "runs" / "backups").glob("loom-*.db"))
    assert len(backups) == 1
    assert backups[0].with_suffix(".meta").is_file()


def test_script_fails_closed_on_dirty_tree(update_checkout: Path, tmp_path: Path) -> None:
    work = update_checkout
    _push_remote_commit(work)
    before = _git(work, "rev-parse", "HEAD")
    (work / "README.md").write_text("local edit\n")

    completed = _run_script(work, tmp_path)

    output = completed.stdout + completed.stderr
    assert completed.returncode == 1, output
    assert "::step-fail preflight" in output
    assert "manually" in output.lower()
    # Nothing was pulled, nothing was backed up, the edit is intact.
    assert "::step pull" not in output
    assert _git(work, "rev-parse", "HEAD") == before
    assert (work / "README.md").read_text() == "local edit\n"
    assert not (tmp_path / "runs" / "backups").exists()


def test_script_fails_closed_without_a_database(update_checkout: Path, tmp_path: Path) -> None:
    """A missing database is a wrong path, not permission to update unbacked-up."""
    work = update_checkout
    _push_remote_commit(work)
    before = _git(work, "rev-parse", "HEAD")

    completed = _run_script(
        work,
        tmp_path,
        "--skip-drain",
        env_overrides={"LOOM_DB_PATH": str(tmp_path / "absent.db")},
    )

    output = completed.stdout + completed.stderr
    assert completed.returncode == 1, output
    assert "::step-fail backup" in output
    assert "::step-ok backup" not in output
    # The refusal tells the operator which knob points at the live database.
    assert "LOOM_DB_PATH" in output
    assert "nothing was updated" in output
    assert "::step pull" not in output
    assert _git(work, "rev-parse", "HEAD") == before
    assert not (tmp_path / "runs" / "backups").exists()


def test_script_writes_snapshots_to_the_configured_backups_dir(
    update_checkout: Path, tmp_path: Path
) -> None:
    """LOOM_BACKUPS_DIR wins over the artifact-root default (server-supplied path)."""
    work = update_checkout
    _push_remote_commit(work)
    _make_database(tmp_path / "loom.db")
    backups = tmp_path / "snapshots"

    completed = _run_script(
        work,
        tmp_path,
        "--skip-drain",
        env_overrides={"LOOM_BACKUPS_DIR": str(backups)},
    )

    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, output
    assert "::step-ok backup" in output
    assert len(list(backups.glob("loom-*.db"))) == 1
    assert not (tmp_path / "runs" / "backups").exists()


def test_script_refuses_without_a_database_path(update_checkout: Path, tmp_path: Path) -> None:
    """The script never guesses the database: an unset path is a usage error."""
    work = update_checkout
    _push_remote_commit(work)
    before = _git(work, "rev-parse", "HEAD")

    completed = _run_script(work, tmp_path, "--skip-drain", env_overrides={"LOOM_DB_PATH": ""})

    output = completed.stdout + completed.stderr
    assert completed.returncode == 2, output
    # The refusal names the knob and the command that supplies it.
    assert "LOOM_DB_PATH" in output
    assert "loom update" in output
    # Fail-closed: nothing ran before the check, nothing was touched.
    assert "::step" not in output
    assert _git(work, "rev-parse", "HEAD") == before
    assert not (tmp_path / "runs" / "backups").exists()


# ---------------------------------------------------------------------------
# POST /system/update running the real script
# ---------------------------------------------------------------------------


class _IdleService:
    """Just enough service for the in-process drain: no active runs."""

    def active_session_ids(self) -> list[str]:
        return []

    def cancel_session(self, session_id: str) -> str:
        return "cancelled"

    def shutdown(self, wait: bool = True) -> None:
        return None


def _update_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db_path: Path) -> FastAPI:
    """The real app with the real script wired to ``db_path`` as its database."""
    monkeypatch.setenv("LOOM_PYTHON", sys.executable)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LOOM_SOURCE", "OpenAI")
    # No dependency sync in the endpoint tests: stub ``uv`` on PATH.
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir(exist_ok=True)
    uv = stub_bin / "uv"
    uv.write_text('#!/usr/bin/env bash\necho "stub uv $*"\nexit 0\n')
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    app = create_app(graph_config(tmp_path, db_path=str(db_path)))
    app.state.service = _IdleService()
    app.state.update_shutdown_delay_s = 0.0
    return app


def test_endpoint_backs_up_the_served_database_before_pulling(
    update_checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The endpoint's own database is snapshotted before the pull (not an env default)."""
    work = update_checkout
    remote_head = _push_remote_commit(work)
    db_path = tmp_path / "server" / "loom.db"
    app = _update_app(tmp_path, monkeypatch, db_path)
    app.state.store.create_session("s1", source="test")
    app.state.update_script = work / "scripts" / "update.sh"
    exits: list[bool] = []
    app.state.update_exit = lambda: exits.append(True)

    response = TestClient(app).post("/system/update")

    payload = response.json()
    assert response.status_code == 200, payload
    assert payload["ok"] is True, payload
    # The pull happened only after a snapshot of the database this process serves.
    assert _git(work, "rev-parse", "HEAD") == remote_head
    snapshots = list((tmp_path / "runs" / "backups").glob("loom-*.db"))
    assert len(snapshots) == 1
    copy = sqlite3.connect(snapshots[0])
    try:
        assert copy.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1
    finally:
        copy.close()
    # The restart timer runs in the background: wait for it instead of racing it.
    deadline = time.monotonic() + 5.0
    while not exits and time.monotonic() < deadline:
        time.sleep(0.01)
    assert exits == [True]
    app.state.store.close()


def test_endpoint_refuses_to_update_without_a_backup(
    update_checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database path that does not point at a file stops the pipeline before the pull."""
    work = update_checkout
    _push_remote_commit(work)
    before = _git(work, "rev-parse", "HEAD")
    db_path = tmp_path / "server" / "loom.db"
    app = _update_app(tmp_path, monkeypatch, db_path)
    app.state.update_script = work / "scripts" / "update.sh"
    # The path no longer points at the live database (moved/removed after start).
    db_path.unlink()

    response = TestClient(app).post("/system/update")

    payload = response.json()
    assert response.status_code == 200, payload
    assert payload["ok"] is False
    assert "backup" in payload["error"]
    assert "nothing was updated" in payload["error"]
    assert [(step["name"], step["ok"]) for step in payload["steps"]] == [
        ("preflight", True),
        ("backup", False),
    ]
    # Fail-closed: no pull, no restart, maintenance lifted, the server keeps serving.
    assert _git(work, "rev-parse", "HEAD") == before
    assert not (tmp_path / "runs" / "backups").exists()
    assert app.state.draining is False
    app.state.store.close()
