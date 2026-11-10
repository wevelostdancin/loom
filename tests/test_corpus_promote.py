"""Promotion: an algorithm becomes a skill/manifest only after a human approves.

Spec §11: ``promote`` is the single mandatory HITL point of the research loop.
The agent's tool only *proposes* — a pending proposal that names the algorithm,
its artifact sha256 and the file that would be written. Nothing is written and
nothing is removed from the corpus until a human calls the approve endpoint;
approving writes the target file and the provenance chain
(algorithm → evidence → session/step → who/when) into the audit trail.
"""

from __future__ import annotations

import json
from collections.abc import Generator
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.agent.skills import SkillRegistry
from loom.agent.tools.base import TOOL_ERROR, ToolDispatcher, ToolEffect, ToolRegistry
from loom.agent.tools.promote import PROMOTION_REFUSED, PromoteTools
from loom.core.config import LoomConfig
from loom.corpus.models import Algorithm, ExperimentNote
from loom.corpus.promote import (
    PromoteError,
    PromoteNotFound,
    PromoteStateError,
    approve_proposal,
    create_proposal,
    get_proposal,
)
from loom.corpus.service import attach_algorithm, attach_experiment_note
from loom.corpus.store import SqliteCorpusStore
from loom.registry.enums import AnalysisType
from loom.registry.index import RegistryIndex
from loom.registry.loader import load_pipeline
from loom.registry.on_demand import approve_pipeline
from loom.server.api import create_app
from loom.server.store import SessionStore

SHA = "a" * 64
ARTIFACT = "artifacts/maize_drought_score.py"
#: The registry identity a pipeline promotion must name (an Algorithm carries none).
PIPELINE_IDENTITY = {
    "analysis_type": "rnaseq_de",
    "nextflow": "nf-core/rnaseq",
    "revision": "3.14.0",
}


@pytest.fixture()
def store(tmp_path: Path) -> Generator[SessionStore, None, None]:
    s = SessionStore(str(tmp_path / "loom.db"))
    # The Explore run mode is the free HITL profile (spec §5.4).
    s.create_session("s1", source="interactive", agent_mode="explore")
    yield s
    s.close()


@pytest.fixture()
def corpus(store: SessionStore) -> SqliteCorpusStore:
    return SqliteCorpusStore(store)


@pytest.fixture()
def roots(tmp_path: Path) -> tuple[Path, Path]:
    skills = tmp_path / "skills"
    pipelines = tmp_path / "pipelines"
    skills.mkdir()
    pipelines.mkdir()
    return skills, pipelines


@pytest.fixture()
def algorithm(store: SessionStore) -> str:
    return attach_algorithm(
        store,
        Algorithm(
            name="maize-drought-score",
            description="Drought response score from a normalised expression matrix",
            session_id="s1",
            artifact_path=ARTIFACT,
            sha256=SHA,
        ),
        session_id="s1",
        step_id="step-3",
    )


def _propose(
    store: SessionStore,
    algorithm_id: str,
    roots: tuple[Path, Path],
    target: str = "skill",
    **identity: str,
) -> dict[str, object]:
    skills, pipelines = roots
    return create_proposal(
        store,
        algorithm_id=algorithm_id,
        target=target,
        session_id="s1",
        skills_root=skills,
        registry_root=pipelines,
        **identity,
    )


def test_promote_creates_pending_proposal_not_target(
    store: SessionStore, corpus: SqliteCorpusStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    skills, _ = roots

    proposal = _propose(store, algorithm, roots)

    assert proposal["status"] == "pending"
    assert proposal["algorithm_id"] == algorithm
    assert proposal["target"] == "skill"
    assert proposal["name"] == "maize-drought-score"
    assert proposal["sha256"] == SHA
    assert str(proposal["approval_endpoint"]).endswith("/approve")

    # The proposal names the file it would create; the file does not exist yet.
    assert proposal["target_path"] == str(skills / "maize-drought-score" / "SKILL.md")
    assert not Path(str(proposal["target_path"])).exists()
    assert not (skills / "maize-drought-score").exists()

    pending = get_proposal(store, str(proposal["proposal_id"]))
    assert pending is not None
    assert pending.status == "pending"
    assert pending.approved_at is None
    assert pending.approved_by is None


def test_approve_writes_target_and_provenance_chain(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    skills, pipelines = roots
    note_id = attach_experiment_note(
        store,
        ExperimentNote(
            text="holdout AUC 0.87 on the drought time course",
            run_id="run-1",
            artifact_path=ARTIFACT,
        ),
        session_id="s1",
        step_id="step-4",
    )
    proposal = _propose(store, algorithm, roots)
    proposal_id = str(proposal["proposal_id"])

    result = approve_proposal(
        store,
        proposal_id,
        actor="pilot",
        skills_root=skills,
        registry_root=pipelines,
    )

    target = Path(result["target_path"])
    assert target == skills / "maize-drought-score" / "SKILL.md"
    text = target.read_text(encoding="utf-8")
    # The promoted file carries its provenance: what code, which bytes, where it ran.
    assert "maize-drought-score" in text
    assert SHA in text
    assert ARTIFACT in text
    assert algorithm in text
    assert note_id in text
    assert "pilot" in text

    # The written skill is a real skill: the bundled registry loads it.
    skill = SkillRegistry(skills, pipelines=set()).get("maize-drought-score")
    assert skill.description.startswith("Drought response score")
    assert skill.body.startswith("# Когда применять")

    with store.locked() as conn:
        audits = conn.execute(
            "SELECT actor, action, session_id, detail FROM audit WHERE action = 'promote.approve'"
        ).fetchall()
    assert len(audits) == 1
    assert (audits[0]["actor"], audits[0]["session_id"]) == ("pilot", "s1")
    chain = json.loads(audits[0]["detail"])
    assert chain["algorithm_id"] == algorithm
    assert chain["sha256"] == SHA
    assert chain["artifact_path"] == ARTIFACT
    assert chain["experiment_notes"] == [note_id]
    assert chain["steps"] == ["step-3", "step-4"]
    assert chain["target"] == "skill"
    assert chain["target_path"] == str(target)
    assert chain["approved_by"] == "pilot"
    assert chain["approved_at"]

    approved = get_proposal(store, proposal_id)
    assert approved is not None
    assert approved.status == "approved"
    assert approved.approved_by == "pilot"
    assert approved.approved_at == chain["approved_at"]
    assert result["provenance"]["algorithm_id"] == algorithm


def test_unapproved_algorithm_stays_in_corpus(
    store: SessionStore, corpus: SqliteCorpusStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = _propose(store, algorithm, roots)

    # No approval: the material is untouched, the corpus still owns the algorithm.
    entity = corpus.get(algorithm)
    assert entity is not None
    assert entity.kind == "algorithm"
    assert entity.payload["sha256"] == SHA
    assert [item.id for item in corpus.by_session("s1")] == [algorithm]
    pending = get_proposal(store, str(proposal["proposal_id"]))
    assert pending is not None
    assert pending.status == "pending"

    # Approval promotes the algorithm; it never deletes the corpus row.
    approve_proposal(
        store,
        str(proposal["proposal_id"]),
        skills_root=roots[0],
        registry_root=roots[1],
    )
    assert corpus.get(algorithm) is not None


def test_promote_requires_human_approval_even_in_free_profile(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    skills, pipelines = roots
    registry = ToolRegistry()
    PromoteTools(
        store=store,
        session_id="s1",
        skills_root=skills,
        registry_root=pipelines,
    ).register(registry)
    spec = registry.get("promote")
    # A READ effect is the structural guarantee: the free profile never asks for
    # approval of reads, so no policy preset can auto-approve this write.
    assert spec.effect is ToolEffect.READ
    session = store.get_session("s1")
    assert session is not None
    assert session["agent_mode"] == "explore"

    result = ToolDispatcher().run(
        spec, {"algorithm_id": algorithm, "target": "skill", "name": "maize-drought-score"}
    )

    assert result.ok
    assert result.data["approval_required"] is True
    proposal = result.data["proposal"]
    assert proposal["status"] == "pending"
    assert proposal["target_path"] == str(skills / "maize-drought-score" / "SKILL.md")
    # Nothing was written: only the human approval endpoint creates the file.
    assert not (skills / "maize-drought-score").exists()
    pending = get_proposal(store, proposal["proposal_id"])
    assert pending is not None
    assert pending.status == "pending"


def test_approve_writes_a_registry_valid_pipeline_manifest(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    _, pipelines = roots

    pipeline = _propose(store, algorithm, roots, target="pipeline", **PIPELINE_IDENTITY)
    assert pipeline["pipeline"] == PIPELINE_IDENTITY
    pipeline_result = approve_proposal(
        store,
        str(pipeline["proposal_id"]),
        skills_root=roots[0],
        registry_root=pipelines,
    )
    pipeline_path = Path(pipeline_result["target_path"])
    assert pipeline_path == pipelines / "maize-drought-score" / "pipeline.yaml"
    assert SHA in pipeline_path.read_text(encoding="utf-8")

    # loom.registry accepts the approved file: no placeholder analysis_type, a
    # pinned Nextflow entry, and the index lists it as a draft (not runnable
    # until the registry's own review gate approves it).
    spec = load_pipeline(pipeline_path)
    assert spec.name == "maize-drought-score"
    assert spec.analysis_type is AnalysisType.RNASEQ_DE
    assert (spec.nextflow.pipeline, spec.nextflow.revision) == ("nf-core/rnaseq", "3.14.0")
    assert spec.status == "draft"
    assert spec.runnable is False
    index = RegistryIndex(pipelines)
    assert index.errors() == []
    assert {entry.name: entry.state for entry in index.all_entries()} == {
        "maize-drought-score": "draft"
    }

    # The promoted entry is usable: the registry's review gate can approve it.
    approved = approve_pipeline(pipelines, "maize-drought-score")
    assert approved.runnable is True
    assert RegistryIndex(pipelines).errors() == []


def test_approve_writes_a_chain_step_manifest(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    _, pipelines = roots

    chain = _propose(store, algorithm, roots, target="chain_step")
    chain_result = approve_proposal(
        store,
        str(chain["proposal_id"]),
        skills_root=roots[0],
        registry_root=pipelines,
    )
    chain_path = Path(chain_result["target_path"])
    assert chain_path == pipelines / "chains" / "maize-drought-score.yaml"
    spec = yaml.safe_load(chain_path.read_text(encoding="utf-8"))
    assert spec["id"] == "maize-drought-score"
    assert [step["pipeline"] for step in spec["steps"]] == ["maize-drought-score"]


def test_a_pipeline_proposal_the_registry_cannot_use_is_refused(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    for identity in (
        {},
        {"analysis_type": "rnaseq_de"},
        {"analysis_type": "TODO", "nextflow": "nf-core/rnaseq", "revision": "3.14.0"},
        {"analysis_type": "rnaseq_de", "nextflow": "nf-core/rnaseq", "revision": "latest"},
    ):
        with pytest.raises(PromoteError):
            _propose(store, algorithm, roots, target="pipeline", **identity)

    # Refused before the proposal exists: nothing recorded, nothing written.
    with store.locked() as conn:
        rows = conn.execute("SELECT COUNT(*) AS n FROM corpus_promotions").fetchone()
    assert rows["n"] == 0
    assert not (roots[1] / "maize-drought-score").exists()


def test_approval_refuses_a_pipeline_identity_the_registry_would_reject(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    _, pipelines = roots
    proposal = _propose(store, algorithm, roots, target="pipeline", **PIPELINE_IDENTITY)
    stored = get_proposal(store, str(proposal["proposal_id"]))
    assert stored is not None
    payload = dict(stored.payload)
    payload["pipeline"] = {**payload["pipeline"], "analysis_type": "TODO"}
    # The row changed after the human saw the proposal: approval re-validates.
    with store.write_transaction() as conn:
        conn.execute(
            "UPDATE corpus_promotions SET payload = ? WHERE id = ?",
            (json.dumps(payload), stored.id),
        )

    with pytest.raises(PromoteError):
        approve_proposal(
            store,
            str(proposal["proposal_id"]),
            skills_root=roots[0],
            registry_root=pipelines,
        )

    assert not (pipelines / "maize-drought-score" / "pipeline.yaml").exists()
    pending = get_proposal(store, str(proposal["proposal_id"]))
    assert pending is not None
    assert pending.status == "pending"


def test_the_promote_tool_refuses_a_pipeline_without_a_registry_identity(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    registry = ToolRegistry()
    PromoteTools(
        store=store,
        session_id="s1",
        skills_root=roots[0],
        registry_root=roots[1],
    ).register(registry)

    result = ToolDispatcher().run(
        registry.get("promote"), {"algorithm_id": algorithm, "target": "pipeline"}
    )

    assert result.ok is False
    assert result.error_code == PROMOTION_REFUSED
    assert "analysis_type" in (result.error or "")


def test_the_promote_tool_answers_a_broken_payload_with_a_result(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    registry = ToolRegistry()
    PromoteTools(
        store=store,
        session_id="s1",
        skills_root=roots[0],
        registry_root=roots[1],
    ).register(registry)
    # A payload that is no longer JSON: json.loads fails inside the corpus
    # store, which is neither PromoteNotFound nor PromoteError.
    with store.write_transaction() as conn:
        conn.execute("UPDATE corpus_entities SET payload = ? WHERE id = ?", ("{broken", algorithm))

    result = ToolDispatcher().run(
        registry.get("promote"), {"algorithm_id": algorithm, "target": "skill"}
    )

    assert result.ok is False
    assert result.error_code == TOOL_ERROR
    assert (result.error or "").startswith("promote: ")


def test_the_promote_tool_answers_an_unreachable_root_with_a_result(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = ToolRegistry()
    PromoteTools(
        store=store,
        session_id="s1",
        skills_root=roots[0],
        registry_root=roots[1],
    ).register(registry)

    def _unreachable(self: Path, *_args: object, **_kwargs: object) -> bool:
        raise OSError("read-only file system")

    # The corpus layer hitting the filesystem: the target check raises an
    # OSError the handler must turn into a result, never re-raise.
    monkeypatch.setattr(Path, "exists", _unreachable)

    result = ToolDispatcher().run(
        registry.get("promote"), {"algorithm_id": algorithm, "target": "skill"}
    )

    assert result.ok is False
    assert result.error_code == TOOL_ERROR
    assert "read-only file system" in (result.error or "")


def test_unknown_algorithm_and_double_approval_are_refused(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    with pytest.raises(PromoteNotFound):
        _propose(store, "missing-algorithm", roots)

    proposal = _propose(store, algorithm, roots)
    approve_proposal(
        store,
        str(proposal["proposal_id"]),
        skills_root=roots[0],
        registry_root=roots[1],
    )
    with pytest.raises(PromoteStateError):
        approve_proposal(
            store,
            str(proposal["proposal_id"]),
            skills_root=roots[0],
            registry_root=roots[1],
        )


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    skills = tmp_path / "api-skills"
    pipelines = tmp_path / "api-pipelines"
    skills.mkdir()
    pipelines.mkdir()
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        artifact_root=str(tmp_path / "artifacts"),
        skills_path=str(skills),
        registry_path=str(pipelines),
    )
    return TestClient(create_app(config))


def test_approve_endpoint_is_the_human_gate(client: TestClient) -> None:
    store = client.app.state.store
    store.create_session("s1", source="interactive", agent_mode="explore")
    algorithm = attach_algorithm(
        store,
        Algorithm(
            name="maize-drought-score",
            description="Drought response score",
            session_id="s1",
            artifact_path=ARTIFACT,
            sha256=SHA,
        ),
        session_id="s1",
    )
    config = client.app.state.config
    proposal = create_proposal(
        store,
        algorithm_id=algorithm,
        target="skill",
        session_id="s1",
        skills_root=config.skills_path,
        registry_root=config.registry_path,
    )

    response = client.post(f"/corpus/promote/{proposal['proposal_id']}/approve")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "approved"
    assert Path(body["target_path"]).is_file()
    with store.locked() as conn:
        row = conn.execute(
            "SELECT actor, detail FROM audit WHERE action = 'promote.approve'"
        ).fetchone()
    assert row is not None
    assert row["actor"] == config.actor
    assert json.loads(row["detail"])["algorithm_id"] == algorithm

    missing = client.post("/corpus/promote/nope/approve")
    assert missing.status_code == 404
