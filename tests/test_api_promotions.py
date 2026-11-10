"""Promotion approval queue: the session panel reads it, the human decides.

The agent only proposes; this endpoint is what the Explore session panel calls
to render the pending promotions of its session, and approving one writes the
target file (verified against the corpus digest) and its provenance.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.core.config import LoomConfig
from loom.corpus.models import Algorithm
from loom.corpus.service import attach_algorithm
from loom.server.api import create_app

SCRIPT_BODY = "nextflow.enable.dsl = 2\n"
SHA = hashlib.sha256(SCRIPT_BODY.encode("utf-8")).hexdigest()


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        skills_path=str(tmp_path / "skills"),
        registry_path=str(tmp_path / "pipelines"),
        artifact_root=str(tmp_path / "runs"),
        user_skills_path=str(tmp_path / "user-skills"),
        skills_state_path=str(tmp_path / "skills.json"),
    )
    (tmp_path / "skills").mkdir()
    (tmp_path / "pipelines").mkdir()
    return TestClient(create_app(config))


def _seed(client: TestClient, tmp_path: Path) -> str:
    """One session with one algorithm whose code exists on disk."""
    store = client.app.state.store
    store.create_session("s1", source="interactive", agent_mode="explore")
    workspace = tmp_path / "runs" / "s1" / "workspace" / "artifacts"
    workspace.mkdir(parents=True)
    (workspace / "score.py").write_text(SCRIPT_BODY, encoding="utf-8")
    return attach_algorithm(
        store,
        Algorithm(
            name="drought-score",
            description="Drought response score",
            session_id="s1",
            artifact_path="artifacts/score.py",
            sha256=SHA,
        ),
        session_id="s1",
    )


def test_the_queue_starts_empty(client: TestClient) -> None:
    response = client.get("/corpus/promotions", params={"session_id": "s1"})

    assert response.status_code == 200
    assert response.json()["items"] == []


def test_a_proposal_appears_in_the_queue_and_leaves_it_when_approved(
    client: TestClient, tmp_path: Path
) -> None:
    algorithm = _seed(client, tmp_path)
    from loom.corpus.promote import create_proposal

    proposal = create_proposal(
        client.app.state.store,
        algorithm_id=algorithm,
        target="pipeline",
        session_id="s1",
        analysis_type="rnaseq_de",
        nextflow="nf-core/rnaseq",
        revision="3.14.0",
        expected_outputs=[
            {"name": "table", "path": "results/de.tsv", "kind": "file", "format": "tsv"}
        ],
        script="main.nf",
        skills_root=str(tmp_path / "skills"),
        registry_root=str(tmp_path / "pipelines"),
        artifact_roots=(tmp_path / "runs" / "s1" / "workspace",),
    )

    pending = client.get("/corpus/promotions", params={"session_id": "s1"})
    assert pending.status_code == 200
    items = pending.json()["items"]
    assert [item["proposal_id"] for item in items] == [proposal["proposal_id"]]
    assert items[0]["name"] == "drought-score"
    assert items[0]["target"] == "pipeline"

    approved = client.post(f"/corpus/promote/{proposal['proposal_id']}/approve")
    assert approved.status_code == 200, approved.text
    assert (tmp_path / "pipelines" / "drought-score" / "main.nf").is_file()

    after = client.get("/corpus/promotions", params={"session_id": "s1"})
    assert after.json()["items"] == []
