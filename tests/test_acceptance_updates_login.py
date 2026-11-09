"""Acceptance walkthrough of spec §6: updates, login and the launcher.

The plan's tasks 1-6 pin the pieces (git probes, the update script, password
auth, the launcher); this module walks the six acceptance criteria of
``docs/superpowers/specs/2026-11-09-updates-and-login.md`` §6 as an operator
would meet them, on real fixtures: a temporary git checkout with a bare
``origin``, the real ``scripts/update.sh``, ``TestClient`` for the HTTP surface
and ``CliRunner`` for the CLI. No network, no real ``uv`` (a stub is put on
``PATH``) and no browser.

Criteria covered:

1. bare ``loom`` serves the UI and opens the browser, no help text;
2. the update button backs up, fast-forwards and reports the new version;
3. a dirty tree or a diverged branch is refused with an instruction, untouched;
4. network login + remember survives a restart, loopback needs no login,
   ``Authorization: Bearer`` still works;
5. six wrong attempts are throttled and the answer never reveals the user;
6. native Windows prints the WSL2 instruction instead of crashing.

The last test pins the deployment documentation this task ships (README,
``docs/api.md``, ``.env.example``): the guide is part of the acceptance surface.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import types
import webbrowser
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

import loom.server.api as api_module
from loom.cli.main import app as cli_app
from loom.server.api import create_app
from loom.server.auth import RateLimiter, make_record, save_auth
from loom.server.update import UpdateOps
from loom.server.web_ui import LOGIN_COOKIE
from tests.support.fake_step_runner import graph_config

REPO_ROOT = Path(__file__).resolve().parents[1]
UPDATE_SCRIPT = REPO_ROOT / "scripts" / "update.sh"

runner = CliRunner()

#: The single-user password configured for the acceptance scenarios.
PASSWORD = "correct horse battery staple"

#: A machine token for the bearer path (never echoed by the API).
BEARER_TOKEN = "b" * 32

#: A loopback source: the laptop itself, no login needed (spec §3.2).
LOCAL = ("127.0.0.1", 4242)

#: A network source: it must present a session (spec §3.2).
REMOTE = ("10.0.0.5", 4242)

#: Seconds to wait for the delayed browser-open timer (fires 0.8 s after bind).
_TIMER_WAIT_S = 3.0

#: Where ``acceptance_update_app`` keeps the database the server really serves.
LIVE_DB = Path("server") / "loom.db"


# ---------------------------------------------------------------------------
# Git fixtures: a checkout with a bare origin, as on the operator's second PC
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    """Run one git command and return its trimmed stdout."""
    completed = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return completed.stdout.strip()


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
    (seed / "README.md").write_text("one\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "init")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-u", "origin", "main")

    work = tmp_path / "work"
    _git(tmp_path, "clone", str(origin), str(work))
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "T")
    return work


def _push_remote_commit(work: Path, filename: str = "REMOTE.md") -> str:
    """Commit ``filename`` in a second clone and push; return the new origin head."""
    other = work.parent / "other"
    if not other.exists():
        _git(work.parent, "clone", _git(work, "remote", "get-url", "origin"), str(other))
        _git(other, "config", "user.email", "t@example.com")
        _git(other, "config", "user.name", "T")
    (other / filename).write_text(f"remote {filename}\n", encoding="utf-8")
    _git(other, "add", "-A")
    _git(other, "commit", "-m", f"remote change: {filename}")
    _git(other, "push", "origin", "main")
    return _git(other, "rev-parse", "HEAD")


class _IdleService:
    """Just enough service for the in-process drain: no active runs."""

    def __init__(self) -> None:
        self.shutdown_calls = 0

    def active_session_ids(self) -> list[str]:
        return []

    def cancel_session(self, session_id: str) -> str:
        return "cancelled"

    def shutdown(self, wait: bool = True) -> None:
        self.shutdown_calls += 1


class _FakeUvicorn(types.ModuleType):
    """Stand-in for uvicorn: records the bind and returns immediately."""

    def __init__(self) -> None:
        super().__init__("uvicorn")
        self.calls: list[dict[str, object]] = []

    def run(self, application: object, *, host: str, port: int) -> None:
        self.calls.append({"application": application, "host": host, "port": port})


def _stub_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Put a no-op ``uv`` on PATH: the acceptance walkthrough stays offline."""
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir(exist_ok=True)
    uv = stub_bin / "uv"
    uv.write_text('#!/usr/bin/env bash\necho "stub uv $*"\nexit 0\n', encoding="utf-8")
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub_bin}{os.pathsep}{os.environ['PATH']}")


def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    """Wait for a background timer instead of racing it."""
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)


def _live_db_state(db_path: Path) -> tuple[list[tuple[str, str]], int | None]:
    """Read the served SQLite file: its session rows and its schema version.

    The acceptance criteria are about the *live* database ("SQLite and the
    artifacts are intact" after an update, "nothing was changed" on a refusal),
    so the assertions re-read the file the server writes instead of trusting the
    HTTP layer or the pre-update snapshot.
    """
    connection = sqlite3.connect(db_path)
    try:
        rows = connection.execute(
            "SELECT session_id, status FROM sessions ORDER BY session_id"
        ).fetchall()
        version = connection.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()
    finally:
        connection.close()
    return [(str(session_id), str(status)) for session_id, status in rows], (
        int(version[0]) if version is not None else None
    )


# ---------------------------------------------------------------------------
# Criterion 1: bare ``loom`` is the launcher (server up, browser open, UI works)
# ---------------------------------------------------------------------------


def test_criterion_1_bare_loom_serves_the_ui_and_opens_the_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`loom` without arguments starts the server and opens the web UI."""
    fake_uvicorn = _FakeUvicorn()
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", opened.append)
    dist = tmp_path / "webapp-dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>loom-acceptance</html>", encoding="utf-8")
    monkeypatch.setenv("LOOM_WEBAPP_DIST", str(dist))
    monkeypatch.setenv("LOOM_DB_PATH", str(tmp_path / "loom.db"))

    result = runner.invoke(cli_app, [])

    assert result.exit_code == 0, result.output
    # The launcher runs `serve`, it does not print the command list.
    assert "Usage" not in result.output
    assert fake_uvicorn.calls, "the server was never started"
    bind = fake_uvicorn.calls[0]
    assert (bind["host"], bind["port"]) == ("127.0.0.1", 8000)

    _wait_until(lambda: bool(opened), timeout=_TIMER_WAIT_S)
    assert opened == ["http://127.0.0.1:8000/"]

    # The started application is the real one: health, SPA index and open mode.
    application = bind["application"]
    assert isinstance(application, FastAPI)
    client = TestClient(application, client=LOCAL)
    assert client.get("/health").status_code == 200
    index = client.get("/")
    assert index.status_code == 200
    assert "loom-acceptance" in index.text
    me = client.get("/auth/me").json()
    assert me["open_mode"] is True
    assert me["auth_required"] is False


# ---------------------------------------------------------------------------
# The managed update, wired exactly as the server wires it
# ---------------------------------------------------------------------------


@pytest.fixture()
def acceptance_update_app(
    update_checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[FastAPI, list[bool]]]:
    """The real app whose update button drives the real script on a tmp checkout."""
    work = update_checkout
    _stub_uv(tmp_path, monkeypatch)
    monkeypatch.setenv("LOOM_PYTHON", sys.executable)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LOOM_SOURCE", "OpenAI")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    db_path = tmp_path / LIVE_DB
    db_path.parent.mkdir(parents=True, exist_ok=True)
    config = graph_config(tmp_path, db_path=str(db_path), update_check_interval_s=0)
    app = create_app(config)
    service = _IdleService()
    exits: list[bool] = []
    app.state.service = service
    app.state.update_ops = UpdateOps(repo_root=work)
    app.state.update_script = work / "scripts" / "update.sh"
    app.state.update_shutdown_delay_s = 0.0
    app.state.update_exit = lambda: exits.append(True)
    yield app, exits
    app.state.store.close()


# ---------------------------------------------------------------------------
# Criterion 2: banner → button → backup, ff-only pull, restart, new version
# ---------------------------------------------------------------------------


def test_criterion_2_button_backs_up_fast_forwards_and_restarts(
    acceptance_update_app: tuple[FastAPI, list[bool]],
    update_checkout: Path,
    tmp_path: Path,
) -> None:
    """One button: snapshot the served DB, ff-only pull, restart, new version."""
    app, exits = acceptance_update_app
    work = update_checkout
    artifact = tmp_path / "runs" / "keep.txt"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text("artifacts survive the update\n", encoding="utf-8")
    app.state.store.create_session("s1", source="test")
    db_path = tmp_path / LIVE_DB
    before_db = _live_db_state(db_path)
    assert [session_id for session_id, _status in before_db[0]] == ["s1"]
    client = TestClient(app, client=LOCAL)
    before = _git(work, "rev-parse", "HEAD")

    # A push from the laptop: the second PC's banner has something to show.
    remote_head = _push_remote_commit(work)
    check = client.get("/system/update-check").json()
    assert check["update_available"] is True
    assert check["behind_count"] == 1
    assert check["remote_commit"] == remote_head
    assert check["remote_date"]
    assert check["ui_update_supported"] is True
    assert client.get("/system/version").json()["commit"] == before

    response = client.post("/system/update")

    payload = response.json()
    assert response.status_code == 200, payload
    assert payload["ok"] is True, payload
    assert payload["error"] is None
    assert [(step["name"], step["ok"]) for step in payload["steps"]] == [
        ("preflight", True),
        ("backup", True),
        ("drain", True),
        ("pull", True),
        ("sync", True),
    ]
    # Fast-forward only: the checkout now runs the pushed commit.
    assert _git(work, "rev-parse", "HEAD") == remote_head

    # SQLite was snapshotted consistently (the row created above is in the copy)
    # and the artifact tree was left alone.
    snapshots = list((tmp_path / "runs" / "backups").glob("loom-*.db"))
    assert len(snapshots) == 1
    copy = sqlite3.connect(snapshots[0])
    try:
        assert copy.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1
    finally:
        copy.close()
    assert artifact.read_text(encoding="utf-8") == "artifacts survive the update\n"
    assert client.get("/sessions").status_code == 200

    # The live database is intact: the same session row and schema version are
    # there after the update (only the pre-update snapshot was read so far).
    after_db = _live_db_state(db_path)
    assert after_db == before_db
    assert len(after_db[0]) == 1

    # The restart is requested through the wrapper seam (scripts/loom-serve.sh
    # or systemd starts the new code), not executed in the test.
    _wait_until(lambda: bool(exits))
    assert exits == [True]

    # After the restart /system/version reports the commit that was pulled.
    app.state.update_ops = UpdateOps(repo_root=work)
    version_after = client.get("/system/version").json()
    assert version_after["commit"] == remote_head
    assert version_after["commit"] != before


# ---------------------------------------------------------------------------
# Criterion 3: dirty tree / diverged branch → refusal, nothing changed
# ---------------------------------------------------------------------------


def test_criterion_3_dirty_tree_and_diverged_branch_are_refused_untouched(
    acceptance_update_app: tuple[FastAPI, list[bool]],
    update_checkout: Path,
    tmp_path: Path,
) -> None:
    """Both refusals name the manual route and change neither git nor the DB."""
    app, exits = acceptance_update_app
    work = update_checkout
    app.state.store.create_session("s1", source="test")
    db_path = tmp_path / LIVE_DB
    before_db = _live_db_state(db_path)
    assert [session_id for session_id, _status in before_db[0]] == ["s1"]
    client = TestClient(app, client=LOCAL)
    _push_remote_commit(work)
    before = _git(work, "rev-parse", "HEAD")
    (work / "README.md").write_text("local edit\n", encoding="utf-8")

    dirty = client.post("/system/update")

    payload = dirty.json()
    assert dirty.status_code == 200, payload
    assert payload["ok"] is False
    assert "manually" in payload["error"]
    assert [(step["name"], step["ok"]) for step in payload["steps"]] == [("preflight", False)]
    # Nothing moved, nothing was backed up, nothing was restarted.
    assert _git(work, "rev-parse", "HEAD") == before
    assert (work / "README.md").read_text(encoding="utf-8") == "local edit\n"
    assert not (tmp_path / "runs" / "backups").exists()
    assert exits == []
    assert app.state.draining is False
    # The served database was not touched by the refusal either.
    assert _live_db_state(db_path) == before_db

    # A clean tree that cannot fast-forward: one local and one remote commit.
    (work / "README.md").write_text("one\n", encoding="utf-8")
    (work / "LOCAL.md").write_text("local\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "local change")
    local_head = _git(work, "rev-parse", "HEAD")
    _push_remote_commit(work, "REMOTE2.md")

    diverged = client.post("/system/update")

    payload = diverged.json()
    assert diverged.status_code == 200, payload
    assert payload["ok"] is False
    assert "diverged" in payload["error"]
    assert "manually" in payload["error"]
    assert [(step["name"], step["ok"]) for step in payload["steps"]] == [("preflight", False)]
    assert _git(work, "rev-parse", "HEAD") == local_head
    assert (work / "LOCAL.md").is_file()
    assert not (tmp_path / "runs" / "backups").exists()
    assert exits == []
    assert app.state.draining is False
    # The database keeps serving: the refusal did not take the server down.
    assert client.get("/sessions").status_code == 200
    # ... and the diverged refusal left the live database exactly as it was.
    assert _live_db_state(db_path) == before_db


# ---------------------------------------------------------------------------
# Criterion 4: network login + remember, loopback open, Bearer for machines
# ---------------------------------------------------------------------------


@pytest.fixture()
def auth_app_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., FastAPI]]:
    """Factory for apps sharing one configured password file in tmp."""
    auth_file = tmp_path / "auth.json"
    save_auth(auth_file, make_record("alice", PASSWORD))
    monkeypatch.setenv("LOOM_AUTH_FILE", str(auth_file))
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    apps: list[FastAPI] = []

    def _factory(**overrides: object) -> FastAPI:
        index = len(apps)
        config = graph_config(
            tmp_path,
            db_path=str(tmp_path / f"loom-{index}.db"),
            artifact_root=str(tmp_path / f"runs-{index}"),
            **overrides,
        )
        app = create_app(config)
        apps.append(app)
        return app

    yield _factory
    for app in apps:
        app.state.store.close()


def test_criterion_4_login_remember_loopback_and_bearer(
    auth_app_factory: Callable[..., FastAPI],
) -> None:
    """The second PC logs in once and keeps the session; loopback and Bearer too."""
    app = auth_app_factory(api_token=BEARER_TOKEN)
    anonymous = TestClient(app, client=REMOTE)

    me = anonymous.get("/auth/me").json()
    assert me["authenticated"] is False
    assert me["auth_required"] is True
    assert anonymous.get("/sessions").status_code == 401

    login = anonymous.post(
        "/auth/login",
        json={"username": "alice", "password": PASSWORD, "remember": True},
    )
    assert login.status_code == 200
    assert login.json() == {"ok": True, "open_mode": False}
    cookie = login.headers["set-cookie"].lower()
    assert f"{LOGIN_COOKIE}=" in cookie
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert "max-age=2592000" in cookie  # 30 days: "remember me" (spec §3.1)

    remembered = login.cookies[LOGIN_COOKIE]
    # A browser restart (and a server restart) must not ask for the password
    # again: the cookie is signed with a key derived from the stored hash.
    restarted = TestClient(auth_app_factory(api_token=BEARER_TOKEN), client=REMOTE)
    restarted.cookies.set(LOGIN_COOKIE, remembered)
    assert restarted.get("/sessions").status_code == 200
    restarted_me = restarted.get("/auth/me").json()
    assert restarted_me["authenticated"] is True
    assert restarted_me["username"] == "alice"

    # The laptop itself needs no login at all (spec §3.2).
    laptop = TestClient(app, client=LOCAL)
    assert laptop.get("/sessions").status_code == 200
    laptop_me = laptop.get("/auth/me").json()
    assert laptop_me["open_mode"] is True
    assert laptop_me["auth_required"] is False

    # Machines keep the bearer header, unchanged by the password login.
    machine = TestClient(app, client=REMOTE)
    assert machine.get("/sessions").status_code == 401
    assert (
        machine.get("/sessions", headers={"Authorization": f"Bearer {BEARER_TOKEN}"}).status_code
        == 200
    )

    # Logout drops the password session (idempotent).
    anonymous.post("/auth/logout")
    assert anonymous.get("/sessions").status_code == 401


# ---------------------------------------------------------------------------
# Criterion 5: six wrong attempts are throttled and reveal nothing
# ---------------------------------------------------------------------------


def test_criterion_5_six_wrong_attempts_are_throttled_and_reveal_nothing(
    auth_app_factory: Callable[..., FastAPI],
) -> None:
    """The 6th attempt is a 429 with a growing Retry-After; users stay hidden."""
    clock = [1_000.0]
    app = auth_app_factory()
    app.state.login_limiter = RateLimiter(now=lambda: clock[0])
    client = TestClient(app, client=REMOTE)

    # An unknown user and a wrong password are byte-identical answers.
    unknown = client.post("/auth/login", json={"username": "mallory", "password": PASSWORD})
    wrong = client.post("/auth/login", json={"username": "alice", "password": "nope"})
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.content == wrong.content == b'{"detail":"invalid credentials"}'
    assert set(unknown.headers) == set(wrong.headers)
    assert "set-cookie" not in unknown.headers

    for _ in range(3):
        assert (
            client.post("/auth/login", json={"username": "alice", "password": "nope"}).status_code
            == 401
        )

    # The 6th attempt is refused even with the right password: guessing slows down.
    blocked = client.post("/auth/login", json={"username": "alice", "password": PASSWORD})
    assert blocked.status_code == 429
    assert blocked.json() == {"detail": "too many attempts"}
    retry_after = int(blocked.headers["retry-after"])
    assert retry_after >= 2

    clock[0] += 1.0
    later = client.post("/auth/login", json={"username": "alice", "password": PASSWORD})
    assert later.status_code == 429
    assert int(later.headers["retry-after"]) > retry_after
    # The throttle says nothing about which accounts exist.
    assert later.json() == {"detail": "too many attempts"}


# ---------------------------------------------------------------------------
# Criterion 6: native Windows gets an instruction, not a crash
# ---------------------------------------------------------------------------


def test_criterion_6_native_windows_prints_a_wsl2_instruction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every entry point refuses on native Windows with the WSL2/Docker route."""
    monkeypatch.setattr(sys, "platform", "win32")

    for argv in ([], ["serve"], ["update"], ["doctor"]):
        result = runner.invoke(cli_app, argv)

        assert result.exit_code == 1, (argv, result.output)
        assert "WSL2" in result.output, (argv, result.output)
        assert "Docker" in result.output, (argv, result.output)
        assert "Traceback" not in result.output
    # The README tells the same story for an operator who has not run the CLI yet.
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "WSL2" in readme
    assert "docker compose" in readme


# ---------------------------------------------------------------------------
# The container deployment reports itself as one and cannot offer the button
# ---------------------------------------------------------------------------


def _compose_service_block(compose: str, name: str) -> str:
    """The text of one ``docker-compose.yml`` service (two-space key to key)."""
    marker = f"\n  {name}:\n"
    assert marker in compose, f"service {name!r} is missing from docker-compose.yml"
    rest = compose.split(marker, 1)[1]
    end = re.search(r"\n  [a-z][\w-]*:\n", rest)
    return rest if end is None else rest[: end.start()]


def _compose_service_names(compose: str) -> list[str]:
    """Every service key under the top-level ``services:`` map."""
    section = compose.split("\nservices:\n", 1)[1]
    end = re.search(r"\n[a-z][\w-]*:\n", section)
    if end is not None:
        section = section[: end.start()]
    return re.findall(r"^  ([a-z][\w-]+):$", section, re.MULTILINE)


def test_shipped_container_sets_the_docker_deploy_kind() -> None:
    """The image and compose declare ``docker``: no button, no self-update.

    The image ships no ``scripts/update.sh`` and cannot rebuild itself, so a
    container that reported ``native`` would advertise an update button that
    fails on the missing script. The Dockerfile sets the flag for any container
    run of the image; ``docker-compose.yml`` passes it in each service's
    ``environment:`` block, which beats a stale ``.env`` value.
    """
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^\s+LOOM_DEPLOY=docker\b", dockerfile, re.MULTILINE), "Dockerfile"

    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    services = _compose_service_names(compose)
    assert services, "no services parsed from docker-compose.yml"
    for service in services:
        assert "- LOOM_DEPLOY=docker" in _compose_service_block(compose, service), service


def test_docker_deployment_hides_the_button_and_refuses_the_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``docker`` deployment: ``deploy=docker``, no button, `409` with the host command."""
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    config = graph_config(tmp_path, db_path=str(tmp_path / "loom.db"), deploy_kind="docker")
    app = create_app(config)
    try:
        # A tmp repo root keeps the probe off the checkout (and the network).
        app.state.update_ops = UpdateOps(repo_root=tmp_path, ui_update_supported=False)
        client = TestClient(app)

        assert client.get("/system/version").json()["deploy"] == "docker"
        assert client.get("/system/update-check").json()["ui_update_supported"] is False
        refused = client.post("/system/update")
        assert refused.status_code == 409
        assert "docker compose build --pull" in refused.json()["detail"]
        # Nothing was drained: the refusal is not a half-started update.
        assert app.state.draining is False
    finally:
        app.state.store.close()


# ---------------------------------------------------------------------------
# The deployment guide this task ships is part of the acceptance surface
# ---------------------------------------------------------------------------


def _markdown_section(text: str, heading: str) -> str:
    """Body of one Markdown section: up to the next heading of the same level.

    The documentation assertions are scoped to the section that must carry the
    claim, so a snippet sitting in an unrelated paragraph cannot satisfy them (a
    ``uv tool install .`` in the Windows bullet is not the install guide, and a
    ``docker compose build --pull`` in the update section is not the container
    runbook).
    """
    lines = text.splitlines()
    pattern = re.compile(rf"^(#{{1,6}}) {re.escape(heading)}$")
    in_fence = False
    for index, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = pattern.match(line)
        if match is None:
            continue
        level = len(match.group(1))
        body: list[str] = []
        fence = False
        for following in lines[index + 1 :]:
            if following.lstrip().startswith("```"):
                fence = not fence
                body.append(following)
                continue
            if not fence:
                next_heading = re.match(r"^(#{1,6}) ", following)
                if next_heading is not None and len(next_heading.group(1)) <= level:
                    break
            body.append(following)
        return "\n".join(body)
    raise AssertionError(f"missing Markdown section {heading!r}")


def test_deployment_docs_cover_the_launcher_login_and_update_contract() -> None:
    """README, docs/api.md and .env.example describe exactly what ships."""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    api_doc = (REPO_ROOT / "docs" / "api.md").read_text(encoding="utf-8")
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")

    # Native install → bare `loom` → password login → updates → restart wrapper.
    install = _markdown_section(readme, "Install and start")
    for snippet in ("uv tool install .", "LOOM_OPEN_BROWSER", "scripts/loom-serve.sh"):
        assert snippet in install, snippet
    # The update button only restarts anything when a wrapper owns the process.
    assert "restart wrapper" in install.lower(), "the wrapper caveat is missing"

    login = _markdown_section(readme, "Password login")
    assert "loom set-password" in login

    updates = _markdown_section(readme, "Updates: button and CLI")
    for snippet in ("loom update", "scripts/loom-serve.sh", "Restart=always"):
        assert snippet in updates, snippet

    windows = _markdown_section(readme, "Windows")
    assert "WSL2" in windows
    assert "Docker Desktop" in windows

    container_ops = _markdown_section(readme, "Day-2 container operations")
    assert "docker compose build --pull" in container_ops

    # A same-host reverse proxy makes every client look local: the guide says so.
    security = _markdown_section(readme, "Security model")
    assert "reverse proxy" in security.lower()

    # The system and login endpoints are in the API reference.
    system_doc = _markdown_section(api_doc, "System endpoints")
    for path in ("/system/version", "/system/update-check", "/system/drain", "/system/update"):
        assert path in system_doc, path
    auth_endpoints = _markdown_section(api_doc, "Authentication endpoints")
    for path in ("/auth/login", "/auth/logout", "/auth/me"):
        assert path in auth_endpoints, path
    # Bearer stays the machine path and the password cookie the browser one.
    auth_doc = _markdown_section(api_doc, "Authentication")
    assert "Bearer" in auth_doc
    assert "HttpOnly" in auth_doc
    assert "Retry-After" in auth_doc
    assert "reverse proxy" in auth_doc.lower()
    # The new knobs are in the example environment file.
    for name in (
        "LOOM_AUTH_FILE",
        "LOOM_OPEN_BROWSER",
        "LOOM_DEPLOY",
        "LOOM_UPDATE_CHECK_INTERVAL_S",
        "LOOM_DRAIN_TIMEOUT_S",
        "LOOM_BACKUPS_DIR",
    ):
        assert name in env_example, name


def test_acceptance_checkout_uses_the_shipped_update_script() -> None:
    """The script the acceptance scenarios drive is the one in the repository."""
    assert UPDATE_SCRIPT.is_file()
    body = UPDATE_SCRIPT.read_text(encoding="utf-8")
    for marker in (
        "step preflight",
        "step backup",
        "step drain",
        "step pull",
        "step sync",
        "git pull --ff-only",
        "uv sync --frozen",
    ):
        assert marker in body, marker
    # The wrapper restarts the server; the script itself never reboots anything.
    wrapper = (REPO_ROOT / "scripts" / "loom-serve.sh").read_text(encoding="utf-8")
    assert "loom serve" in wrapper
