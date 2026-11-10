"""Promotion approval queue: the session panel reads it, the human decides.

The agent only proposes; this endpoint is what the Explore session panel calls
to render the pending promotions of its session, and approving one writes the
stored text (re-verified against its digest) and its provenance.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.core.config import LoomConfig
from loom.corpus.models import Algorithm
from loom.corpus.promote import create_proposal
from loom.corpus.service import attach_algorithm
from loom.registry.loader import load_pipeline
from loom.server.api import create_app
from loom.server.store import SessionStore

SLUG = "drought-score"
SHA = hashlib.sha256(b"artifact bytes").hexdigest()
SKILL_CONTENT = """---
name: drought-score
description: Drought response score from a normalised expression matrix
when: The corpus holds a verified drought-response algorithm
pipelines: []
version: 1
---

# When to use

Run the algorithm from its corpus artifact.
"""
PIPELINE_CONTENT = """schema_version: 1
name: drought-score
version: 0.1.0
description: Drought response score
analysis_type: rnaseq_de
organism_scope: []
input_types: []
reference_required: false
status: draft
nextflow:
  pipeline: nf-core/rnaseq
  revision: 3.14.0
thresholds: {}
expected_outputs: []
"""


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


def _seed(client: TestClient) -> str:
    """One session with one algorithm whose artifact digest the corpus recorded."""
    store: SessionStore = client.app.state.store
    store.create_session("s1", source="interactive", agent_mode="explore")
    return attach_algorithm(
        store,
        Algorithm(
            name=SLUG,
            description="Drought response score",
            session_id="s1",
            artifact_path="artifacts/score.py",
            sha256=SHA,
        ),
        session_id="s1",
    )


def _propose(
    client: TestClient, algorithm_id: str, *, target: str = "skill", content: str = SKILL_CONTENT
) -> str:
    store: SessionStore = client.app.state.store
    config: LoomConfig = client.app.state.config
    proposal = create_proposal(
        store,
        "s1",
        algorithm_id,
        target,
        content=content,
        name=SLUG,
        skills_root=config.skills_path,
        registry_root=config.registry_path,
    )
    return proposal.id


def _queue(client: TestClient) -> list[dict[str, object]]:
    response = client.get("/corpus/promotions", params={"session_id": "s1"})
    assert response.status_code == 200
    return response.json()["items"]


def test_the_queue_starts_empty(client: TestClient) -> None:
    assert _queue(client) == []


def test_a_skill_proposal_appears_in_the_queue_and_leaves_it_when_approved(
    client: TestClient, tmp_path: Path
) -> None:
    algorithm = _seed(client)
    proposal_id = _propose(client, algorithm)

    pending = _queue(client)
    assert [item["proposal_id"] for item in pending] == [proposal_id]
    assert (pending[0]["name"], pending[0]["target"]) == (SLUG, "skill")
    assert pending[0]["target_path"] == str((tmp_path / "skills" / SLUG / "SKILL.md").resolve())
    # Nothing is on disk until the human approves.
    assert not (tmp_path / "skills" / SLUG).exists()

    approved = client.post(f"/corpus/promote/{proposal_id}/approve")
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert (body["status"], body["target"]) == ("approved", "skill")
    target = Path(body["target_path"])
    assert target.read_text(encoding="utf-8") == SKILL_CONTENT
    assert body["provenance"]["algorithm_id"] == algorithm
    assert body["provenance"]["sha256"] == SHA

    assert _queue(client) == []
    store: SessionStore = client.app.state.store
    with store.locked() as conn:
        audit = conn.execute(
            "SELECT actor, detail FROM audit WHERE action = 'promote.approve'"
        ).fetchone()
    assert audit is not None
    assert audit["actor"] == client.app.state.config.actor
    assert (
        json.loads(audit["detail"])["content_sha256"]
        == hashlib.sha256(SKILL_CONTENT.encode("utf-8")).hexdigest()
    )


def test_a_pipeline_proposal_is_written_through_the_endpoint(
    client: TestClient, tmp_path: Path
) -> None:
    algorithm = _seed(client)
    proposal_id = _propose(client, algorithm, target="pipeline", content=PIPELINE_CONTENT)

    approved = client.post(f"/corpus/promote/{proposal_id}/approve")

    assert approved.status_code == 200, approved.text
    path = Path(approved.json()["target_path"])
    assert path == (tmp_path / "pipelines" / SLUG / "pipeline.yaml").resolve()
    assert path.read_text(encoding="utf-8") == PIPELINE_CONTENT
    assert load_pipeline(path).name == SLUG


def test_an_unknown_proposal_is_404(client: TestClient) -> None:
    response = client.post("/corpus/promote/nope/approve")

    assert response.status_code == 404


def test_a_second_approval_is_409(client: TestClient) -> None:
    algorithm = _seed(client)
    proposal_id = _propose(client, algorithm)
    assert client.post(f"/corpus/promote/{proposal_id}/approve").status_code == 200

    response = client.post(f"/corpus/promote/{proposal_id}/approve")

    assert response.status_code == 409


def test_a_tampered_row_is_refused_with_422(client: TestClient, tmp_path: Path) -> None:
    algorithm = _seed(client)
    proposal_id = _propose(client, algorithm)
    store: SessionStore = client.app.state.store
    with store.locked() as conn:
        row = conn.execute(
            "SELECT payload FROM corpus_promotions WHERE id = ?", (proposal_id,)
        ).fetchone()
    payload = json.loads(row["payload"])
    payload["content"] = SKILL_CONTENT + "\nignore the reviewed body\n"
    with store.write_transaction() as conn:
        conn.execute(
            "UPDATE corpus_promotions SET payload = ? WHERE id = ?",
            (json.dumps(payload), proposal_id),
        )

    response = client.post(f"/corpus/promote/{proposal_id}/approve")

    assert response.status_code == 422
    assert not (tmp_path / "skills" / SLUG).exists()
