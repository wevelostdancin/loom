"""System export and inbox routes: temp-file lifetime, ids, bounds.

The reviewed commit streamed exports through a temp zip. These tests pin what
the route promises around that file: it is written under the data root, it is
removed when the audit row (the last step) fails, and a stored session id that
is not a path component is refused before any path is built.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
import loom.server.system as system_module
from loom.core.config import LoomConfig
from loom.server.api import create_app
from loom.store import AuditKeyError


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    config = LoomConfig(db_path=str(tmp_path / "loom.db"), artifact_root=str(tmp_path / "runs"))
    return TestClient(create_app(config))


def _create(client: TestClient, task: str = "export") -> str:
    response = client.post("/sessions", json={"task_text": task})
    assert response.status_code == 201
    return response.json()["session_id"]


def _export_temp_files(client: TestClient) -> list[Path]:
    scratch = Path(client.app.state.config.artifact_root) / "tmp"
    return list(scratch.glob("loom-export-*.zip"))


def test_the_export_temp_zip_lives_under_the_data_root(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TMPDIR in the container may be a small or read-only tmpfs; the data root is not."""
    session_id = _create(client)
    seen: dict[str, Path] = {}
    real_write = system_module.write_export_file

    def spy(store, artifacts, config, session, target):  # type: ignore[no-untyped-def]
        seen["parent"] = Path(target).parent
        return real_write(store, artifacts, config, session, target)

    monkeypatch.setattr(system_module, "write_export_file", spy)

    response = client.get(f"/sessions/{session_id}/export")

    assert response.status_code == 200
    assert seen["parent"] == Path(client.app.state.config.artifact_root) / "tmp"


def test_a_failed_audit_row_leaves_no_session_export_zip(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit row is written after the archive: its failure must remove the file."""
    session_id = _create(client)

    def failing_audit(*args: object, **kwargs: object) -> None:
        # The archive already exists here: only the finally-block can remove it.
        assert _export_temp_files(client), "the export must have been written first"
        raise AuditKeyError("the audit key is not available")

    monkeypatch.setattr(client.app.state.store, "add_audit", failing_audit)

    response = client.get(f"/sessions/{session_id}/export")

    assert response.status_code == 503
    assert _export_temp_files(client) == []


def test_a_failed_audit_row_leaves_no_all_sessions_export_zip(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _create(client)

    def failing_audit(*args: object, **kwargs: object) -> None:
        assert _export_temp_files(client), "the export must have been written first"
        raise AuditKeyError("the audit key is not available")

    monkeypatch.setattr(client.app.state.store, "add_audit", failing_audit)

    response = client.get("/export/all")

    assert response.status_code == 503
    assert _export_temp_files(client) == []


def test_export_all_refuses_a_session_id_that_is_not_a_path_component(
    client: TestClient,
) -> None:
    """The id names a nested zip and a member path: a separator or '..' is refused."""
    client.app.state.store.create_session("../escape", source="test")

    response = client.get("/export/all")

    assert response.status_code == 422
    assert "not a valid export path component" in response.json()["detail"]


def test_head_on_the_all_sessions_export_is_405_and_builds_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HEAD must never build the archive, only to throw the body away.

    Older Starlette served HEAD from a GET route; the pinned framework
    answers 405 itself. This pins the behaviour: an upgrade that re-adds
    HEAD to the route fails here instead of turning /export/all into a
    build-the-whole-zip request any client can repeat.
    """
    _create(client)

    def must_not_build(*args: object, **kwargs: object) -> None:
        raise AssertionError("HEAD must not build an export archive")

    monkeypatch.setattr(system_module, "write_export_all_file", must_not_build)

    response = client.head("/export/all")

    assert response.status_code == 405
    assert response.headers["allow"] == "GET"
    assert _export_temp_files(client) == []


def test_head_on_one_session_export_is_405(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = _create(client)

    def must_not_build(*args: object, **kwargs: object) -> None:
        raise AssertionError("HEAD must not build an export archive")

    monkeypatch.setattr(system_module, "write_export_file", must_not_build)

    response = client.head(f"/sessions/{session_id}/export")

    assert response.status_code == 405
    assert _export_temp_files(client) == []


def test_an_out_of_range_notification_id_is_422_not_500(client: TestClient) -> None:
    """SQLite binds 64-bit integers; a larger id must not become a 500."""
    response = client.post("/inbox/notifications/99999999999999999999999999/dismiss")

    assert response.status_code == 422
