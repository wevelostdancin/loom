"""HTTP surface for the curated registry: discovery, drafts, approval, promotion."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from loom.core.config import LoomConfig
from loom.server.api import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
QC_MANIFEST = REPO_ROOT / "pipelines" / "qc-fastq" / "pipeline.yaml"


@pytest.fixture()
def registry(tmp_path: Path) -> Path:
    root = tmp_path / "pipelines"
    (root / "qc-fastq").mkdir(parents=True)
    shutil.copy(QC_MANIFEST, root / "qc-fastq" / "pipeline.yaml")
    return root


@pytest.fixture()
def client(tmp_path: Path, registry: Path) -> TestClient:
    config = LoomConfig(db_path=str(tmp_path / "loom.db"), registry_path=str(registry))
    return TestClient(create_app(config))


def test_catalog_lists_known_nfcore_pipelines_and_marks_installed(
    client: TestClient,
) -> None:
    response = client.get("/pipelines/catalog", params={"q": "sarek"})
    assert response.status_code == 200
    entries = response.json()["entries"]
    assert [entry["slug"] for entry in entries] == ["sarek"]
    assert entries[0]["name"] == "nf-core/sarek"
    assert entries[0]["installed"] is False

    full = client.get("/pipelines/catalog").json()["entries"]
    by_slug = {entry["slug"]: entry for entry in full}
    assert by_slug["sarek"]["installed"] is False


def test_request_creates_a_draft_that_is_not_selector_visible(client: TestClient) -> None:
    response = client.post(
        "/pipelines/requests",
        json={"name": "nf-core/rnaseq", "organism_scope": ["Triticum_aestivum"]},
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["entry"]["name"] == "rnaseq"
    assert body["entry"]["tier"] == "optional"
    assert body["entry"]["status"] == "draft"
    assert body["entry"]["state"] == "draft"
    assert body["entry"]["selector_visible"] is False
    assert body["entry"]["organism_scope"] == ["Triticum_aestivum"]
    assert body["entry"]["parameter_count"] == 0
    assert body["entry"]["passthrough_params"] is True
    assert body["entry"]["verdict_capable"] is False
    assert body["checks"] == {
        "catalog": "found",
        "revision": "pinned",
        "containers": "nf-core-managed",
    }
    assert body["warnings"]

    listed = client.get("/pipelines").json()["entries"]
    assert {entry["name"]: entry for entry in listed}["rnaseq"]["status"] == "draft"


def test_listing_reports_an_explicit_state_for_every_manifest(client: TestClient) -> None:
    """Every manifest is listed with its state; none is silently dropped."""
    listed = client.get("/pipelines").json()["entries"]

    by_name = {entry["name"]: entry for entry in listed}
    assert by_name["qc-fastq"]["state"] == "unavailable"  # the fixture ships no main.nf
    assert all(entry["state"] in {"executable", "draft", "unavailable"} for entry in listed)


def test_catalog_marks_a_requested_pipeline_as_installed(client: TestClient) -> None:
    client.post("/pipelines/requests", json={"name": "nf-core/rnaseq"})
    entries = client.get("/pipelines/catalog").json()["entries"]
    assert {entry["slug"]: entry for entry in entries}["rnaseq"]["installed"] is True


def test_request_rejects_duplicates_bad_names_and_unpinned_revisions(
    client: TestClient,
) -> None:
    assert client.post("/pipelines/requests", json={"name": "qc-fastq"}).status_code == 409
    assert client.post("/pipelines/requests", json={"name": "../escape"}).status_code == 422
    response = client.post(
        "/pipelines/requests",
        json={"name": "nf-core/not-in-the-local-index"},
    )
    assert response.status_code == 422
    assert "revision" in response.json()["detail"]


def test_unknown_pipeline_can_be_drafted_with_explicit_metadata(client: TestClient) -> None:
    response = client.post(
        "/pipelines/requests",
        json={
            "name": "nf-core/novel-assay",
            "revision": "1.2.3",
            "analysis_type": "qc_assessment",
            "description": "Novel assay QC",
            "input_types": ["fastq"],
            "reference_required": False,
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["checks"]["catalog"] == "not_found"
    assert any("каталог" in warning.lower() for warning in body["warnings"])


def test_approve_then_promote_is_the_selector_gate(client: TestClient) -> None:
    client.post("/pipelines/requests", json={"name": "nf-core/rnaseq"})

    approved = client.post("/pipelines/rnaseq/approve")
    assert approved.status_code == 200, approved.text
    assert approved.json()["entry"]["status"] == "approved"
    assert approved.json()["entry"]["state"] == "executable"
    assert approved.json()["entry"]["selector_visible"] is False

    promoted = client.post("/pipelines/rnaseq/promote", json={"acknowledge_unverified": True})
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["entry"]["tier"] == "core"
    assert promoted.json()["entry"]["selector_visible"] is True

    # The selector prompt is rebuilt from the registry and now contains it.
    listed = client.get("/pipelines").json()["entries"]
    assert {entry["name"]: entry for entry in listed}["rnaseq"]["selector_visible"] is True

    audit = client.app.state.store.list_audit(limit=20)
    actions = {(row["action"], row["detail"]) for row in audit}
    assert ("pipeline.request", "name=rnaseq revision=3.27.0") in actions
    assert ("pipeline.approve", "name=rnaseq") in actions
    assert ("pipeline.promote", "name=rnaseq") in actions


def test_mutation_state_errors_are_explicit(client: TestClient) -> None:
    assert client.post("/pipelines/missing/approve").status_code == 404
    assert client.post("/pipelines/qc-fastq/approve").status_code == 409

    client.post("/pipelines/requests", json={"name": "nf-core/rnaseq"})
    assert client.post("/pipelines/rnaseq/promote").status_code == 409


def test_registry_mutations_require_authentication(tmp_path: Path, registry: Path) -> None:
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        registry_path=str(registry),
        api_token="s3cret",
    )
    client = TestClient(create_app(config))
    assert client.get("/pipelines/catalog").status_code == 401
    assert client.post("/pipelines/requests", json={"name": "nf-core/rnaseq"}).status_code == 401


def test_promote_refuses_an_unverified_draft(client: TestClient) -> None:
    """core is a production-readiness promise: an empty draft needs an ack.

    Before the audit, two POSTs turned a placeholder manifest (no thresholds,
    glob outputs) into a selector-visible core pipeline.
    """
    client.post("/pipelines/requests", json={"name": "nf-core/rnaseq"})
    assert client.post("/pipelines/rnaseq/approve").status_code == 200

    refused = client.post("/pipelines/rnaseq/promote")
    assert refused.status_code == 409
    assert "not production-ready" in refused.json()["detail"]
    assert "thresholds" in refused.json()["detail"]

    acknowledged = client.post("/pipelines/rnaseq/promote", json={"acknowledge_unverified": True})
    assert acknowledged.status_code == 200
    assert acknowledged.json()["entry"]["tier"] == "core"

    actions = {
        (row["action"], row["detail"]) for row in client.app.state.store.list_audit(limit=20)
    }
    assert ("pipeline.promote", "name=rnaseq") in actions
    acknowledged_rows = [
        row
        for row in client.app.state.store.list_audit(limit=20)
        if row["action"] == "pipeline.promote.acknowledged"
    ]
    assert acknowledged_rows, "the acknowledgement must be audited"
    assert "unverified=" in acknowledged_rows[0]["detail"]
