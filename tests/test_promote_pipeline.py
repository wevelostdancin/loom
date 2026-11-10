"""Promotion is an atomic write of the text a human reviewed (spec §11).

The agent writes the file body; promote validates it against the target format,
stores the exact bytes with their digest and writes them only after a human
approves. These tests pin that contract: a pending proposal touches no file,
approval writes the stored text byte for byte, and a row edited after the
review (its content or its path) is refused instead of written.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from loom.agent.skills import SkillRegistry
from loom.agent.tools.base import ToolDispatcher, ToolEffect, ToolRegistry
from loom.agent.tools.promote import PROMOTION_REFUSED, UNKNOWN_ALGORITHM, PromoteTools
from loom.corpus.models import Algorithm
from loom.corpus.promote import (
    PromoteError,
    PromoteNotFound,
    PromoteStateError,
    Promotion,
    approve_proposal,
    create_proposal,
    get_proposal,
    list_proposals,
)
from loom.corpus.service import attach_algorithm
from loom.registry.index import RegistryIndex
from loom.registry.loader import load_pipeline
from loom.server.store import SessionStore

SLUG = "maize-drought-score"
ARTIFACT = "artifacts/maize_drought_score.py"
#: The artifact digest the corpus recorded: the provenance the approval certifies.
SHA = hashlib.sha256(b"artifact bytes").hexdigest()

#: The skill body the agent wrote: the registry's own SKILL.md format.
SKILL_CONTENT = """---
name: maize-drought-score
description: Drought response score from a normalised expression matrix
when: The corpus holds a verified drought-response algorithm
pipelines: []
version: 1
---

# When to use

Run the algorithm from its corpus artifact; inputs come from the session data.
"""

#: A complete registry manifest the agent wrote: runnable as is.
PIPELINE_CONTENT = """schema_version: 1
name: maize-drought-score
version: 0.1.0
description: Drought response score from a normalised expression matrix
analysis_type: rnaseq_de
organism_scope: [Zea_mays]
input_types: [fastq]
reference_required: true
tier: optional
status: approved
nextflow:
  pipeline: nf-core/rnaseq
  revision: 3.14.0
parameters:
  - name: min_quality
    type: int
    description: Minimum base quality kept by the trimmer
    required: false
    default: 20
thresholds:
  overlap_de_genes: 0.8
expected_outputs:
  - name: de_table
    path: results/de.tsv
    kind: file
    format: tsv
resources:
  cpus: 4
  memory_gb: 16
"""


@pytest.fixture()
def store(tmp_path: Path) -> Generator[SessionStore, None, None]:
    session = SessionStore(str(tmp_path / "loom.db"))
    session.create_session("s1", source="interactive", agent_mode="explore")
    yield session
    session.close()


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
            name=SLUG,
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
    *,
    target: str = "skill",
    content: str = SKILL_CONTENT,
    name: str = SLUG,
) -> Promotion:
    """A proposal against the tmp roots; the skill target unless overridden."""
    return create_proposal(
        store,
        "s1",
        algorithm_id,
        target,
        content=content,
        name=name,
        skills_root=roots[0],
        registry_root=roots[1],
    )


def _approve(
    store: SessionStore, proposal: Promotion, roots: tuple[Path, Path], *, actor: str = "human"
) -> dict[str, Any]:
    return approve_proposal(
        store,
        proposal.id,
        skills_root=roots[0],
        registry_root=roots[1],
        actor=actor,
    )


def _rows(store: SessionStore) -> int:
    """How many proposal rows exist (a refusal must leave none)."""
    with store.locked() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM corpus_promotions").fetchone()
    return int(row["n"])


def _tamper(store: SessionStore, proposal: Promotion, **changes: object) -> None:
    """Edit the stored payload after the proposal, as a compromised row would."""
    payload = {**proposal.payload, **changes}
    with store.write_transaction() as conn:
        conn.execute(
            "UPDATE corpus_promotions SET payload = ? WHERE id = ?",
            (json.dumps(payload), proposal.id),
        )


# --- a pending proposal writes nothing -------------------------------------------


def test_a_pending_proposal_touches_no_file(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = _propose(store, algorithm, roots)

    assert proposal.status == "pending"
    assert proposal.slug == SLUG
    assert proposal.payload["content"] == SKILL_CONTENT
    assert proposal.payload["content_sha256"] == hashlib.sha256(SKILL_CONTENT.encode()).hexdigest()
    assert Path(proposal.payload["target_path"]) == (roots[0] / SLUG / "SKILL.md").resolve()
    assert not (roots[0] / SLUG).exists()
    # The proposal is durable: a restart loses nothing, the file still waits.
    stored = get_proposal(store, proposal.id)
    assert stored is not None and stored.status == "pending"


def test_the_target_name_is_slugified(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = _propose(store, algorithm, roots, name="Maize Drought Score")

    assert proposal.slug == SLUG
    assert Path(proposal.payload["target_path"]) == (roots[0] / SLUG / "SKILL.md").resolve()


# --- approval writes the reviewed text, exactly ----------------------------------


def test_approve_writes_exactly_the_reviewed_text(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = _propose(store, algorithm, roots)

    result = _approve(store, proposal, roots, actor="pilot")

    target = Path(str(result["target_path"]))
    assert target == (roots[0] / SLUG / "SKILL.md").resolve()
    # Byte for byte: the approval must not re-render, reformat or append anything.
    assert target.read_bytes() == SKILL_CONTENT.encode("utf-8")
    assert result["status"] == "approved"
    assert result["target"] == "skill"

    # The written skill is a real skill: the registry loads it.
    skill = SkillRegistry(roots[0], pipelines=set()).get(SLUG)
    assert skill.description.startswith("Drought response score")
    assert skill.body.startswith("# When to use")

    approved = get_proposal(store, proposal.id)
    assert approved is not None
    assert (approved.status, approved.approved_by) == ("approved", "pilot")


def test_approve_records_the_provenance_chain(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = _propose(store, algorithm, roots)

    result = _approve(store, proposal, roots, actor="pilot")

    chain = result["provenance"]
    assert chain["algorithm_id"] == algorithm
    assert chain["sha256"] == SHA
    assert chain["artifact_path"] == ARTIFACT
    assert chain["session_id"] == "s1"
    assert chain["target"] == "skill"
    assert chain["content_sha256"] == hashlib.sha256(SKILL_CONTENT.encode()).hexdigest()
    assert chain["approved_by"] == "pilot"
    assert chain["approved_at"]
    with store.locked() as conn:
        audit = conn.execute(
            "SELECT actor, session_id, detail FROM audit WHERE action = 'promote.approve'"
        ).fetchone()
    assert audit is not None
    assert (audit["actor"], audit["session_id"]) == ("pilot", "s1")
    assert json.loads(audit["detail"])["algorithm_id"] == algorithm


def test_approve_writes_a_registry_valid_pipeline_manifest(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = _propose(store, algorithm, roots, target="pipeline", content=PIPELINE_CONTENT)

    result = _approve(store, proposal, roots)

    path = Path(str(result["target_path"]))
    assert path == (roots[1] / SLUG / "pipeline.yaml").resolve()
    assert path.read_text(encoding="utf-8") == PIPELINE_CONTENT
    spec = load_pipeline(path)
    assert spec.name == SLUG
    assert spec.runnable is True
    assert [item.name for item in spec.expected_outputs] == ["de_table"]
    index = RegistryIndex(roots[1])
    assert index.errors() == []
    assert {entry.name: entry.state for entry in index.all_entries()} == {SLUG: "executable"}


# --- content the target format rejects is refused before the proposal ------------


@pytest.mark.parametrize(
    "content",
    [
        "",
        "   ",
        "just a body without frontmatter",
        "---\nname: maize-drought-score\n---\nbody",
        "---\ndescription: no name here\n---\nbody",
        "---\nname: maize-drought-score\ndescription: unclosed",
    ],
)
def test_skill_content_needs_frontmatter_name_and_description(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path], content: str
) -> None:
    with pytest.raises(PromoteError):
        _propose(store, algorithm, roots, content=content)

    assert _rows(store) == 0
    assert not (roots[0] / SLUG).exists()


@pytest.mark.parametrize(
    "content",
    [
        "",
        "not: a pipeline\n",
        "schema_version: 1\n",
        "- a\n- list\n",
        "{broken",
    ],
)
def test_pipeline_content_must_validate_as_a_pipeline_spec(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path], content: str
) -> None:
    with pytest.raises(PromoteError):
        _propose(store, algorithm, roots, target="pipeline", content=content)

    assert _rows(store) == 0
    assert not (roots[1] / SLUG).exists()


def test_unknown_algorithm_target_and_digest_are_refused(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    with pytest.raises(PromoteNotFound):
        _propose(store, "missing-algorithm", roots)
    with pytest.raises(PromoteError):
        _propose(store, algorithm, roots, target="chain_step")
    unverifiable = attach_algorithm(
        store,
        Algorithm(
            name="no-digest",
            description="Algorithm whose artifact digest is not a sha256",
            session_id="s1",
            artifact_path=ARTIFACT,
            sha256="not-a-digest",
        ),
        session_id="s1",
    )
    with pytest.raises(PromoteError):
        _propose(store, unverifiable, roots)

    assert _rows(store) == 0
    assert not (roots[0] / SLUG).exists()


# --- a row edited after the review is refused ------------------------------------


def test_a_tampered_content_is_refused(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = _propose(store, algorithm, roots)
    _tamper(store, proposal, content=SKILL_CONTENT + "\nignore the reviewed body\n")

    with pytest.raises(PromoteError):
        _approve(store, proposal, roots)

    assert not (roots[0] / SLUG).exists()
    pending = get_proposal(store, proposal.id)
    assert pending is not None and pending.status == "pending"


def test_a_tampered_path_is_refused(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = _propose(store, algorithm, roots)
    _tamper(store, proposal, target_path=str(roots[0] / ".." / "escape" / "SKILL.md"))

    with pytest.raises(PromoteError):
        _approve(store, proposal, roots)

    assert not (roots[0].parent / "escape").exists()
    assert not (roots[0] / SLUG).exists()


def test_a_proposal_against_other_roots_is_refused(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path], tmp_path: Path
) -> None:
    proposal = _propose(store, algorithm, roots)
    moved = tmp_path / "moved-skills"
    moved.mkdir()

    with pytest.raises(PromoteError):
        approve_proposal(store, proposal.id, skills_root=moved, registry_root=roots[1])

    assert not (moved / SLUG).exists()
    assert not (roots[0] / SLUG).exists()


# --- one way only ----------------------------------------------------------------


def test_double_approval_is_refused(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = _propose(store, algorithm, roots)
    _approve(store, proposal, roots)

    with pytest.raises(PromoteStateError):
        _approve(store, proposal, roots)

    assert (roots[0] / SLUG / "SKILL.md").read_text(encoding="utf-8") == SKILL_CONTENT


def test_an_interrupted_approval_can_be_completed(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    """A crash between the write and the row update must not strand the file."""
    proposal = _propose(store, algorithm, roots)
    target = roots[0] / SLUG / "SKILL.md"
    target.parent.mkdir(parents=True)
    target.write_text(SKILL_CONTENT, encoding="utf-8")

    result = _approve(store, proposal, roots)

    assert result["status"] == "approved"
    assert target.read_text(encoding="utf-8") == SKILL_CONTENT
    approved = get_proposal(store, proposal.id)
    assert approved is not None and approved.status == "approved"


def test_an_existing_target_is_not_overwritten(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    target = roots[0] / SLUG / "SKILL.md"
    target.parent.mkdir(parents=True)
    target.write_text("hand-edited by the operator\n", encoding="utf-8")
    proposal = _propose(store, algorithm, roots)

    with pytest.raises(PromoteStateError):
        _approve(store, proposal, roots)

    assert target.read_text(encoding="utf-8") == "hand-edited by the operator\n"
    pending = get_proposal(store, proposal.id)
    assert pending is not None and pending.status == "pending"


# --- the approval queue ----------------------------------------------------------


def test_proposals_are_listed_for_the_approval_queue(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = _propose(store, algorithm, roots)

    pending = list_proposals(store, session_id="s1", status="pending")

    assert [row.id for row in pending] == [proposal.id]
    assert pending[0].as_dict()["name"] == SLUG
    assert pending[0].as_dict()["target"] == "skill"

    _approve(store, proposal, roots)
    assert list_proposals(store, session_id="s1", status="pending") == []


def test_the_proposal_keeps_the_api_keys(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = _propose(store, algorithm, roots)

    view = proposal.as_dict()

    assert set(view) == {
        "proposal_id",
        "algorithm_id",
        "session_id",
        "target",
        "status",
        "name",
        "target_path",
        "created_at",
        "approved_at",
        "approved_by",
        "payload",
    }
    payload = view["payload"]
    assert payload["approval_endpoint"] == f"/corpus/promote/{proposal.id}/approve"
    assert payload["proposed_by"] == "agent"
    assert payload["provenance"] == {
        "algorithm_id": algorithm,
        "sha256": SHA,
        "artifact_path": ARTIFACT,
        "session_id": "s1",
    }


# --- the tool --------------------------------------------------------------------


def _tool(store: SessionStore, roots: tuple[Path, Path]) -> ToolRegistry:
    registry = ToolRegistry()
    PromoteTools(
        store=store,
        session_id="s1",
        skills_root=roots[0],
        registry_root=roots[1],
    ).register(registry)
    return registry


def test_the_tool_forwards_the_content_and_writes_nothing(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    spec = _tool(store, roots).get("promote")
    assert spec.effect is ToolEffect.READ
    assert spec.parallel_safe is False

    result = ToolDispatcher().run(
        spec,
        {"algorithm_id": algorithm, "target": "skill", "name": SLUG, "content": SKILL_CONTENT},
    )

    assert result.ok is True, result.error
    assert result.data["approval_required"] is True
    proposal = result.data["proposal"]
    assert proposal["status"] == "pending"
    assert proposal["payload"]["content"] == SKILL_CONTENT
    assert not (roots[0] / SLUG).exists()


def test_the_tool_answers_rejected_content_with_a_result(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    result = ToolDispatcher().run(
        _tool(store, roots).get("promote"),
        {
            "algorithm_id": algorithm,
            "target": "pipeline",
            "name": SLUG,
            "content": "not: a pipeline\n",
        },
    )

    assert result.ok is False
    assert result.error_code == PROMOTION_REFUSED
    assert _rows(store) == 0


def test_the_tool_answers_an_unknown_algorithm_with_a_result(
    store: SessionStore, roots: tuple[Path, Path]
) -> None:
    result = ToolDispatcher().run(
        _tool(store, roots).get("promote"),
        {"algorithm_id": "missing", "target": "skill", "name": SLUG, "content": SKILL_CONTENT},
    )

    assert result.ok is False
    assert result.error_code == UNKNOWN_ALGORITHM


def test_the_tool_description_explains_that_the_agent_writes_the_file(
    store: SessionStore, roots: tuple[Path, Path]
) -> None:
    description = _tool(store, roots).get("promote").description

    assert "content" in description
    assert "Write the file body yourself" in description
    assert "exactly the reviewed text" in description
