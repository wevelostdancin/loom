"""End-to-end tests for ``scripts/update.sh`` (spec §2.2).

Every test builds a real local checkout with a bare ``origin`` and runs the real
script through bash. ``uv`` and ``npm`` are stubbed on PATH (no network, no
dependency sync, no real SPA build) and drain is skipped: the script's step
ordering, fail-closed preflight and pull/sync/webapp behaviour are what these
tests pin.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from loom.store import SessionStore

REPO_ROOT = Path(__file__).resolve().parents[1]
UPDATE_SCRIPT = REPO_ROOT / "scripts" / "update.sh"


def _git(cwd: Path, *args: str) -> str:
    """Run one git command and return its trimmed stdout.

    The throwaway repositories must not see the operator's global commit hooks:
    a hook that enforces this project's commit contract rejects the fixture's
    ``init`` commit before the test even starts.
    """
    completed = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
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


def _parse_steps(stdout: str) -> list[tuple[str, bool]]:
    """Read the script's ``::step`` markers: (name, ok) for every closed step."""
    steps: list[tuple[str, bool]] = []
    current: str | None = None
    for raw in stdout.splitlines():
        line = raw.rstrip()
        if line.startswith("::step "):
            current = line[len("::step ") :].strip()
        elif line.startswith("::step-ok "):
            steps.append((line[len("::step-ok ") :].strip(), True))
            current = None
        elif line.startswith("::step-fail "):
            name = line[len("::step-fail ") :].strip().partition(" ")[0]
            steps.append((name, False))
            current = None
    if current is not None:
        steps.append((current, False))
    return steps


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
    (seed / "webapp").mkdir()
    (seed / "webapp" / "package.json").write_text('{"name": "webapp"}\n')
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


def _stub_toolchain(tmp_path: Path) -> Path:
    """No-op ``uv`` and ``npm`` (the build writes webapp/dist like the real one)."""
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir(exist_ok=True)
    uv = stub_bin / "uv"
    uv.write_text('#!/usr/bin/env bash\necho "stub uv $*"\nexit 0\n')
    uv.chmod(0o755)
    npm = stub_bin / "npm"
    npm.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "run" ] && [ "$2" = "build" ]; then\n'
        "  mkdir -p dist\n"
        '  echo "built" > dist/index.html\n'
        "fi\n"
        'echo "stub npm $*"\n'
        "exit 0\n"
    )
    npm.chmod(0o755)
    return stub_bin


def _run_script(
    work: Path,
    tmp_path: Path,
    *args: str,
    env_overrides: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the checkout's own script with a stubbed toolchain and a tmp database."""
    stub_bin = _stub_toolchain(tmp_path)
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


def test_script_pulls_syncs_and_builds_the_webapp(update_checkout: Path, tmp_path: Path) -> None:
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
    assert "::step webapp" in output
    assert "::step-ok webapp" in output
    assert "::step webapp-dist" in output
    assert "::step-ok webapp-dist" in output
    assert _git(work, "rev-parse", "HEAD") == remote_head
    assert (work / "webapp" / "dist" / "index.html").is_file()
    # The script reports exactly these markers; nothing parses them server-side
    # any more, so the test reads them itself.
    assert _parse_steps(completed.stdout) == [
        ("preflight", True),
        ("backup", True),
        ("drain", True),
        ("pull", True),
        ("sync", True),
        ("webapp", True),
        ("webapp-dist", True),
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
    """LOOM_BACKUPS_DIR wins over the artifact-root default (operator-supplied path)."""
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
    # The refusal names the knob the server's configuration supplies.
    assert "LOOM_DB_PATH" in output
    # Fail-closed: nothing ran before the check, nothing was touched.
    assert "::step" not in output
    assert _git(work, "rev-parse", "HEAD") == before
    assert not (tmp_path / "runs" / "backups").exists()


def test_script_fails_closed_when_the_webapp_has_no_dist(
    update_checkout: Path, tmp_path: Path
) -> None:
    """A build that leaves no webapp/dist is a failed update, not a served shell."""
    work = update_checkout
    _push_remote_commit(work)
    _make_database(tmp_path / "loom.db")
    # An npm that does nothing: the build step succeeds but dist never appears.
    stub_bin = _stub_toolchain(tmp_path)
    (stub_bin / "npm").write_text('#!/usr/bin/env bash\necho "stub npm $*"\nexit 0\n')
    environment = {
        **os.environ,
        "PATH": f"{stub_bin}{os.pathsep}{os.environ['PATH']}",
        "LOOM_PYTHON": sys.executable,
        "LOOM_URL": "http://127.0.0.1:9",
        "LOOM_DB_PATH": str(tmp_path / "loom.db"),
        "LOOM_ARTIFACT_ROOT": str(tmp_path / "runs"),
    }

    completed = subprocess.run(
        ["bash", str(work / "scripts" / "update.sh"), "--skip-drain"],
        cwd=work,
        capture_output=True,
        text=True,
        env=environment,
        timeout=120,
        check=False,
    )

    output = completed.stdout + completed.stderr
    assert completed.returncode == 1, output
    assert "::step-ok webapp" in output
    assert "::step-fail webapp-dist" in output
    assert "webapp/dist/index.html is missing" in output


def test_script_snapshots_the_audit_key_with_the_database(
    update_checkout: Path, tmp_path: Path
) -> None:
    """A snapshot that cannot verify is not a backup: the key travels with it."""
    db = tmp_path / "loom.db"
    _make_database(db)
    store = SessionStore(str(db))
    try:
        store.add_audit("pilot", "approve", "s1", "detail")  # creates <db>.audit-key
    finally:
        store.close()

    completed = _run_script(update_checkout, tmp_path, "--skip-drain")

    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, output
    backups = list((tmp_path / "runs" / "backups").glob("loom-*.db"))
    assert len(backups) == 1
    snapshot_key = backups[0].with_suffix(".audit-key")
    assert snapshot_key.is_file()
    assert stat.S_IMODE(snapshot_key.stat().st_mode) == 0o600
    meta = json.loads(backups[0].with_suffix(".meta").read_text(encoding="utf-8"))
    assert meta["audit_key"] == snapshot_key.name
    # The snapshot verifies against the key that was copied with it.
    snapshot = SessionStore(str(backups[0]), audit_key_path=str(snapshot_key))
    try:
        status = snapshot.verify_audit_chain()
    finally:
        snapshot.close()
    assert status.ok is True, status
