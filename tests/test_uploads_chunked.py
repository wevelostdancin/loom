"""Resumable chunked uploads and promoting uploads into the session data dir.

The single-stream upload loses everything when a connection drops: a cancelled
FASTQ restarts from zero. The chunk protocol keeps the acknowledged bytes on
the server and the client resumes from the offset /uploads/status reports.
Promotion then makes those bytes the session's input directory, so the analysis
runs on what the user dropped instead of a path typed into a picker.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.core.config import LoomConfig
from loom.server.api import create_app

BODY = b"@r1\nACGTACGT\n+\nIIIIIIII\n"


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


def _chunk(client: TestClient, name: str, offset: int, data: bytes) -> dict:
    response = client.post(
        "/uploads/chunk",
        params={"session_id": "s1", "name": name, "offset": offset, "total": len(BODY)},
        content=data,
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_status_of_an_untouched_upload_is_zero(client: TestClient) -> None:
    response = client.get("/uploads/status", params={"session_id": "s1", "name": "reads.fastq"})

    assert response.status_code == 200
    assert response.json() == {
        "name": "reads.fastq",
        "received": 0,
        "complete": False,
        "size": 0,
        "sha256": None,
    }


def test_chunks_assemble_and_complete_writes_the_file(client: TestClient, tmp_path: Path) -> None:
    first = _chunk(client, "reads.fastq", 0, BODY[:10])
    assert first["received"] == 10
    assert first["complete"] is False

    second = _chunk(client, "reads.fastq", 10, BODY[10:])
    assert second["received"] == len(BODY)

    completed = client.post(
        "/uploads/complete",
        params={"session_id": "s1", "name": "reads.fastq", "total": len(BODY)},
    )
    assert completed.status_code == 200, completed.text
    payload = completed.json()
    assert payload["sha256"] == hashlib.sha256(BODY).hexdigest()
    assert (tmp_path / "uploads" / "s1" / "reads.fastq").read_bytes() == BODY


def test_chunked_upload_part_and_final_file_are_private(client: TestClient, tmp_path: Path) -> None:
    """A resumable upload must not leave a world-readable part or result (S20)."""
    inbox = tmp_path / "uploads" / "s1"

    _chunk(client, "reads.fastq", 0, BODY[:10])
    part = inbox / ".reads.fastq.part"
    assert part.is_file()
    assert part.stat().st_mode & 0o777 == 0o600

    _chunk(client, "reads.fastq", 10, BODY[10:])
    completed = client.post("/uploads/complete", params={"session_id": "s1", "name": "reads.fastq"})
    assert completed.status_code == 200, completed.text

    final = inbox / "reads.fastq"
    assert final.stat().st_mode & 0o777 == 0o600


def test_an_interrupted_upload_resumes_from_the_reported_offset(
    client: TestClient, tmp_path: Path
) -> None:
    """A dropped connection leaves the acknowledged bytes; the retry continues."""
    _chunk(client, "reads.fastq", 0, BODY[:12])

    status = client.get("/uploads/status", params={"session_id": "s1", "name": "reads.fastq"})
    assert status.json()["received"] == 12

    _chunk(client, "reads.fastq", 12, BODY[12:])
    completed = client.post("/uploads/complete", params={"session_id": "s1", "name": "reads.fastq"})

    assert completed.status_code == 200, completed.text
    assert (tmp_path / "uploads" / "s1" / "reads.fastq").read_bytes() == BODY


def test_a_gap_in_the_stream_is_refused_with_the_resume_offset(client: TestClient) -> None:
    _chunk(client, "reads.fastq", 0, BODY[:8])

    response = client.post(
        "/uploads/chunk",
        params={"session_id": "s1", "name": "reads.fastq", "offset": 20},
        content=BODY[20:],
    )

    assert response.status_code == 409
    assert "resume from 8" in response.json()["detail"]


def test_a_declared_digest_that_does_not_match_refuses_completion(
    client: TestClient, tmp_path: Path
) -> None:
    _chunk(client, "reads.fastq", 0, BODY)

    response = client.post(
        "/uploads/complete",
        params={"session_id": "s1", "name": "reads.fastq", "sha256": "0" * 64},
    )

    assert response.status_code == 422
    assert not (tmp_path / "uploads" / "s1" / "reads.fastq").exists()


def test_completing_twice_is_idempotent(client: TestClient) -> None:
    _chunk(client, "reads.fastq", 0, BODY)
    first = client.post("/uploads/complete", params={"session_id": "s1", "name": "reads.fastq"})
    second = client.post("/uploads/complete", params={"session_id": "s1", "name": "reads.fastq"})

    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["sha256"] == second.json()["sha256"]


def test_promoting_uploads_sets_the_session_data_dir(client: TestClient, tmp_path: Path) -> None:
    for name, body in (("S1_R1.fastq", BODY), ("S1_R2.fastq", BODY)):
        client.post("/uploads", params={"session_id": "s1", "name": name}, content=body)

    response = client.post("/uploads/promote", params={"session_id": "s1"})

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["files"] == 2
    assert set(result["moved"]) == {"S1_R1.fastq", "S1_R2.fastq"}
    data_dir = Path(result["data_dir"])
    assert (data_dir / "S1_R1.fastq").is_file()
    assert not (tmp_path / "uploads" / "s1" / "S1_R1.fastq").exists()
    assert client.app.state.store.get_session("s1")["data_dir"] == str(data_dir)

    again = client.post("/uploads/promote", params={"session_id": "s1"})
    assert again.status_code == 422


def test_promotion_is_refused_once_the_session_started(client: TestClient) -> None:
    client.post("/uploads", params={"session_id": "s1", "name": "reads.fastq"}, content=BODY)
    client.app.state.store.update_status("s1", "running")

    response = client.post("/uploads/promote", params={"session_id": "s1"})

    assert response.status_code == 409
    assert "before the session starts" in response.json()["detail"]
