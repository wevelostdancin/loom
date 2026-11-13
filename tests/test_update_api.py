"""``/system/update``: the authenticated proxy to the updater service.

The API never pulls an image itself: it drains, asks the updater sibling and
answers 202 before the containers are recreated. These tests replace the HTTP
client with an ``httpx.MockTransport`` and script the service, so no Docker
daemon or network is involved.
"""

from __future__ import annotations

import itertools
import json
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.server.api import _git_head, create_app
from loom.update.state import write_state
from tests.support.fake_step_runner import graph_config, make_data_dir

AppFactory = Callable[..., FastAPI]


@pytest.fixture()
def webapp_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>Loom</title>\n", encoding="utf-8")
    return dist


@pytest.fixture()
def make_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, webapp_dist: Path
) -> Iterator[AppFactory]:
    """Apps with isolated DB/artifacts and the update config under test."""
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    monkeypatch.delenv("LOOM_DEPLOY", raising=False)
    apps: list[FastAPI] = []
    sequence = itertools.count()

    def _factory(**overrides: Any) -> FastAPI:
        index = next(sequence)
        make_data_dir(tmp_path)
        config = graph_config(
            tmp_path,
            db_path=str(tmp_path / f"loom-{index}.db"),
            artifact_root=str(tmp_path / f"artifacts-{index}"),
            webapp_dist=str(webapp_dist),
            drain_timeout_s=0,
            **overrides,
        )
        app = create_app(config)
        apps.append(app)
        return app

    yield _factory
    for app in apps:
        app.state.store.close()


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


def _wait_until(predicate: Callable[[], bool], timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)


def mock_updater(app: FastAPI, handler: Callable[[httpx.Request], httpx.Response]) -> None:
    app.state.update_http = httpx.Client(transport=httpx.MockTransport(handler))


def docker_app(factory: AppFactory, **overrides: Any) -> FastAPI:
    values: dict[str, Any] = {
        "deploy_kind": "docker",
        "updater_url": "http://updater:8099",
        "update_image": "ghcr.io/acme/loom:main",
        "update_state": "",
    }
    values.update(overrides)
    return factory(**values)


# ---------------------------------------------------------------------------
# GET /system/update
# ---------------------------------------------------------------------------


def test_check_reports_a_native_deployment(make_app: AppFactory) -> None:
    body = TestClient(make_app()).get("/system/update").json()

    assert body["supported"] is False
    assert body["reason"] == "native"
    assert "loom update" in body["detail"]


def test_check_reports_a_missing_updater(make_app: AppFactory) -> None:
    app = make_app(deploy_kind="docker", update_image="img")

    body = TestClient(app).get("/system/update").json()

    assert body["supported"] is False
    assert body["reason"] == "not-configured"


def test_check_proxies_the_updater_and_passes_refresh(make_app: AppFactory) -> None:
    app = docker_app(make_app, updater_token="s3cret")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "supported": True,
                "available": True,
                "image": "ghcr.io/acme/loom:main",
                "current_digest": "sha256:old",
                "latest_digest": "sha256:new",
                "checked_at": "2026-11-13T07:00:00+00:00",
                "reason": None,
                "detail": None,
            },
        )

    mock_updater(app, handler)
    body = TestClient(app).get("/system/update?refresh=1").json()

    assert seen[0].url.path == "/check"
    assert seen[0].url.params.get("refresh") == "1"
    assert seen[0].headers["authorization"] == "Bearer s3cret"
    assert body["available"] is True
    assert body["current_digest"] == "sha256:old"
    assert body["latest_digest"] == "sha256:new"


def test_check_reports_unknown_when_the_updater_is_down(make_app: AppFactory) -> None:
    app = docker_app(make_app)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="registry timeout")

    mock_updater(app, handler)
    body = TestClient(app).get("/system/update").json()

    assert body["supported"] is True
    assert body["available"] is None
    assert "updater unavailable" in body["detail"]


# ---------------------------------------------------------------------------
# POST /system/update
# ---------------------------------------------------------------------------


def test_update_drains_then_triggers_the_updater(make_app: AppFactory) -> None:
    app = docker_app(make_app)
    app.state.service = FakeService(active=["s1"])
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(202, json={"started": True})

    mock_updater(app, handler)
    response = TestClient(app).post("/system/update")

    assert response.status_code == 202
    assert response.json()["started"] is True
    assert app.state.draining is True
    assert app.state.updating is True
    assert app.state.service.cancelled == ["s1"]
    assert calls[0].url.path == "/apply"
    assert json.loads(calls[0].content) == {"image": "ghcr.io/acme/loom:main"}


def test_update_lifts_maintenance_when_the_updater_is_unreachable(make_app: AppFactory) -> None:
    app = docker_app(make_app)
    app.state.service = FakeService()

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to updater", request=request)

    mock_updater(app, handler)
    response = TestClient(app).post("/system/update")

    assert response.status_code == 503
    assert "maintenance was lifted" in response.json()["detail"]
    assert app.state.draining is False
    assert app.state.updating is False


def test_update_refuses_a_native_deployment(make_app: AppFactory) -> None:
    response = TestClient(make_app()).post("/system/update")

    assert response.status_code == 409
    assert "loom update" in response.json()["detail"]


def test_update_refuses_a_second_run(make_app: AppFactory) -> None:
    app = docker_app(make_app)
    app.state.updating = True

    response = TestClient(app).post("/system/update")

    assert response.status_code == 409
    assert "already running" in response.json()["detail"]


def test_update_refuses_when_the_audit_journal_is_unavailable(
    make_app: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = docker_app(make_app)
    app.state.service = FakeService()

    def no_journal(*args: Any, **kwargs: Any) -> None:
        raise api_module.AuditJournalError("audit key is missing")

    monkeypatch.setattr(app.state.store, "add_audit", no_journal)
    response = TestClient(app).post("/system/update")

    assert response.status_code == 503
    assert "audit key is missing" in response.json()["detail"]
    assert app.state.draining is False
    assert app.state.updating is False


def test_update_lifts_maintenance_when_the_drain_fails(make_app: AppFactory) -> None:
    app = docker_app(make_app)

    class Exploding:
        def active_session_ids(self) -> list[str]:
            raise RuntimeError("store is gone")

        def cancel_session(self, session_id: str) -> str:
            return "cancelled"

    app.state.service = Exploding()
    response = TestClient(app).post("/system/update")

    assert response.status_code == 500
    assert "maintenance was lifted" in response.json()["detail"]
    assert app.state.draining is False
    assert app.state.updating is False


# ---------------------------------------------------------------------------
# GET /system/update/status and the watchdog seam
# ---------------------------------------------------------------------------


def test_status_reads_the_shared_state_file(make_app: AppFactory) -> None:
    app = docker_app(make_app)
    write_state(
        app.state.config.update_state,
        {"state": "restarting", "detail": "пересоздаю контейнеры", "started_at": "then"},
    )

    body = TestClient(app).get("/system/update/status").json()

    assert body["state"] == "restarting"
    assert body["detail"] == "пересоздаю контейнеры"
    assert body["started_at"] == "then"


def test_status_is_idle_without_a_state_file(make_app: AppFactory) -> None:
    body = TestClient(docker_app(make_app)).get("/system/update/status").json()

    assert body["state"] == "idle"


def test_watch_update_lifts_maintenance_on_a_failed_state(
    make_app: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = docker_app(make_app)
    app.state.draining = True
    app.state.updating = True
    write_state(
        app.state.config.update_state,
        {"state": "failed", "updated_at": "2999-01-01T00:00:00+00:00", "detail": "pull denied"},
    )
    monkeypatch.setattr(api_module, "_UPDATE_WATCH_S", 0.01)
    monkeypatch.setattr(api_module.logger, "warning", lambda *args, **kwargs: None)

    api_module._watch_update(app, "2026-01-01T00:00:00+00:00")
    _wait_until(lambda: not app.state.draining)

    assert app.state.draining is False
    assert app.state.updating is False


def test_watch_update_lifts_maintenance_on_a_timeout(
    make_app: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = docker_app(make_app, update_timeout_s=0)
    app.state.draining = True
    app.state.updating = True
    monkeypatch.setattr(api_module.logger, "warning", lambda *args, **kwargs: None)

    api_module._watch_update(app, "2999-01-01T00:00:00+00:00")
    _wait_until(lambda: not app.state.draining)

    assert app.state.draining is False
    assert app.state.updating is False


def test_lift_maintenance_clears_both_flags(make_app: AppFactory) -> None:
    app = make_app()
    app.state.draining = True
    app.state.updating = True

    api_module._lift_update_maintenance(app, "test")

    assert app.state.draining is False
    assert app.state.updating is False


# ---------------------------------------------------------------------------
# version: the image build commit is the fallback outside a checkout
# ---------------------------------------------------------------------------


def test_version_uses_the_image_commit_outside_a_checkout(
    make_app: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOOM_GIT_SHA", "feedface")

    def no_git(*args: Any, **kwargs: Any) -> Any:
        raise OSError("git is not installed")

    monkeypatch.setattr(api_module.subprocess, "run", no_git)
    app = make_app()
    app.state.git_head = _git_head

    body = TestClient(app).get("/system/version").json()

    assert body["commit"] == "feedface"


def test_version_reports_null_when_neither_git_nor_image_label_exists(
    make_app: AppFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOOM_GIT_SHA", raising=False)

    def no_git(*args: Any, **kwargs: Any) -> Any:
        raise OSError("git is not installed")

    monkeypatch.setattr(api_module.subprocess, "run", no_git)
    app = make_app()
    app.state.git_head = _git_head

    body = TestClient(app).get("/system/version").json()

    assert body["commit"] is None
