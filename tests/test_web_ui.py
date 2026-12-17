"""Tests for the browser-facing web API (WP11): cookie auth, session browser,
journal replay, artifacts, batches, SPA hosting and the SSE contract.

Every test gets a fresh sqlite database, artifact root and SPA dist directory.
The LLM and Nextflow are faked, and store timestamps come from a deterministic
clock so ordering assertions never race (or sleep).
"""

from __future__ import annotations

import io
import itertools
import json
import os
import re
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

import loom.server.api as api_module
import loom.store.store as store_module
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService
from loom.server.web_ui import SESSION_COOKIE, make_cookie, verify_cookie
from tests.conftest import FakeLLM
from tests.support.fake_step_runner import FakeStepRunner, graph_config, make_data_dir

TOKEN = "s3cret"

AppFactory = Callable[..., FastAPI]


@pytest.fixture()
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the store clock with a strictly increasing one (no sleeps).

    Session ordering is ``created_at DESC``; real timestamps can collide when
    several sessions are created in the same microsecond, which would make the
    ordering assertions flaky. A monotonic fake clock makes them deterministic.
    """
    base = datetime(2026, 1, 1, tzinfo=UTC)
    counter = itertools.count(1)

    def _now() -> str:
        return (base + timedelta(seconds=next(counter))).isoformat()

    monkeypatch.setattr(store_module, "_now", _now)


@pytest.fixture()
def webapp_dist(tmp_path: Path) -> Path:
    """Minimal built SPA: an index shell plus one hashed-style asset."""
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text(
        "<!doctype html><html><head><title>Loom</title></head>"
        '<body><div id="app"></div></body></html>\n',
        encoding="utf-8",
    )
    (assets / "app.js").write_text("console.log('loom-webapp');\n", encoding="utf-8")
    return dist


@pytest.fixture()
def make_app(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    webapp_dist: Path,
    fake_clock: None,
) -> Callable[..., FastAPI]:
    """Factory for apps with isolated DB/artifacts/dist and fakes wired in."""
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    apps: list[FastAPI] = []
    sequence = itertools.count()

    def _factory(
        *,
        api_token: str | None = None,
        webapp_dist_path: Path | None = None,
    ) -> FastAPI:
        index = next(sequence)
        make_data_dir(tmp_path)
        config = graph_config(
            tmp_path,
            db_path=str(tmp_path / f"loom-{index}.db"),
            artifact_root=str(tmp_path / f"artifacts-{index}"),
            webapp_dist=str(webapp_dist_path if webapp_dist_path is not None else webapp_dist),
            api_token=api_token,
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


@pytest.fixture()
def client(make_app: Callable[..., FastAPI]) -> TestClient:
    """Unauthenticated (open mode) client with the fake SPA dist."""
    test_client = TestClient(make_app())
    yield test_client
    test_client.close()


def _create(client: TestClient, task_text: str) -> str:
    """Create a session over HTTP and return its id."""
    response = client.post("/sessions", json={"task_text": task_text})
    assert response.status_code == 201
    return response.json()["session_id"]


def _token_client(make_app: Callable[..., FastAPI], **kwargs) -> TestClient:
    """Token-mode client (no redirect following unless overridden)."""
    return TestClient(make_app(api_token=TOKEN, **kwargs), follow_redirects=False)


def _login(client: TestClient) -> None:
    """Exchange the token for the session cookie on ``client``."""
    response = client.post("/auth/session", json={"token": TOKEN})
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# 1. Cookie helpers
# ---------------------------------------------------------------------------


def test_cookie_round_trip() -> None:
    """A cookie signed by make_cookie verifies until its expiry stamp."""
    value = make_cookie("secret", now=1_000, max_age=60)
    expires_raw, signature = value.split(".", 1)
    assert int(expires_raw) == 1_060
    assert signature
    assert verify_cookie("secret", value, now=1_000) is True
    assert verify_cookie("secret", value, now=1_060) is True


def test_cookie_expired_is_rejected() -> None:
    """verify_cookie rejects a correctly signed cookie past its expiry."""
    value = make_cookie("secret", now=1_000, max_age=60)
    assert verify_cookie("secret", value, now=1_061) is False


def test_cookie_tampered_signature_is_rejected() -> None:
    """Any change to the HMAC — or the expiry it covers — invalidates it."""
    value = make_cookie("secret", now=1_000, max_age=60)
    expires_raw, signature = value.split(".", 1)
    replacement = "0" if signature[0] != "0" else "1"
    tampered = f"{expires_raw}.{replacement}{signature[1:]}"
    assert verify_cookie("secret", tampered, now=1_000) is False
    assert verify_cookie("secret", f"{int(expires_raw) + 1}.{signature}", now=1_000) is False
    assert verify_cookie("other-secret", value, now=1_000) is False


@pytest.mark.parametrize("value", [None, "", "garbage", "not.a.cookie", "123.", ".abc"])
def test_cookie_garbage_is_rejected(value: str | None) -> None:
    """Missing or malformed cookie values never authenticate."""
    assert verify_cookie("secret", value, now=1_000) is False


# ---------------------------------------------------------------------------
# 2. Auth: open mode, token mode, cookie lifecycle, bearer path
# ---------------------------------------------------------------------------


def test_open_mode_auth_me_reports_authenticated(client: TestClient) -> None:
    """Without LOOM_API_TOKEN every caller is authenticated (open dev mode)."""
    body = client.get("/auth/me").json()
    assert body["authenticated"] is True
    assert body["open_mode"] is True
    assert body["cookie"] == SESSION_COOKIE
    assert body["mode"] == "pilot_single_user"


def test_open_mode_login_succeeds_without_token(client: TestClient) -> None:
    """Open mode accepts POST /auth/session without a real token and sets none."""
    response = client.post("/auth/session", json={"token": ""})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "open_mode": True}
    assert "set-cookie" not in response.headers


def test_token_mode_auth_me_is_unauthenticated(make_app: Callable[..., FastAPI]) -> None:
    """With a token configured, /auth/me is false until a cookie is presented."""
    client = TestClient(make_app(api_token=TOKEN))
    body = client.get("/auth/me").json()
    assert body["authenticated"] is False
    assert body["open_mode"] is False
    assert body["cookie"] == SESSION_COOKIE
    assert body["mode"] == "pilot_single_user"


def test_token_mode_login_with_wrong_token_is_401(make_app: Callable[..., FastAPI]) -> None:
    """The wrong launch token is rejected and no cookie is set."""
    client = TestClient(make_app(api_token=TOKEN), follow_redirects=False)
    response = client.post("/auth/session", json={"token": "wrong"})
    assert response.status_code == 401
    assert response.json()["detail"] == "invalid token"
    assert "set-cookie" not in response.headers


def test_token_mode_login_sets_httponly_strict_cookie(make_app: Callable[..., FastAPI]) -> None:
    """A correct token yields an HttpOnly, SameSite=Strict session cookie."""
    client = TestClient(make_app(api_token=TOKEN), follow_redirects=False)
    response = client.post("/auth/session", json={"token": TOKEN})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "open_mode": False}
    set_cookie = response.headers["set-cookie"]
    lowered = set_cookie.lower()
    assert f"{SESSION_COOKIE}=" in set_cookie
    assert "httponly" in lowered
    assert "samesite=strict" in lowered
    assert "path=/" in lowered


def test_cookie_authenticates_get_without_authorization(
    make_app: Callable[..., FastAPI],
) -> None:
    """After login the cookie alone opens GET /sessions (EventSource case)."""
    client = TestClient(make_app(api_token=TOKEN))
    _login(client)
    assert "Authorization" not in client.headers
    response = client.get("/sessions")
    assert response.status_code == 200
    assert response.json()["items"] == []


def test_cookie_authenticates_safe_post(make_app: Callable[..., FastAPI]) -> None:
    """An unsafe request with a valid cookie and same-origin context succeeds."""
    client = TestClient(make_app(api_token=TOKEN))
    _login(client)
    response = client.post(
        "/sessions",
        json={"task_text": "cookie post"},
        headers={"Sec-Fetch-Site": "same-origin"},
    )
    assert response.status_code == 201


def test_cookie_authenticated_cross_site_post_is_403(
    make_app: Callable[..., FastAPI],
) -> None:
    """Cookie auth on an unsafe method is fenced by Sec-Fetch-Site."""
    client = TestClient(make_app(api_token=TOKEN))
    _login(client)
    response = client.post(
        "/sessions",
        json={"task_text": "csrf attempt"},
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "cross-site request rejected"


def test_logout_deletes_the_cookie(make_app: Callable[..., FastAPI]) -> None:
    """POST /auth/logout drops the cookie so the next cookie-only GET is 401."""
    client = TestClient(make_app(api_token=TOKEN))
    _login(client)
    assert client.get("/sessions").status_code == 200
    logout = client.post("/auth/logout")
    assert logout.status_code == 200
    assert logout.json() == {"ok": True}
    assert client.get("/sessions").status_code == 401


def test_bearer_header_still_works_and_ignores_cookie_fence(
    make_app: Callable[..., FastAPI],
) -> None:
    """The CLI bearer path is unchanged: no cookie, and Sec-Fetch-Site is moot."""
    client = TestClient(make_app(api_token=TOKEN))
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert client.get("/sessions", headers=headers).status_code == 200
    response = client.post(
        "/sessions",
        json={"task_text": "bearer post"},
        headers={**headers, "Sec-Fetch-Site": "cross-site"},
    )
    assert response.status_code == 201


# ---------------------------------------------------------------------------
# 3. Session browser
# ---------------------------------------------------------------------------


def test_sessions_list_newest_first_with_pagination(client: TestClient) -> None:
    """GET /sessions is newest first, reports total, and slices limit/offset."""
    ids = [
        _create(client, "align reads alpha"),
        _create(client, "align reads beta"),
        _create(client, "100%_coverage sample"),
    ]
    body = client.get("/sessions").json()
    assert [item["session_id"] for item in body["items"]] == list(reversed(ids))
    assert body["total"] == 3
    assert body["limit"] == 30
    assert body["offset"] == 0

    page = client.get("/sessions", params={"limit": 1, "offset": 1}).json()
    assert [item["session_id"] for item in page["items"]] == [ids[1]]
    assert page["total"] == 3
    assert page["limit"] == 1
    assert page["offset"] == 1


def test_sessions_list_filters_by_status(client: TestClient) -> None:
    """?status= keeps only that lifecycle status; unknown values are 422."""
    ids = [_create(client, "first task"), _create(client, "second task")]
    client.app.state.store.update_status(ids[1], "done")

    body = client.get("/sessions", params={"status": "done"}).json()
    assert [item["session_id"] for item in body["items"]] == [ids[1]]
    assert body["total"] == 1

    response = client.get("/sessions", params={"status": "bogus"})
    assert response.status_code == 422
    assert "bogus" in response.json()["detail"]


def test_sessions_list_q_is_literal_substring(client: TestClient) -> None:
    """?q= is a plain substring: shared words match, % and _ stay literal."""
    alpha = _create(client, "align reads alpha")
    beta = _create(client, "align reads beta")
    literal = _create(client, "100%_coverage sample")

    shared = client.get("/sessions", params={"q": "align reads"}).json()
    assert {item["session_id"] for item in shared["items"]} == {alpha, beta}
    assert shared["total"] == 2

    # If %/_ leaked into the LIKE pattern this would match "align reads …" too.
    percent = client.get("/sessions", params={"q": "%_"}).json()
    assert [item["session_id"] for item in percent["items"]] == [literal]
    assert percent["total"] == 1


def test_sessions_list_decorates_pending_and_report(client: TestClient) -> None:
    """Each row carries the HITL gate type and whether a report artifact exists."""
    pending_id = _create(client, "waiting for a human")
    report_id = _create(client, "finished with a report")
    plain_id = _create(client, "nothing to decorate")
    store = client.app.state.store
    store.set_pending(pending_id, "plan", json.dumps({"step": "plan"}))
    store.add_artifact(report_id, "report", f"runs/{report_id}/report.md")

    items = {item["session_id"]: item for item in client.get("/sessions").json()["items"]}
    assert items[pending_id]["pending_type"] == "plan"
    assert items[pending_id]["has_report"] is False
    assert items[report_id]["pending_type"] is None
    assert items[report_id]["has_report"] is True
    assert items[plain_id]["pending_type"] is None
    assert items[plain_id]["has_report"] is False


def test_sessions_list_exposes_batch_id(client: TestClient) -> None:
    """A batch session's summary carries the batch id; interactive ones do not."""
    client.app.state.store.create_session(
        "batched-session", source="batch", task_text="batch member", batch_id="batch-1"
    )
    interactive = _create(client, "standalone")

    items = {item["session_id"]: item for item in client.get("/sessions").json()["items"]}
    assert items["batched-session"]["batch_id"] == "batch-1"
    assert items[interactive]["batch_id"] is None


# ---------------------------------------------------------------------------
# 4. Session detail, state poll, journal, verdict
# ---------------------------------------------------------------------------


def test_session_detail_unknown_is_404(client: TestClient) -> None:
    """An unknown session id yields a JSON 404."""
    response = client.get("/sessions/does-not-exist")
    assert response.status_code == 404
    assert "does-not-exist" in response.json()["detail"]


def test_session_detail_reports_stats_and_decoded_pending(client: TestClient) -> None:
    """Detail includes the session, event count/last seq and JSON-decoded pending."""
    session_id = _create(client, "detail me")
    store = client.app.state.store
    for index in range(3):
        store.append_event(session_id, "stage", json.dumps({"index": index}))
    store.set_pending(session_id, "plan", json.dumps({"pipeline": "rnaseq"}))

    body = client.get(f"/sessions/{session_id}").json()
    assert body["session"]["session_id"] == session_id
    assert body["session"]["task_text"] == "detail me"
    assert body["session"]["status"] == "pending"
    assert body["event_count"] == 3
    assert body["last_seq"] == 3
    assert body["pending"]["type"] == "plan"
    assert body["pending"]["content"] == {"pipeline": "rnaseq"}
    assert body["verdict"] is None


def test_session_state_poll(client: TestClient) -> None:
    """GET /state exposes status and event stats without the full detail payload."""
    session_id = _create(client, "poll me")
    store = client.app.state.store
    store.append_event(session_id, "stage", json.dumps({"n": 1}))
    store.append_event(session_id, "stage", json.dumps({"n": 2}))
    store.update_status(session_id, "running")

    body = client.get(f"/sessions/{session_id}/state").json()
    assert body["session_id"] == session_id
    assert body["status"] == "running"
    assert body["event_count"] == 2
    assert body["last_seq"] == 2
    assert body["pending"] is None
    assert body["verdict"] is None


def test_journal_replays_ascending_bounded_pages(client: TestClient) -> None:
    """?after= is an exclusive cursor; ?limit= bounds the page and flags has_more."""
    session_id = _create(client, "journal me")
    store = client.app.state.store
    for index in range(3):
        store.append_event(session_id, "stage", json.dumps({"index": index}))

    first = client.get(f"/sessions/{session_id}/journal", params={"after": 0, "limit": 2}).json()
    assert [event["seq"] for event in first["events"]] == [1, 2]
    assert first["has_more"] is True
    assert first["last_seq"] == 3
    assert first["events"][0]["kind"] == "stage"
    assert first["events"][0]["payload"] == {"index": 0}

    second = client.get(f"/sessions/{session_id}/journal", params={"after": 2, "limit": 2}).json()
    assert [event["seq"] for event in second["events"]] == [3]
    assert second["has_more"] is False


def test_verdict_404_until_saved_then_decoded(client: TestClient) -> None:
    """Verdict is a 404 before the run computes one, then returns decoded thresholds."""
    session_id = _create(client, "verdict me")
    assert client.get(f"/sessions/{session_id}/verdict").status_code == 404

    client.app.state.store.save_verdict(
        session_id, "pass", json.dumps({"min_r2": 0.8}), interventions_count=2
    )
    body = client.get(f"/sessions/{session_id}/verdict").json()
    assert body["session_id"] == session_id
    assert body["verdict"] == "pass"
    assert body["thresholds"] == {"min_r2": 0.8}
    assert body["interventions_count"] == 2


# ---------------------------------------------------------------------------
# 5. Artifacts
# ---------------------------------------------------------------------------


def test_artifacts_list_metadata_and_download(client: TestClient) -> None:
    """Real files are listed with kind/key/exists/size and download as bytes."""
    session_id = _create(client, "artifact me")
    artifacts = client.app.state.artifacts
    key = artifacts.put_bytes(session_id, "report.md", b"# report\n")
    client.app.state.store.add_artifact(session_id, "report", key)

    listing = client.get(f"/sessions/{session_id}/artifacts").json()
    assert listing == {"items": [{"kind": "report", "key": key, "exists": True, "size": 9}]}

    download = client.get(f"/sessions/{session_id}/artifacts/{key}")
    assert download.status_code == 200
    assert download.content == b"# report\n"
    assert download.headers["content-type"].startswith("text/markdown")


def test_artifact_download_is_a_sandboxed_attachment(client: TestClient) -> None:
    """Agent-authored files must not render as documents on the app origin (S19)."""
    session_id = _create(client, "artifact headers")
    artifacts = client.app.state.artifacts
    key = artifacts.put_bytes(session_id, "page.html", b"<script>alert('xss')</script>")
    client.app.state.store.add_artifact(session_id, "report", key)

    download = client.get(f"/sessions/{session_id}/artifacts/{key}")

    assert download.status_code == 200
    assert download.headers["content-type"].startswith("text/html")
    assert download.headers["x-content-type-options"] == "nosniff"
    assert download.headers["content-security-policy"] == "sandbox"
    assert download.headers["content-disposition"].startswith("attachment;")


def test_artifact_download_rejects_traversal(client: TestClient) -> None:
    """A crafted ../ key cannot escape runs/{session_id}/ (400/404, never 200)."""
    session_id = _create(client, "traversal target")
    encoded = quote(f"runs/{session_id}/../../../../etc/passwd", safe="")
    response = client.get(f"/sessions/{session_id}/artifacts/{encoded}")
    assert response.status_code in {400, 404}


def test_artifact_symlink_cannot_escape_the_session_directory(client: TestClient) -> None:
    """A symlink planted in the artifact folder is not a file-read primitive."""
    session_id = _create(client, "symlink me")
    artifacts = client.app.state.artifacts
    key = artifacts.put_bytes(session_id, "link.txt", b"placeholder")
    path = artifacts.local_path(key)
    assert path is not None
    path.unlink()
    path.symlink_to("/etc/passwd")
    client.app.state.store.add_artifact(session_id, "report", key)

    response = client.get(f"/sessions/{session_id}/artifacts/{key}")
    assert response.status_code == 404


def test_artifact_of_another_session_is_hidden(client: TestClient) -> None:
    """A valid artifact key is not downloadable through a different session."""
    owner = _create(client, "artifact owner")
    other = _create(client, "artifact stranger")
    artifacts = client.app.state.artifacts
    key = artifacts.put_bytes(owner, "report.md", b"secret\n")
    client.app.state.store.add_artifact(owner, "report", key)

    response = client.get(f"/sessions/{other}/artifacts/{key}")
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# 5b. Workspace images (plots the transcript renders inline)
# ---------------------------------------------------------------------------


def test_artifacts_list_includes_workspace_files(client: TestClient) -> None:
    """The panel must show the plots/logs a run wrote, not only the report."""
    session_id = _create(client, "artifacts")
    plots = Path(client.app.state.config.artifact_root) / session_id / "workspace" / "plots"
    plots.mkdir(parents=True)
    (plots / "plot-1.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    items = client.get(f"/sessions/{session_id}/artifacts").json()["items"]

    workspace = [item for item in items if item["kind"] == "workspace"]
    assert [item["key"] for item in workspace] == ["plots/plot-1.png"]
    assert workspace[0]["exists"] is True
    assert workspace[0]["size"] == 8


def test_workspace_serves_plots_inline_and_other_files_as_attachments(
    client: TestClient,
) -> None:
    """The transcript asks for plots/plot-1.png; logs are downloads, not pages."""
    session_id = _create(client, "plot me")
    plots = Path(client.app.state.config.artifact_root) / session_id / "workspace" / "plots"
    plots.mkdir(parents=True)
    (plots / "plot-1.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (plots / "notes.txt").write_text("not an image", encoding="utf-8")

    response = client.get(f"/sessions/{session_id}/workspace/plots/plot-1.png")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.content == b"\x89PNG\r\n\x1a\n"
    # A log or notebook is a result too: it downloads, but never renders on the
    # app origin as an HTML/SVG document.
    notes = client.get(f"/sessions/{session_id}/workspace/plots/notes.txt")
    assert notes.status_code == 200
    assert notes.headers["content-type"].startswith("text/plain")
    assert "attachment" in notes.headers["content-disposition"]
    assert notes.text == "not an image"


def test_workspace_root_symlink_is_refused_by_the_route_and_export(
    client: TestClient, tmp_path: Path
) -> None:
    """A symlinked workspace root must not turn the whole server into a file read."""
    session_id = _create(client, "symlink root")
    session_root = Path(client.app.state.config.artifact_root) / session_id
    session_root.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOP SECRET", encoding="utf-8")
    (session_root / "workspace").symlink_to(outside, target_is_directory=True)

    response = client.get(f"/sessions/{session_id}/workspace/secret.txt")

    assert response.status_code == 404
    export = client.get(f"/sessions/{session_id}/export")
    assert export.status_code == 200
    with zipfile.ZipFile(io.BytesIO(export.content)) as archive:
        assert not any(name.startswith("workspace/") for name in archive.namelist())


def test_workspace_attachment_filename_is_utf8_safe(client: TestClient) -> None:
    """A Cyrillic filename must not crash header encoding (HTTP 500)."""
    session_id = _create(client, "unicode name")
    workspace = Path(client.app.state.config.artifact_root) / session_id / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "график.txt").write_text("ok", encoding="utf-8")

    response = client.get(f"/sessions/{session_id}/workspace/{quote('график.txt', safe='')}")

    assert response.status_code == 200
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    assert "filename*=UTF-8''" in disposition
    assert quote("график.txt", safe="") in disposition
    assert response.text == "ok"


def test_workspace_scratch_and_svg_are_not_inline(client: TestClient) -> None:
    """Sandbox caches are not results; SVG is an attachment, never inline script."""
    session_id = _create(client, "scratch")
    workspace = Path(client.app.state.config.artifact_root) / session_id / "workspace"
    (workspace / ".mpl").mkdir(parents=True)
    (workspace / ".mpl" / "font.txt").write_text("cache", encoding="utf-8")
    (workspace / "tmp").mkdir()
    (workspace / "tmp" / "scratch.txt").write_text("tmp", encoding="utf-8")
    (workspace / "plot.svg").write_text("<svg/>", encoding="utf-8")

    items = client.get(f"/sessions/{session_id}/artifacts").json()["items"]
    workspace_keys = [item["key"] for item in items if item["kind"] == "workspace"]
    assert workspace_keys == ["plot.svg"]

    svg = client.get(f"/sessions/{session_id}/workspace/plot.svg")
    assert svg.status_code == 200
    assert svg.headers["content-type"] == "image/svg+xml"
    assert svg.headers["content-disposition"].startswith("attachment;")
    assert svg.headers["content-security-policy"] == "sandbox"


def test_workspace_image_rejects_traversal_and_symlink_escapes(client: TestClient) -> None:
    """A crafted key or a planted symlink never reads a file outside the workspace."""
    session_id = _create(client, "workspace traversal")
    session_root = Path(client.app.state.config.artifact_root) / session_id
    workspace = session_root / "workspace"
    workspace.mkdir(parents=True)
    # A real image outside the workspace is the target of the escape attempts.
    (session_root / "outside.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (workspace / "link.png").symlink_to("/etc/passwd")

    for key in ("../outside.png", "../../etc/passwd", "link.png"):
        response = client.get(f"/sessions/{session_id}/workspace/{quote(key, safe='')}")
        assert response.status_code == 404, key


# ---------------------------------------------------------------------------
# 6. Batches
# ---------------------------------------------------------------------------


def test_batches_list_counts_per_status_newest_first(client: TestClient) -> None:
    """GET /batches returns per-status counts, newest batch first."""
    store = client.app.state.store
    for session_id in ("batch-a-1", "batch-a-2"):
        store.create_session(session_id, source="batch", task_text=session_id, batch_id="batch-a")
    for session_id in ("batch-a-1", "batch-a-2"):
        store.update_status(session_id, "done")
    for session_id in ("batch-b-1", "batch-b-2"):
        store.create_session(session_id, source="batch", task_text=session_id, batch_id="batch-b")
    store.update_status("batch-b-1", "failed")

    items = client.get("/batches").json()["items"]
    assert [item["batch_id"] for item in items] == ["batch-b", "batch-a"]
    assert items[0]["total"] == 2
    assert items[0]["counts"] == {"pending": 1, "failed": 1}
    assert items[0]["created_at"]
    assert items[1]["total"] == 2
    assert items[1]["counts"] == {"done": 2}


# ---------------------------------------------------------------------------
# 7. SPA hosting
# ---------------------------------------------------------------------------


def test_spa_root_serves_shell_without_caching(client: TestClient) -> None:
    """GET / returns the SPA shell and forbids caching the index."""
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-store"
    assert "<title>Loom</title>" in response.text


def test_spa_assets_are_served(client: TestClient) -> None:
    """The mounted /assets directory serves the built bundle."""
    response = client.get("/assets/app.js")
    assert response.status_code == 200
    assert "loom-webapp" in response.text


def test_spa_client_route_falls_back_to_index(client: TestClient) -> None:
    """A deep client-side route returns the shell, not a 404."""
    response = client.get("/some/deep/link")
    assert response.status_code == 200
    assert '<div id="app"></div>' in response.text


def test_unknown_api_route_stays_a_json_404(client: TestClient) -> None:
    """The SPA fallback never shadows /sessions: unknown API paths stay JSON."""
    response = client.get("/sessions/deadbeef/unknown")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["detail"] == "not found"


def test_missing_dist_returns_503_with_build_hint(
    make_app: Callable[..., FastAPI], tmp_path: Path
) -> None:
    """An unbuilt webapp answers 503 with the exact build command."""
    client = TestClient(make_app(webapp_dist_path=tmp_path / "missing-dist"))
    response = client.get("/")
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "npm --prefix webapp" in detail
    assert "build" in detail


def test_spa_query_token_is_not_trusted(make_app: Callable[..., FastAPI]) -> None:
    """``?token=`` is refused: a query string lands in proxy and access logs.

    The SPA reads the token from the URL fragment instead and exchanges it
    through ``POST /auth/session``; nothing credential-shaped reaches the server
    in a GET line.
    """
    client = _token_client(make_app)
    response = client.get("/", params={"token": TOKEN})
    assert response.status_code == 200
    assert "set-cookie" not in response.headers
    assert "<title>Loom</title>" in response.text
    assert client.get("/sessions").status_code == 401


def test_missing_dist_keeps_the_api_alive(make_app: Callable[..., FastAPI], tmp_path: Path) -> None:
    """Without a built SPA only the shell fails; JSON endpoints keep working."""
    client = TestClient(make_app(webapp_dist_path=tmp_path / "absent"))
    assert client.get("/").status_code == 503
    assert client.get("/sessions").status_code == 200


@pytest.mark.parametrize(
    "path",
    [
        "/sessions",
        "/sessions/unknown/journal",
        "/sessions/unknown/artifacts",
        "/sessions/unknown/state",
        "/batches",
    ],
)
def test_browser_read_endpoints_require_auth(make_app: Callable[..., FastAPI], path: str) -> None:
    """Every browser read endpoint is behind the same dependency as the API."""
    client = TestClient(make_app(api_token=TOKEN))
    assert client.get(path).status_code == 401


def test_spa_fallback_is_the_last_route(client: TestClient) -> None:
    """The catch-all must stay behind every API route, or it shadows them."""
    route = client.app.routes[-1]
    assert getattr(route, "path", None) == "/{path:path}"


def test_assets_are_immutable(client: TestClient) -> None:
    """Vite hashes asset names; the browser may cache them for a year."""
    response = client.get("/assets/app.js")
    assert response.status_code == 200
    assert "immutable" in response.headers["cache-control"]
    assert "max-age=31536000" in response.headers["cache-control"]


def test_unknown_api_path_is_json_404_and_trailing_slash_redirects(
    client: TestClient,
) -> None:
    """``/api/*`` must never get the HTML shell; ``/health/`` keeps redirecting."""
    response = client.get("/api/foo")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")

    redirect = client.get("/health/", follow_redirects=False)
    assert redirect.status_code == 307
    assert redirect.headers["location"] == "/health"


def test_invalid_paths_and_oversized_integers_are_client_errors(client: TestClient) -> None:
    """Bad paths and numbers beyond SQLite's range are 4xx, never 500."""
    assert client.get("/%00").status_code == 404
    assert client.get("/sessions", params={"offset": 2**70}).status_code == 422
    assert client.get("/sessions", params={"offset": 2**63 - 1}).status_code == 200


def test_non_ascii_bearer_token_is_unauthorized(make_app: Callable[..., FastAPI]) -> None:
    """A malformed header is a plain 401; ``compare_digest`` must not raise."""
    client = TestClient(make_app(api_token=TOKEN))
    response = client.get("/sessions", headers={"Authorization": "Bearer ключ".encode()})
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# 8. SSE contract
# ---------------------------------------------------------------------------


def test_events_stream_replays_after_cursor_with_retry_preamble(client: TestClient) -> None:
    """?after= skips already-seen events; the stream is uncacheable and retried."""
    session_id = _create(client, "stream me")
    store = client.app.state.store
    store.append_event(session_id, "stage", json.dumps({"n": 1}))
    store.append_event(session_id, "done", json.dumps({"n": 2}))
    store.update_status(session_id, "done")  # terminal: the stream ends by itself

    response = client.get(f"/sessions/{session_id}/events", params={"after": 1})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-accel-buffering"] == "no"
    body = response.text
    assert body.startswith("retry: 3000\n\n")
    assert re.findall(r"^id: (\d+)$", body, flags=re.MULTILINE) == ["2"]


def test_events_stream_unknown_session_is_404(client: TestClient) -> None:
    """SSE for an unknown session is a JSON 404, not an empty stream."""
    response = client.get("/sessions/nope/events")
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# 9. Session cancel (POST /sessions/{id}/cancel)
# ---------------------------------------------------------------------------


def test_cancel_unknown_session_is_404(client: TestClient) -> None:
    """Cancelling an unknown id is a JSON 404, like every other session route."""
    response = client.post("/sessions/nope/cancel")
    assert response.status_code == 404
    assert response.json()["detail"] == "unknown session: nope"


def test_cancel_pending_session_is_idempotent(client: TestClient) -> None:
    """A pending session becomes cancelled; a second POST returns the same body."""
    session_id = _create(client, "cancel me")
    first = client.post(f"/sessions/{session_id}/cancel")
    assert first.status_code == 200
    assert first.json() == {"session_id": session_id, "status": "cancelled"}

    second = client.post(f"/sessions/{session_id}/cancel")
    assert second.status_code == 200
    assert second.json() == {"session_id": session_id, "status": "cancelled"}
    assert client.app.state.store.get_session(session_id)["status"] == "cancelled"


def test_cancel_terminal_session_returns_current_status(client: TestClient) -> None:
    """Done/failed/cancelled sessions are a no-op that reports their status."""
    session_id = _create(client, "already done")
    client.app.state.store.update_status(session_id, "done")
    response = client.post(f"/sessions/{session_id}/cancel")
    assert response.status_code == 200
    assert response.json() == {"session_id": session_id, "status": "done"}
    assert client.app.state.store.get_session(session_id)["status"] == "done"


def test_cancel_requires_auth(make_app: Callable[..., FastAPI]) -> None:
    """Without a bearer token or cookie the cancel action is 401 and does nothing."""
    app = make_app(api_token=TOKEN)
    app.state.store.create_session("auth-cancel", source="interactive", task_text="x")
    anonymous = TestClient(app)
    response = anonymous.post("/sessions/auth-cancel/cancel")
    assert response.status_code == 401
    assert app.state.store.get_session("auth-cancel")["status"] == "pending"


def test_cancel_cookie_post_cross_site_is_403(make_app: Callable[..., FastAPI]) -> None:
    """Cookie-authenticated cancel keeps the existing cross-site fence."""
    client = TestClient(make_app(api_token=TOKEN))
    _login(client)
    session_id = _create(client, "csrf cancel")

    by_fetch = client.post(
        f"/sessions/{session_id}/cancel", headers={"Sec-Fetch-Site": "cross-site"}
    )
    assert by_fetch.status_code == 403
    by_origin = client.post(
        f"/sessions/{session_id}/cancel", headers={"Origin": "https://evil.example"}
    )
    assert by_origin.status_code == 403
    assert by_origin.json()["detail"] == "cross-site request rejected"
    assert client.app.state.store.get_session(session_id)["status"] == "pending"


def test_workspace_route_refuses_a_symlink_swapped_in_at_open_time(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check and read are one descriptor: a swap cannot redirect the read."""
    session_id = _create(client, "toctou")
    workspace = Path(client.app.state.config.artifact_root) / session_id / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "plot.png").write_bytes(b"original")
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"TOP SECRET")
    real_open = os.open
    swapped = {"done": False}

    def swap_then_open(path, flags, *args, **kwargs):
        # The agent replaces the checked file with a symlink in the window
        # between the route checks and the read.
        if path == "plot.png" and not swapped["done"]:
            swapped["done"] = True
            target = workspace / "plot.png"
            target.unlink()
            target.symlink_to(outside)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_then_open)

    response = client.get(f"/sessions/{session_id}/workspace/plot.png")

    assert swapped["done"] is True
    assert response.status_code == 404
