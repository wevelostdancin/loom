"""Skills API: list, view, toggle, create, update, delete."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.core.config import LoomConfig
from loom.server.api import create_app


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        skills_path=str(tmp_path / "bundled"),
        user_skills_path=str(tmp_path / "user"),
        skills_state_path=str(tmp_path / "skills.json"),
    )
    return TestClient(create_app(config))


def test_skills_roundtrip(client: TestClient) -> None:
    listed = client.get("/skills")
    assert listed.status_code == 200
    assert listed.json()["skills"] == []

    created = client.post(
        "/skills",
        json={
            "name": "my-qc",
            "description": "My QC recipe",
            "when": "FASTQ arrives",
            "pipelines": [],
            "body": "# Steps\nrun QC",
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["source"] == "user" and created.json()["enabled"] is True

    detail = client.get("/skills/my-qc")
    assert detail.status_code == 200
    assert detail.json()["body"] == "# Steps\nrun QC"

    disabled = client.patch("/skills/my-qc", json={"enabled": False})
    assert disabled.status_code == 200 and disabled.json()["enabled"] is False
    listed = client.get("/skills").json()["skills"]
    assert listed[0]["enabled"] is False

    updated = client.put("/skills/my-qc", json={"description": "Better QC"})
    assert updated.status_code == 200 and updated.json()["description"] == "Better QC"

    deleted = client.delete("/skills/my-qc")
    assert deleted.status_code == 200 and deleted.json()["deleted"] == "my-qc"
    assert client.get("/skills/my-qc").status_code == 404


def test_unknown_skill_is_404(client: TestClient) -> None:
    assert client.get("/skills/nope").status_code == 404
    assert client.patch("/skills/nope", json={"enabled": False}).status_code == 404
    assert client.delete("/skills/nope").status_code == 404


def test_create_rejects_an_unknown_pipeline(client: TestClient) -> None:
    response = client.post(
        "/skills",
        json={"name": "bad", "description": "d", "pipelines": ["ghost"], "body": "b"},
    )
    assert response.status_code == 422
    assert "unknown pipeline" in response.json()["detail"]
