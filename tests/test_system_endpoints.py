"""Tests for the ``/system/*`` surface: version and drain.

The update check is gone (the browser no longer self-updates); the version route
reports the checkout commit through a replaceable seam (``app.state.git_head``),
and the drain endpoint is exercised with a scripted service.
"""

from __future__ import annotations

import itertools
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

import loom
import loom.server.api as api_module
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService
from tests.conftest import FakeLLM
from tests.support.fake_step_runner import FakeStepRunner, graph_config, make_data_dir

AppFactory = Callable[..., FastAPI]


@pytest.fixture()
def webapp_dist(tmp_path: Path) -> Path:
    """Minimal built SPA, so the fallback would answer HTML if it caught /system."""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>Loom</title>\n", encoding="utf-8")
    return dist


@pytest.fixture()
def make_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, webapp_dist: Path
) -> Iterator[AppFactory]:
    """Factory for apps with an isolated DB/artifacts/dist and fakes wired in."""
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    apps: list[FastAPI] = []
    sequence = itertools.count()

    def _factory() -> FastAPI:
        index = next(sequence)
        make_data_dir(tmp_path)
        config = graph_config(
            tmp_path,
            db_path=str(tmp_path / f"loom-{index}.db"),
            artifact_root=str(tmp_path / f"artifacts-{index}"),
            webapp_dist=str(webapp_dist),
        )
        app = create_app(config)
        app.state.service = SessionRunnerService(
            app.state.store,
            config,
            llm=FakeLLM([AIMessage(content="<solution>ok</solution>")]),
            step_runner=FakeStepRunner(trace=True),
        )
        apps.append(app)
        return app

    yield _factory
    for app in apps:
        app.state.store.close()


def test_version_endpoint_reports_version_commit_and_deploy(
    make_app: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /system/version names the build, the commit and the deploy kind."""
    app = make_app()
    app.state.git_head = lambda: "abc1234"
    client = TestClient(app)

    response = client.get("/system/version")
    assert response.status_code == 200
    body = response.json()
    assert body["version"] == loom.__version__
    assert body["commit"] == "abc1234"
    assert body["deploy"] == "native"
    assert datetime.fromisoformat(body["started_at"])

    monkeypatch.setenv("LOOM_DEPLOY", "docker")
    docker_app = make_app()
    docker_app.state.git_head = lambda: "abc1234"
    docker_body = TestClient(docker_app).get("/system/version").json()
    assert docker_body["deploy"] == "docker"


def test_version_reports_no_commit_outside_a_checkout(make_app: AppFactory) -> None:
    """A deployment without git metadata answers ``commit: null`` instead of failing."""
    app = make_app()
    app.state.git_head = lambda: None

    body = TestClient(app).get("/system/version").json()

    assert body["commit"] is None


def test_system_routes_require_the_bearer_token(
    make_app: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The version route sits behind the same auth dependency as the rest of the API."""
    monkeypatch.setenv("LOOM_API_TOKEN", "s3cret-token")
    app = make_app()
    app.state.git_head = lambda: "aaa"
    client = TestClient(app)

    assert client.get("/system/version").status_code == 401
    headers = {"Authorization": "Bearer s3cret-token"}
    assert client.get("/system/version", headers=headers).status_code == 200


def test_system_prefix_answers_json_404_not_spa(make_app: AppFactory) -> None:
    """Unknown /system paths stay JSON 404 instead of the SPA shell."""
    client = TestClient(make_app())

    response = client.get("/system/nope")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")


# ---------------------------------------------------------------------------
# POST /system/drain
# ---------------------------------------------------------------------------


class FakeService:
    """A session service with scripted active sessions (drain seam)."""

    def __init__(self, active: list[str] | None = None) -> None:
        self.active = list(active or [])
        self.cancelled: list[str] = []

    def active_session_ids(self) -> list[str]:
        return list(self.active)

    def cancel_session(self, session_id: str) -> str:
        self.cancelled.append(session_id)
        self.active = [item for item in self.active if item != session_id]
        return "cancelled"


class ExplodingService(FakeService):
    """A service whose session query fails (an unexpected drain error)."""

    def active_session_ids(self) -> list[str]:
        raise RuntimeError("the store is unavailable")


def _app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **overrides: object) -> FastAPI:
    """App with nextflow mocked, a tmp database and the given config overrides."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LOOM_SOURCE", "OpenAI")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    make_data_dir(tmp_path)
    return create_app(graph_config(tmp_path, **overrides))


def test_drain_waits_for_active_sessions_then_proceeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The endpoint cancels what outlives the timeout and keeps maintenance on."""
    app = _app(tmp_path, monkeypatch, drain_timeout_s=0)
    app.state.service = FakeService(active=["s2"])
    client = TestClient(app)

    started = time.monotonic()
    response = client.post("/system/drain")

    assert response.status_code == 200
    assert response.json() == {"draining": True, "active_sessions": 1}
    assert app.state.draining is True
    assert app.state.service.cancelled == ["s2"]
    assert time.monotonic() - started < 5.0
    refused = client.post("/sessions", json={"task_text": "t"})
    assert refused.status_code == 503
    app.state.store.close()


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
    app.state.store.close()
