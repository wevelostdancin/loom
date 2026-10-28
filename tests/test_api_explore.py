"""Tests for the explore API surface: facts and the read-only support matrix."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.core.config import LoomConfig
from loom.explore.models import DataKind, PipelineValidation, ValidationStatus
from loom.server.api import create_app


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    return TestClient(create_app(config))


def test_session_facts_roundtrip(client: TestClient) -> None:
    store = client.app.state.store
    store.create_session("s1", source="interactive", task_text="E. coli WGS")
    store.set_fact("s1", "decision", {"action": "auto", "reasons": ["all checks passed"]})

    response = client.get("/sessions/s1/facts")

    assert response.status_code == 200
    assert response.json() == {
        "session_id": "s1",
        "facts": {"decision": {"action": "auto", "reasons": ["all checks passed"]}},
    }


def test_unknown_session_facts_is_404(client: TestClient) -> None:
    assert client.get("/sessions/nope/facts").status_code == 404


def test_support_matrix_starts_empty(client: TestClient) -> None:
    response = client.get("/support/matrix")

    assert response.status_code == 200
    assert response.json() == {"items": []}


def test_validation_write_endpoint_is_gone(client: TestClient) -> None:
    response = client.post(
        "/validations",
        json={
            "pipeline": "bacass",
            "organism_pack": "ecoli_k12",
            "data_kind": "wgs",
            "status": "validated",
        },
    )

    # The SPA GET catch-all claims every unclaimed path, so the router answers
    # a POST to the removed route with 405 instead of FastAPI's usual 404.
    assert response.status_code == 405
    assert client.get("/support/matrix").json() == {"items": []}


def test_support_matrix_is_readable_and_filterable(client: TestClient) -> None:
    store = client.app.state.store
    store.upsert_validation(
        PipelineValidation(
            pipeline="bacass",
            organism_pack="ecoli_k12",
            data_kind=DataKind.WGS,
            status=ValidationStatus.VALIDATED,
        )
    )

    matrix = client.get("/support/matrix").json()["items"]
    assert [(row["pipeline"], row["data_kind"], row["status"]) for row in matrix] == [
        ("bacass", "wgs", "validated")
    ]
    assert client.get("/support/matrix?status=experimental").json() == {"items": []}
    assert client.get("/support/matrix?status=bogus").status_code == 422


def test_explore_report_renders_five_sections_from_facts(client: TestClient) -> None:
    store = client.app.state.store
    store.create_session("s1", source="interactive")
    store.set_fact("s1", "data_profile", {"data_dir": "/data/e_coli"})
    store.set_fact(
        "s1",
        "decision",
        {"action": "auto", "reasons": ["panel match"]},
    )
    store.set_fact(
        "s1",
        "verification",
        {
            "status": "pass",
            "checks": [{"check": "genome_size", "status": "pass", "value": 4.6e6}],
            "not_checked": ["busco"],
        },
    )

    response = client.get("/sessions/s1/report/explore")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/markdown")
    text = response.text
    for heading in (
        "## What I understood about the data",
        "## Decision",
        "## Chain and reference",
        "## Self-check",
        "## Applicability limits",
    ):
        assert heading in text
    assert "busco" in text


def test_explore_report_requires_facts(client: TestClient) -> None:
    store = client.app.state.store
    store.create_session("s1", source="interactive")

    assert client.get("/sessions/s1/report/explore").status_code == 404


def test_explore_report_rejects_invalid_facts(client: TestClient) -> None:
    store = client.app.state.store
    store.create_session("s1", source="interactive")
    store.set_fact("s1", "data_profile", {"data_dir": "/data/e_coli"})
    store.set_fact("s1", "decision", {"action": "auto"})

    assert client.get("/sessions/s1/report/explore").status_code == 422
