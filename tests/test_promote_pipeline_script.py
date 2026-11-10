"""A pipeline promotion copies the script next to the manifest (spec §11).

A manifest alone is a pipeline that fails on its first run: the registry would
list it as approved while the Nextflow entry it names was never written. These
tests pin the fix: an algorithm whose artifact is a .nf script lands as
pipelines/<slug>/main.nf next to pipeline.yaml, the digest the corpus recorded
is re-verified first, and the manifest is pointed at the copied file.
"""

from __future__ import annotations

import hashlib
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from loom.corpus.models import Algorithm
from loom.corpus.promote import (
    PromoteError,
    PromoteStateError,
    Promotion,
    approve_proposal,
    create_proposal,
    get_proposal,
)
from loom.corpus.service import attach_algorithm
from loom.registry.index import RegistryIndex
from loom.registry.loader import load_pipeline
from loom.server.store import SessionStore

SLUG = "maize-drought-score"
SCRIPT_NAME = "maize_score.nf"
SCRIPT = """workflow {
    channel.empty()
}
"""
#: The manifest the agent writes before the promotion exists: a relative script.
PIPELINE_CONTENT = """schema_version: 1
name: maize-drought-score
version: 0.1.0
description: Drought response score from a normalised expression matrix
analysis_type: rnaseq_de
organism_scope: [Zea_mays]
input_types: [fastq]
reference_required: false
tier: optional
status: approved
nextflow:
  pipeline: maize_score.nf
  revision: local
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
def workspace(tmp_path: Path) -> Path:
    """The session workspace the artifact was written in."""
    directory = tmp_path / "runs" / "s1" / "workspace"
    directory.mkdir(parents=True)
    return directory


@pytest.fixture()
def artifact_root(tmp_path: Path) -> Path:
    return tmp_path / "runs"


def _attach(
    store: SessionStore,
    workspace: Path,
    *,
    name: str = SCRIPT_NAME,
    body: str = SCRIPT,
    artifact_path: str | None = None,
) -> str:
    script = workspace / name
    script.write_text(body, encoding="utf-8")
    return attach_algorithm(
        store,
        Algorithm(
            name=SLUG,
            description="Drought response score from a normalised expression matrix",
            session_id="s1",
            artifact_path=artifact_path or name,
            sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
        ),
        session_id="s1",
    )


def _propose(
    store: SessionStore,
    algorithm_id: str,
    roots: tuple[Path, Path],
    *,
    content: str = PIPELINE_CONTENT,
) -> Promotion:
    return create_proposal(
        store,
        "s1",
        algorithm_id,
        "pipeline",
        content=content,
        name=SLUG,
        skills_root=roots[0],
        registry_root=roots[1],
    )


def _approve(
    store: SessionStore,
    proposal: Promotion,
    roots: tuple[Path, Path],
    artifact_roots: tuple[Path, ...],
) -> dict[str, Any]:
    return approve_proposal(
        store,
        proposal.id,
        skills_root=roots[0],
        registry_root=roots[1],
        artifact_roots=artifact_roots,
        actor="human",
    )


def test_a_pipeline_promotion_copies_the_script_next_to_the_manifest(
    store: SessionStore,
    roots: tuple[Path, Path],
    workspace: Path,
    artifact_root: Path,
) -> None:
    algorithm = _attach(store, workspace)
    proposal = _propose(store, algorithm, roots)
    # The reviewed manifest already names the file the approval will copy.
    assert f"pipelines/{SLUG}/main.nf" in proposal.payload["content"]
    assert (
        proposal.payload["content_sha256"]
        == hashlib.sha256(proposal.payload["content"].encode("utf-8")).hexdigest()
    )

    result = _approve(store, proposal, roots, (artifact_root, workspace))

    pipeline_dir = roots[1] / SLUG
    manifest = pipeline_dir / "pipeline.yaml"
    script = pipeline_dir / "main.nf"
    assert Path(str(result["target_path"])) == manifest.resolve()
    assert script.read_text(encoding="utf-8") == SCRIPT
    assert result["script_path"] == str(script)
    spec = load_pipeline(manifest)
    assert spec.nextflow.pipeline == f"pipelines/{SLUG}/main.nf"
    assert spec.runnable is True
    # The registry sees a pipeline it can execute, not a manifest naming a
    # file nobody wrote.
    index = RegistryIndex(roots[1])
    assert index.errors() == []
    assert index.require_runnable(SLUG).name == SLUG
    assert {entry.name: entry.state for entry in index.all_entries()} == {SLUG: "executable"}
    chain = result["provenance"]
    assert chain["script_sha256"] == hashlib.sha256(SCRIPT.encode("utf-8")).hexdigest()
    assert chain["script_path"] == str(script)
    assert Path(str(chain["script_source"])) == (workspace / SCRIPT_NAME).resolve()


def test_a_changed_artifact_is_refused_and_writes_nothing(
    store: SessionStore,
    roots: tuple[Path, Path],
    workspace: Path,
    artifact_root: Path,
) -> None:
    algorithm = _attach(store, workspace)
    proposal = _propose(store, algorithm, roots)
    # The workspace file changed after the digest was attached: the approval
    # would ship code nobody approved under the recorded name.
    (workspace / SCRIPT_NAME).write_text(SCRIPT + "# edited after attach\n", encoding="utf-8")

    with pytest.raises(PromoteError):
        _approve(store, proposal, roots, (artifact_root, workspace))

    assert not (roots[1] / SLUG).exists()
    pending = get_proposal(store, proposal.id)
    assert pending is not None and pending.status == "pending"


def test_an_artifact_outside_the_roots_is_refused(
    store: SessionStore,
    roots: tuple[Path, Path],
    workspace: Path,
    artifact_root: Path,
    tmp_path: Path,
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    script = elsewhere / SCRIPT_NAME
    script.write_text(SCRIPT, encoding="utf-8")
    algorithm = _attach(store, workspace, artifact_path=str(script), body=SCRIPT)
    proposal = _propose(store, algorithm, roots)

    with pytest.raises(PromoteError):
        _approve(store, proposal, roots, (artifact_root, workspace))

    assert not (roots[1] / SLUG).exists()


def test_a_python_artifact_still_writes_only_the_manifest(
    store: SessionStore,
    roots: tuple[Path, Path],
    workspace: Path,
    artifact_root: Path,
) -> None:
    helper = workspace / "maize_score.py"
    helper.write_text("print('score')\n", encoding="utf-8")
    algorithm = _attach(
        store,
        workspace,
        name="maize_score.py",
        body="print('score')\n",
        artifact_path="maize_score.py",
    )
    content = PIPELINE_CONTENT.replace("pipeline: maize_score.nf", "pipeline: nf-core/rnaseq")
    proposal = _propose(store, algorithm, roots, content=content)

    result = _approve(store, proposal, roots, (artifact_root, workspace))

    pipeline_dir = roots[1] / SLUG
    assert (pipeline_dir / "pipeline.yaml").read_text(encoding="utf-8") == content
    assert not (pipeline_dir / "main.nf").exists()
    assert "script_path" not in result


def test_an_existing_different_main_nf_is_not_overwritten(
    store: SessionStore,
    roots: tuple[Path, Path],
    workspace: Path,
    artifact_root: Path,
) -> None:
    algorithm = _attach(store, workspace)
    proposal = _propose(store, algorithm, roots)
    pipeline_dir = roots[1] / SLUG
    pipeline_dir.mkdir(parents=True)
    (pipeline_dir / "main.nf").write_text("// hand-edited by the operator\n", encoding="utf-8")

    with pytest.raises(PromoteStateError):
        _approve(store, proposal, roots, (artifact_root, workspace))

    assert (pipeline_dir / "main.nf").read_text(encoding="utf-8") == (
        "// hand-edited by the operator\n"
    )
    assert not (pipeline_dir / "pipeline.yaml").exists()
