"""A promoted pipeline is a runnable manifest, not a dead draft (spec §11).

The v0 promotion wrote ``status: draft`` with empty parameters, thresholds and
expected_outputs: the registry refuses to run it and the compiler falls over on
the missing outputs, so every promoted pipeline needed a second, manual edit.
These tests pin the v1 contract: a proposal that names the full specification
produces a manifest the registry can launch (status approved, non-empty
expected_outputs), while the old call without the specification keeps producing
an honest draft with a warning saying what is missing.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Generator
from pathlib import Path

import pytest
import yaml

from loom.agent.tools.base import ToolDispatcher, ToolRegistry
from loom.agent.tools.promote import PROMOTION_REFUSED, PromoteTools
from loom.corpus.models import Algorithm
from loom.corpus.promote import (
    PromoteError,
    approve_proposal,
    create_proposal,
    get_proposal,
    list_proposals,
)
from loom.corpus.service import attach_algorithm
from loom.registry.index import RegistryIndex
from loom.registry.loader import load_pipeline
from loom.server.store import SessionStore

#: The promoted code as the agent wrote it into the session workspace.
SCRIPT_BODY = "nextflow.enable.dsl = 2\n\nworkflow { }\n"
SHA = hashlib.sha256(SCRIPT_BODY.encode("utf-8")).hexdigest()
ARTIFACT = "artifacts/maize_drought_score.py"
#: The registry identity a pipeline promotion must name (an Algorithm carries none).
PIPELINE_IDENTITY = {
    "analysis_type": "rnaseq_de",
    "nextflow": "nf-core/rnaseq",
    "revision": "3.14.0",
}
#: A complete specification: the manifest it produces is launchable as is.
FULL_SPEC = {
    "parameters": [
        {
            "name": "min_quality",
            "type": "int",
            "description": "Minimum base quality kept by the trimmer",
            "required": False,
            "default": 20,
        }
    ],
    "expected_outputs": [
        {"name": "de_table", "path": "results/de.tsv", "kind": "file", "format": "tsv"}
    ],
    "thresholds": {"overlap_de_genes": 0.8},
    "resources": {"cpus": 4, "memory_gb": 16},
    "input_types": ["fastq"],
    "organism_scope": ["Zea_mays"],
    "script": "main.nf",
}


@pytest.fixture()
def store(tmp_path: Path) -> Generator[SessionStore, None, None]:
    s = SessionStore(str(tmp_path / "loom.db"))
    s.create_session("s1", source="interactive", agent_mode="explore")
    yield s
    s.close()


@pytest.fixture()
def roots(tmp_path: Path) -> tuple[Path, Path]:
    skills = tmp_path / "skills"
    pipelines = tmp_path / "pipelines"
    skills.mkdir()
    pipelines.mkdir()
    return skills, pipelines


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    """The session workspace holding the algorithm code (the corpus path)."""
    ws = tmp_path / "workspace"
    (ws / "artifacts").mkdir(parents=True)
    (ws / ARTIFACT).write_text(SCRIPT_BODY, encoding="utf-8")
    return ws


def _artifact_roots(roots: tuple[Path, Path]) -> tuple[Path, ...]:
    """The roots an artifact resolves against, derived from the tmp layout."""
    return (roots[1].parent / "workspace",)


@pytest.fixture()
def algorithm(store: SessionStore, workspace: Path) -> str:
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
    *,
    target: str = "pipeline",
    **fields: object,
) -> dict[str, object]:
    """A proposal against the tmp roots; pipeline identity unless overridden."""
    skills, pipelines = roots
    payload: dict[str, object] = {**PIPELINE_IDENTITY, **fields}
    return create_proposal(
        store,
        algorithm_id=algorithm_id,
        target=target,
        session_id="s1",
        skills_root=skills,
        registry_root=pipelines,
        artifact_roots=_artifact_roots(roots),
        **payload,
    )


def _approve(store: SessionStore, proposal: dict[str, object], roots: tuple[Path, Path]) -> Path:
    """Approve a proposal and return the written manifest path."""
    result = approve_proposal(
        store,
        str(proposal["proposal_id"]),
        skills_root=roots[0],
        registry_root=roots[1],
        artifact_roots=_artifact_roots(roots),
    )
    return Path(str(result["target_path"]))


def _promotion_rows(store: SessionStore) -> int:
    """How many proposal rows exist (a refusal must leave none)."""
    with store.locked() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM corpus_promotions").fetchone()
    return int(row["n"])


# --- the full specification is a runnable manifest --------------------------------


def test_a_full_specification_writes_a_runnable_manifest(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = _propose(store, algorithm, roots, **FULL_SPEC)

    assert proposal["status"] == "pending"
    assert proposal["warnings"] == []
    manifest = proposal["manifest"]
    assert isinstance(manifest, dict)
    assert manifest["status"] == "approved"

    path = _approve(store, proposal, roots)
    spec = load_pipeline(path)

    # The acceptance criterion: the registry can launch this manifest as is.
    assert spec.runnable is True
    assert spec.expected_outputs, "a runnable manifest needs expected_outputs"
    assert [item.name for item in spec.expected_outputs] == ["de_table"]
    assert [(item.path, item.kind, item.format) for item in spec.expected_outputs] == [
        ("results/de.tsv", "file", "tsv")
    ]
    assert [parameter.name for parameter in spec.parameters] == ["min_quality"]
    assert spec.parameters[0].default == 20
    assert spec.parameters[0].description == "Minimum base quality kept by the trimmer"
    assert spec.thresholds == {"overlap_de_genes": 0.8}
    assert (spec.resources.cpus, spec.resources.memory_gb) == (4, 16)
    assert spec.input_types == ["fastq"]
    assert spec.organism_scope == ["Zea_mays"]
    # The registry indexes it without errors and treats it as executable.
    index = RegistryIndex(roots[1])
    assert index.errors() == []
    assert {entry.name: entry.state for entry in index.all_entries()} == {
        "maize-drought-score": "executable"
    }


def test_the_parameters_and_thresholds_reach_the_yaml(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    path = _approve(store, _propose(store, algorithm, roots, **FULL_SPEC), roots)

    written = yaml.safe_load(path.read_text(encoding="utf-8"))

    assert written["parameters"][0]["name"] == "min_quality"
    assert written["parameters"][0]["default"] == 20
    assert written["thresholds"] == {"overlap_de_genes": 0.8}
    assert written["expected_outputs"][0]["path"] == "results/de.tsv"
    assert written["resources"] == {"cpus": 4, "memory_gb": 16}
    assert written["status"] == "approved"
    # The promoted code lands next to the manifest; the header names it.
    assert "main.nf" in path.read_text(encoding="utf-8")
    assert (path.parent / "main.nf").read_text(encoding="utf-8") == SCRIPT_BODY


def test_the_approval_reports_the_script_it_wrote(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = _propose(store, algorithm, roots, **FULL_SPEC)

    result = approve_proposal(
        store,
        str(proposal["proposal_id"]),
        skills_root=roots[0],
        registry_root=roots[1],
        artifact_roots=_artifact_roots(roots),
    )

    assert result["script_path"] == str(Path(result["target_path"]).parent / "main.nf")
    chain = result["provenance"]
    assert chain["script"] == "main.nf"
    assert chain["script_sha256"] == SHA


def test_proposals_are_listed_for_the_approval_queue(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    """The session panel reads the queue; an approved proposal leaves it."""
    proposal = _propose(store, algorithm, roots, **FULL_SPEC)

    pending = list_proposals(store, session_id="s1", status="pending")

    assert [row.id for row in pending] == [proposal["proposal_id"]]
    assert pending[0].as_dict()["name"] == "maize-drought-score"
    assert pending[0].as_dict()["target"] == "pipeline"

    _approve(store, proposal, roots)
    assert list_proposals(store, session_id="s1", status="pending") == []


def test_a_missing_artifact_refuses_the_proposal(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    """A promotion whose code cannot be read is never put in front of a human."""
    (roots[1].parent / "workspace" / ARTIFACT).unlink()

    with pytest.raises(PromoteError):
        _propose(store, algorithm, roots, **FULL_SPEC)

    assert _promotion_rows(store) == 0


def test_code_changed_after_the_proposal_refuses_the_approval(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    """The human approves the reviewed bytes, never a file edited afterwards."""
    proposal = _propose(store, algorithm, roots, **FULL_SPEC)
    (roots[1].parent / "workspace" / ARTIFACT).write_text("changed\n", encoding="utf-8")

    with pytest.raises(PromoteError):
        _approve(store, proposal, roots)

    assert not (roots[1] / "maize-drought-score").exists()
    stored = get_proposal(store, str(proposal["proposal_id"]))
    assert stored is not None and stored.status == "pending"


def test_the_script_must_be_a_relative_nextflow_or_python_file(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    for script in ("/abs/main.nf", "../main.nf", "sub/../../main.nf", "main.sh", "main"):
        with pytest.raises(PromoteError):
            _propose(store, algorithm, roots, script=script)
    assert _promotion_rows(store) == 0
    assert not (roots[1] / "maize-drought-score").exists()


# --- an incomplete specification stays an honest draft ----------------------------


def test_an_incomplete_specification_stays_a_draft_with_a_warning(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = _propose(store, algorithm, roots, parameters=FULL_SPEC["parameters"])

    warnings = proposal["warnings"]
    assert isinstance(warnings, list) and warnings
    assert any("expected_outputs" in warning for warning in warnings)
    manifest = proposal["manifest"]
    assert isinstance(manifest, dict)
    assert manifest["status"] == "draft"

    path = _approve(store, proposal, roots)
    spec = load_pipeline(path)
    assert spec.status == "draft"
    assert spec.runnable is False
    assert spec.expected_outputs == []
    assert RegistryIndex(roots[1]).errors() == []


def test_the_old_call_without_the_specification_still_proposes_a_draft(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = create_proposal(
        store,
        algorithm_id=algorithm,
        target="pipeline",
        session_id="s1",
        skills_root=roots[0],
        registry_root=roots[1],
        **PIPELINE_IDENTITY,
    )

    assert proposal["status"] == "pending"
    assert proposal["pipeline"] == PIPELINE_IDENTITY  # unchanged shape
    assert proposal["warnings"]
    path = _approve(store, proposal, roots)
    spec = load_pipeline(path)
    assert spec.status == "draft"
    assert spec.runnable is False
    assert spec.parameters == []
    assert spec.thresholds == {}


def test_an_empty_expected_outputs_list_is_not_runnable(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = _propose(store, algorithm, roots, expected_outputs=[])

    assert proposal["manifest"]["status"] == "draft"
    assert any("expected_outputs" in warning for warning in proposal["warnings"])


# --- a manifest the registry cannot use is refused before the proposal ------------


@pytest.mark.parametrize(
    "override",
    [
        {
            "expected_outputs": [
                {"name": "de_table", "path": "results/de.tsv", "format": "tsv", "kind": "banana"}
            ]
        },
        {"expected_outputs": [{"name": "de_table", "format": "tsv"}]},
        {"parameters": [{"name": "min_quality", "type": "banana"}]},
        {"parameters": [{"name": "outdir", "type": "str"}]},
        {"thresholds": {"overlap_de_genes": 0.8, "overlap_de_genee": 0.7}},
        {"resources": {"cpus": 0, "memory_gb": 16}},
        {"resources": {"cpus": 4}},
        {"organism_scope": "Zea_mays"},
    ],
)
def test_an_invalid_specification_is_refused_before_anything_is_written(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path], override: dict[str, object]
) -> None:
    fields = {**FULL_SPEC, **override}

    with pytest.raises(PromoteError):
        _propose(store, algorithm, roots, **fields)

    assert _promotion_rows(store) == 0
    assert not (roots[1] / "maize-drought-score").exists()


def test_a_valid_identity_without_the_specification_is_still_validated(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    """The draft path keeps the v0 validation of the registry identity."""
    for identity in (
        {"analysis_type": "", "nextflow": "", "revision": ""},
        {"analysis_type": "TODO"},
        {"revision": "latest"},
    ):
        with pytest.raises(PromoteError):
            create_proposal(
                store,
                algorithm_id=algorithm,
                target="pipeline",
                session_id="s1",
                skills_root=roots[0],
                registry_root=roots[1],
                **{**PIPELINE_IDENTITY, **identity},
            )
    assert _promotion_rows(store) == 0


# --- the tool ----------------------------------------------------------------------


def _tool(store: SessionStore, roots: tuple[Path, Path]) -> ToolRegistry:
    """The promote tool bound to the tmp roots."""
    registry = ToolRegistry()
    PromoteTools(
        store=store,
        session_id="s1",
        skills_root=roots[0],
        registry_root=roots[1],
        artifact_roots=_artifact_roots(roots),
    ).register(registry)
    return registry


def test_the_tool_forwards_the_full_specification(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    result = ToolDispatcher().run(
        _tool(store, roots).get("promote"),
        {"algorithm_id": algorithm, "target": "pipeline", **PIPELINE_IDENTITY, **FULL_SPEC},
    )

    assert result.ok is True, result.error
    proposal = result.data["proposal"]
    assert proposal["warnings"] == []
    manifest = proposal["manifest"]
    assert manifest["status"] == "approved"
    assert manifest["parameters"][0]["name"] == "min_quality"
    assert manifest["expected_outputs"][0]["path"] == "results/de.tsv"
    assert result.data["approval_required"] is True
    assert not (roots[1] / "maize-drought-score").exists()


def test_the_tool_answers_an_invalid_specification_with_a_result(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    result = ToolDispatcher().run(
        _tool(store, roots).get("promote"),
        {
            "algorithm_id": algorithm,
            "target": "pipeline",
            **PIPELINE_IDENTITY,
            "expected_outputs": [{"name": "de_table", "path": "results/de.tsv"}],
        },
    )

    assert result.ok is False
    assert result.error_code == PROMOTION_REFUSED
    assert _promotion_rows(store) == 0


def test_the_tool_description_explains_what_makes_a_pipeline_runnable(
    store: SessionStore, roots: tuple[Path, Path]
) -> None:
    description = _tool(store, roots).get("promote").description

    for field in ("parameters", "expected_outputs", "thresholds", "resources"):
        assert field in description
    assert "runnable" in description


def test_the_proposal_payload_keeps_the_old_keys(
    store: SessionStore, algorithm: str, roots: tuple[Path, Path]
) -> None:
    proposal = _propose(store, algorithm, roots, **FULL_SPEC)

    for key in (
        "proposal_id",
        "algorithm_id",
        "target",
        "status",
        "name",
        "description",
        "target_path",
        "sha256",
        "artifact_path",
        "session_id",
        "created_at",
        "approval_endpoint",
        "pipeline",
    ):
        assert key in proposal
    stored = get_proposal(store, str(proposal["proposal_id"]))
    assert stored is not None
    assert json.loads(json.dumps(stored.payload))["manifest"]["status"] == "approved"
