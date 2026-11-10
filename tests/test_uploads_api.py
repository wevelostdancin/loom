"""Browser uploads API: streaming write, list, download, delete (spec §B)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.core.config import LoomConfig
from loom.server.api import create_app


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    monkeypatch.delenv("LOOM_UPLOAD_ROOT", raising=False)
    monkeypatch.delenv("LOOM_UPLOAD_MAX_MB", raising=False)
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        upload_root=str(tmp_path / "uploads"),
        upload_max_mb=1,
    )
    app_client = TestClient(create_app(config))
    app_client.app.state.store.create_session("s1", source="test", task_text="upload")
    return app_client


def test_upload_roundtrip(client: TestClient, tmp_path: Path) -> None:
    payload = b"name,note\nSmith,hi\n"
    response = client.post(
        "/uploads", params={"session_id": "s1", "name": "people.csv"}, content=payload
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["name"] == "people.csv"
    assert body["size"] == len(payload)
    assert body["sha256"] == hashlib.sha256(payload).hexdigest()
    assert body["kind"] == "table"
    stored = tmp_path / "uploads" / "s1" / "people.csv"
    assert Path(body["path"]) == stored
    assert stored.read_bytes() == payload

    listed = client.get("/uploads", params={"session_id": "s1"})
    assert listed.status_code == 200
    data = listed.json()
    assert data["session_id"] == "s1"
    assert data["root"] == str(tmp_path / "uploads" / "s1")
    assert [item["name"] for item in data["files"]] == ["people.csv"]
    assert data["files"][0]["size"] == len(payload)
    assert data["files"][0]["kind"] == "table"
    assert data["files"][0]["mtime"] > 0

    preview = client.get("/uploads/s1/people.csv/preview")
    assert preview.status_code == 200, preview.text
    assert preview.json()["kind"] == "table"
    assert preview.json()["table"]["columns"] == ["name", "note"]

    deleted = client.delete("/uploads", params={"session_id": "s1", "name": "people.csv"})
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": "people.csv"}
    assert not stored.exists()
    trashed = list((tmp_path / "uploads" / "s1" / ".trash").iterdir())
    assert len(trashed) == 1
    assert trashed[0].name.endswith("-people.csv")
    assert trashed[0].read_bytes() == payload
    assert client.get("/uploads", params={"session_id": "s1"}).json()["files"] == []

    actions = [row["action"] for row in client.app.state.store.list_audit(session_id="s1")]
    assert "upload.write" in actions
    assert "upload.delete" in actions


def test_listing_an_empty_session_is_empty_and_read_only(
    client: TestClient, tmp_path: Path
) -> None:
    response = client.get("/uploads", params={"session_id": "s1"})
    assert response.status_code == 200
    assert response.json()["files"] == []
    assert not (tmp_path / "uploads" / "s1").exists()


def test_upload_over_cap_is_413_with_content_length(client: TestClient) -> None:
    oversized = b"x" * (1024 * 1024 + 1)
    response = client.post(
        "/uploads", params={"session_id": "s1", "name": "big.bin"}, content=oversized
    )
    assert response.status_code == 413
    assert client.get("/uploads", params={"session_id": "s1"}).json()["files"] == []


def test_upload_over_cap_is_413_while_streaming(client: TestClient, tmp_path: Path) -> None:
    consumed: list[int] = []

    def chunks():
        for _ in range(3):
            consumed.append(1)
            yield b"x" * (512 * 1024)

    response = client.post(
        "/uploads",
        params={"session_id": "s1", "name": "big.bin"},
        content=chunks(),
    )
    # No Content-Length on a chunked body: the cap has to fire mid-stream,
    # after the server has already read (and rejected) the first chunks.
    assert response.status_code == 413
    assert consumed
    session_dir = tmp_path / "uploads" / "s1"
    assert list(session_dir.iterdir()) == []


@pytest.mark.parametrize(
    "name",
    [
        "../evil.txt",
        "..",
        ".",
        "",
        "nested/file.csv",
        "nested\\file.csv",
        "bad\x00name.csv",
        "bad\nname.csv",
        ".hidden",
    ],
)
def test_upload_rejects_bad_names(client: TestClient, name: str) -> None:
    response = client.post("/uploads", params={"session_id": "s1", "name": name}, content=b"x")
    assert response.status_code == 422, (name, response.text)


def test_unknown_session_is_404(client: TestClient) -> None:
    ghost = {"session_id": "ghost", "name": "a.txt"}
    assert client.post("/uploads", params=ghost, content=b"x").status_code == 404
    assert client.get("/uploads", params={"session_id": "ghost"}).status_code == 404
    assert client.delete("/uploads", params=ghost).status_code == 404
    assert client.get("/uploads/ghost/a.txt").status_code == 404
    assert client.get("/uploads/ghost/a.txt/preview").status_code == 404


def test_upload_conflict_and_replace(client: TestClient) -> None:
    params = {"session_id": "s1", "name": "notes.txt"}
    first = client.post("/uploads", params=params, content=b"one")
    assert first.status_code == 200

    conflict = client.post("/uploads", params=params, content=b"two")
    assert conflict.status_code == 409
    assert client.get("/uploads/s1/notes.txt").content == b"one"

    replaced = client.post(
        "/uploads", params=params, content=b"two", headers={"X-Loom-Replace": "1"}
    )
    assert replaced.status_code == 200
    assert replaced.json()["size"] == 3
    assert client.get("/uploads/s1/notes.txt").content == b"two"

    again = client.post("/uploads", params={**params, "replace": "true"}, content=b"three")
    assert again.status_code == 200
    assert client.get("/uploads/s1/notes.txt").content == b"three"


def test_download_and_containment(client: TestClient, tmp_path: Path) -> None:
    content = b"a,b\n1,2\n"
    assert (
        client.post(
            "/uploads", params={"session_id": "s1", "name": "ok.csv"}, content=content
        ).status_code
        == 200
    )
    downloaded = client.get("/uploads/s1/ok.csv")
    assert downloaded.status_code == 200
    assert downloaded.content == content
    assert client.get("/uploads/s1/missing.csv").status_code == 404

    secret = tmp_path / "secret.txt"
    secret.write_text("outside the upload root")
    session_dir = tmp_path / "uploads" / "s1"
    (session_dir / "leak.txt").symlink_to(secret)
    assert client.get("/uploads/s1/leak.txt").status_code == 422
    assert client.get("/uploads/s1/leak.txt/preview").status_code == 422
    names = [
        item["name"] for item in client.get("/uploads", params={"session_id": "s1"}).json()["files"]
    ]
    assert "leak.txt" not in names

    encoded = client.get("/uploads/s1/..%2F..%2Fsecret.txt")
    assert encoded.status_code in {404, 422}


def test_unwritable_root_is_503(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    monkeypatch.delenv("LOOM_UPLOAD_ROOT", raising=False)
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory")
    config = LoomConfig(db_path=str(tmp_path / "loom.db"), upload_root=str(blocker))
    app_client = TestClient(create_app(config))
    app_client.app.state.store.create_session("s1", source="test", task_text="upload")
    response = app_client.post(
        "/uploads", params={"session_id": "s1", "name": "a.txt"}, content=b"x"
    )
    assert response.status_code == 503


def test_upload_config_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOM_UPLOAD_ROOT", raising=False)
    monkeypatch.delenv("LOOM_UPLOAD_MAX_MB", raising=False)
    monkeypatch.delenv("LOOM_DATA_ROOTS", raising=False)
    assert LoomConfig().upload_root == "~/.loom/uploads"
    assert LoomConfig().upload_max_mb == 2048
    assert LoomConfig(data_roots=["/data"]).upload_root == "/data/uploads"


def test_upload_config_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LOOM_UPLOAD_ROOT", str(tmp_path / "up"))
    monkeypatch.setenv("LOOM_UPLOAD_MAX_MB", "7")
    config = LoomConfig()
    assert config.upload_root == str(tmp_path / "up")
    assert config.upload_max_mb == 7
    assert config.to_dict()["upload_root"] == str(tmp_path / "up")
    assert config.to_dict()["upload_max_mb"] == 7


def test_upload_max_mb_rejects_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOM_UPLOAD_MAX_MB", "0")
    with pytest.raises(ValueError, match="LOOM_UPLOAD_MAX_MB"):
        LoomConfig()
