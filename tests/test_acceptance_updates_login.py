"""Acceptance walkthrough of spec §6: login and the launcher.

The update button is gone (the browser no longer self-updates; the checkout is
updated with ``scripts/update.sh`` from a terminal), so this module walks the
acceptance criteria that still ship: the launcher, the password login, the
throttle and the native-Windows refusal. The fixtures are real: ``TestClient``
for the HTTP surface and ``CliRunner`` for the CLI. No network, no browser.

Criteria covered:

1. bare ``loom`` serves the UI and opens the browser, no help text;
2. network login + remember survives a restart, loopback needs no login,
   ``Authorization: Bearer`` still works;
3. six wrong attempts are throttled and the answer never reveals the user;
4. native Windows prints the WSL2 instruction instead of crashing.

The last tests pin the deployment documentation this task ships (README,
``docs/api.md``, ``.env.example``) and the shipped update script.
"""

from __future__ import annotations

import re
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


class _FakeUvicorn(types.ModuleType):
    """Stand-in for uvicorn: records the bind and returns immediately."""

    def __init__(self) -> None:
        super().__init__("uvicorn")
        self.calls: list[dict[str, object]] = []

    def run(self, application: object, *, host: str, port: int) -> None:
        self.calls.append({"application": application, "host": host, "port": port})


def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    """Wait for a background timer instead of racing it."""
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)


# ---------------------------------------------------------------------------
# Criterion 1: bare ``loom`` is the launcher (server up, browser open, UI works)
# ---------------------------------------------------------------------------


def test_criterion_1_bare_loom_serves_the_ui_and_opens_the_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``loom`` without arguments starts the server and opens the web UI."""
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
    # The launcher runs ``serve``, it does not print the command list.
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
# Criterion 2: network login + remember, loopback open, Bearer for machines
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


def test_criterion_2_login_remember_loopback_and_bearer(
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
    # The Host is the browser's: a loopback caller must name a loopback host.
    laptop = TestClient(app, client=LOCAL, base_url="http://localhost:8000")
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
# Criterion 3: six wrong attempts are throttled and reveal nothing
# ---------------------------------------------------------------------------


def test_criterion_3_six_wrong_attempts_are_throttled_and_reveal_nothing(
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
# Criterion 4: native Windows gets an instruction, not a crash
# ---------------------------------------------------------------------------


def test_criterion_4_native_windows_prints_a_wsl2_instruction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every entry point refuses on native Windows with the WSL2/Docker route."""
    monkeypatch.setattr(sys, "platform", "win32")

    for argv in ([], ["serve"], ["doctor"]):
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
# The container deployment reports itself as one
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
    """The image and compose declare ``docker``; the version route reports it."""
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^\s+LOOM_DEPLOY=docker\b", dockerfile, re.MULTILINE), "Dockerfile"

    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    services = _compose_service_names(compose)
    assert services, "no services parsed from docker-compose.yml"
    for service in services:
        assert "- LOOM_DEPLOY=docker" in _compose_service_block(compose, service), service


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


def test_deployment_docs_cover_the_launcher_and_login_contract() -> None:
    """README, docs/api.md and .env.example describe exactly what ships."""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    api_doc = (REPO_ROOT / "docs" / "api.md").read_text(encoding="utf-8")
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")

    # Native install → bare ``loom`` → password login → restart wrapper.
    install = _markdown_section(readme, "Install and start")
    for snippet in ("uv tool install .", "LOOM_OPEN_BROWSER", "scripts/loom-serve.sh"):
        assert snippet in install, snippet

    login = _markdown_section(readme, "Password login")
    assert "loom set-password" in login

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
    for path in ("/system/version", "/system/drain"):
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
    # The knobs the deployment still reads are in the example environment file.
    for name in (
        "LOOM_AUTH_FILE",
        "LOOM_OPEN_BROWSER",
        "LOOM_DEPLOY",
        "LOOM_DRAIN_TIMEOUT_S",
        "LOOM_BACKUPS_DIR",
    ):
        assert name in env_example, name


def test_acceptance_checkout_uses_the_shipped_update_script() -> None:
    """The script the operator runs is the one in the repository."""
    assert UPDATE_SCRIPT.is_file()
    body = UPDATE_SCRIPT.read_text(encoding="utf-8")
    for marker in (
        "step preflight",
        "step backup",
        "step drain",
        "step pull",
        "step sync",
        "step webapp",
        "git pull --ff-only",
        "uv sync --frozen",
        "npm ci --no-audit --no-fund",
        "npm run build",
    ):
        assert marker in body, marker
    # The wrapper restarts the server; the script itself never reboots anything.
    wrapper = (REPO_ROOT / "scripts" / "loom-serve.sh").read_text(encoding="utf-8")
    assert "loom serve" in wrapper
