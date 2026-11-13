"""Curated registry: selector visibility and on-demand nf-core pipeline drafts."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from langchain_core.messages import AIMessage

from loom.core.config import LoomConfig
from loom.registry.catalog import get_catalog_entry, normalize_pipeline_name, search_catalog
from loom.registry.enums import AnalysisType
from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec, load_pipeline
from loom.registry.on_demand import approve_pipeline, promote_pipeline, request_pipeline
from loom.server.runner_service import SessionRunnerService
from loom.store import SessionStore
from tests.conftest import FakeLLM

MANIFEST = """\
schema_version: 1
name: {name}
version: 1.0.0
description: {description}
analysis_type: {analysis_type}
organism_scope: {organism_scope}
input_types: [fastq]
reference_required: false
tier: {tier}
status: {status}
nextflow:
  pipeline: nf-core/{nf}
  revision: "1.0.0"
parameters: []
thresholds: {{}}
expected_outputs:
  - name: out
    path: results/out.json
    format: json
"""


def write_manifest(
    root: Path,
    name: str,
    *,
    analysis_type: str = "qc_assessment",
    nf: str = "fetchngs",
    tier: str = "core",
    status: str = "approved",
    organism_scope: str = "[]",
) -> Path:
    directory = root / name
    directory.mkdir(parents=True)
    path = directory / "pipeline.yaml"
    path.write_text(
        MANIFEST.format(
            name=name,
            description=f"{name} test pipeline",
            analysis_type=analysis_type,
            nf=nf,
            tier=tier,
            status=status,
            organism_scope=organism_scope,
        ),
        encoding="utf-8",
    )
    return path


def test_selector_sees_only_approved_core_pipelines(tmp_path: Path) -> None:
    write_manifest(tmp_path, "core-approved")
    write_manifest(tmp_path, "optional-approved", tier="optional")
    write_manifest(tmp_path, "optional-draft", tier="optional", status="draft")

    index = RegistryIndex(tmp_path)

    assert [entry.name for entry in index.entries()] == ["core-approved"]
    assert [entry.name for entry in index.all_entries()] == [
        "core-approved",
        "optional-approved",
        "optional-draft",
    ]
    assert index.get("optional-draft").selector_visible is False


def test_draft_is_not_runnable_but_optional_approved_is(tmp_path: Path) -> None:
    write_manifest(tmp_path, "optional-approved", tier="optional")
    write_manifest(tmp_path, "optional-draft", tier="optional", status="draft")
    index = RegistryIndex(tmp_path)

    assert index.require_runnable("optional-approved").name == "optional-approved"
    with pytest.raises(ValueError, match="draft"):
        index.require_runnable("optional-draft")


def test_normalize_pipeline_name_accepts_nfcore_prefix_and_bare_slug() -> None:
    assert normalize_pipeline_name("nf-core/rnaseq") == "rnaseq"
    assert normalize_pipeline_name("rnaseq") == "rnaseq"
    with pytest.raises(ValueError):
        normalize_pipeline_name("nf-core/../evil")
    with pytest.raises(ValueError):
        normalize_pipeline_name("other/rnaseq")


def test_catalog_search_returns_known_pipelines_and_marks_installable_metadata() -> None:
    matches = search_catalog("sarek")
    assert [entry.slug for entry in matches] == ["sarek"]
    entry = get_catalog_entry("rnaseq")
    assert entry is not None
    assert entry.analysis_type is AnalysisType.RNASEQ_DE
    assert entry.reference_required is True


def test_request_pipeline_creates_an_optional_draft_not_visible_to_selector(
    tmp_path: Path,
) -> None:
    result = request_pipeline(tmp_path, "nf-core/rnaseq", requested_by="tester")

    spec = load_pipeline(result.path)
    assert spec.name == "rnaseq"
    assert spec.tier == "optional"
    assert spec.status == "draft"
    assert spec.nextflow.pipeline == "nf-core/rnaseq"
    assert spec.nextflow.revision
    assert spec.analysis_type is AnalysisType.RNASEQ_DE
    assert result.checks["catalog"] == "found"
    assert result.checks["revision"] == "pinned"
    assert result.checks["containers"] == "nf-core-managed"
    assert result.warnings

    index = RegistryIndex(tmp_path)
    assert index.entries() == []
    with pytest.raises(ValueError, match="draft"):
        index.require_runnable("rnaseq")


def test_request_pipeline_requires_a_pinned_revision(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="revision is required"):
        request_pipeline(tmp_path, "nf-core/not-in-the-local-index")


@pytest.mark.parametrize(
    "revision",
    ["latest", "master", "main", "dev", "develop", "head", "TAG", "feature-branch", "v2.0"],
)
def test_request_pipeline_rejects_a_floating_revision(tmp_path: Path, revision: str) -> None:
    with pytest.raises(ValueError, match="pinned"):
        request_pipeline(tmp_path, "nf-core/rnaseq", revision=revision)


@pytest.mark.parametrize("revision", ["2.0.0", "v2.0.0", "abc1234"])
def test_request_pipeline_accepts_a_release_tag_or_commit_sha(
    tmp_path: Path, revision: str
) -> None:
    result = request_pipeline(tmp_path, "nf-core/rnaseq", revision=revision)
    assert load_pipeline(result.path).nextflow.revision == revision


def test_request_pipeline_can_create_an_unverified_draft_with_explicit_metadata(
    tmp_path: Path,
) -> None:
    result = request_pipeline(
        tmp_path,
        "nf-core/novel-assay",
        revision="1.2.3",
        analysis_type=AnalysisType.QC_ASSESSMENT,
    )

    assert result.checks["catalog"] == "not_found"
    assert any("каталог" in warning.lower() for warning in result.warnings)
    assert load_pipeline(result.path).status == "draft"


def test_request_pipeline_refuses_duplicates_and_path_traversal(tmp_path: Path) -> None:
    write_manifest(tmp_path, "rnaseq")
    with pytest.raises(FileExistsError):
        request_pipeline(tmp_path, "nf-core/rnaseq")
    with pytest.raises(ValueError):
        request_pipeline(tmp_path, "../escape")


def test_request_pipeline_refuses_a_second_alias_of_the_same_upstream(tmp_path: Path) -> None:
    write_manifest(tmp_path, "rnaseq-de-rice", analysis_type="rnaseq_de", nf="rnaseq")
    with pytest.raises(FileExistsError, match="already represented"):
        request_pipeline(tmp_path, "nf-core/rnaseq")


def test_request_pipeline_allows_a_disjoint_organism_variant(tmp_path: Path) -> None:
    write_manifest(
        tmp_path,
        "rnaseq-de-rice",
        analysis_type="rnaseq_de",
        nf="rnaseq",
        organism_scope="[Oryza_sativa]",
    )

    result = request_pipeline(tmp_path, "nf-core/rnaseq", organism_scope=["Triticum_aestivum"])

    spec = load_pipeline(result.path)
    assert spec.name == "rnaseq"
    assert spec.organism_scope == ["Triticum_aestivum"]
    assert spec.status == "draft"


def test_request_pipeline_refuses_an_overlapping_organism_variant(
    tmp_path: Path,
) -> None:
    write_manifest(
        tmp_path,
        "rnaseq-de-rice",
        analysis_type="rnaseq_de",
        nf="rnaseq",
        organism_scope="[Oryza_sativa]",
    )

    with pytest.raises(FileExistsError, match="already covers"):
        request_pipeline(tmp_path, "nf-core/rnaseq", organism_scope=["Oryza_sativa"])


def test_approve_makes_the_pipeline_explicitly_runnable_but_still_not_selectable(
    tmp_path: Path,
) -> None:
    request_pipeline(tmp_path, "nf-core/rnaseq")

    spec = approve_pipeline(tmp_path, "rnaseq", actor="tester")

    assert spec.status == "approved"
    assert spec.tier == "optional"
    index = RegistryIndex(tmp_path)
    assert index.entries() == []
    assert index.require_runnable("rnaseq").name == "rnaseq"


def test_approve_revalidates_expert_edits_and_leaves_a_bad_draft_in_place(
    tmp_path: Path,
) -> None:
    result = request_pipeline(tmp_path, "nf-core/rnaseq")
    payload = yaml.safe_load(result.path.read_text(encoding="utf-8"))
    payload["thresholds"] = {"not_a_metric": 0.9}
    result.path.write_text(yaml.safe_dump(payload), encoding="utf-8")

    with pytest.raises(ValueError):
        approve_pipeline(tmp_path, "rnaseq")
    assert yaml.safe_load(result.path.read_text(encoding="utf-8"))["status"] == "draft"


def test_explicit_run_refuses_a_draft_at_the_runner_boundary(tmp_path: Path) -> None:
    request_pipeline(tmp_path, "nf-core/rnaseq")
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        registry_path=str(tmp_path),
        explore_requires_pipeline_approval=False,
    )
    store = SessionStore(config.db_path)
    try:
        service = SessionRunnerService(
            store,
            config,
            llm=FakeLLM([AIMessage(content="unused")]),
        )
        analysis = AnalysisSpec(schema_version=1, pipeline="rnaseq", session="draft", inputs={})
        with pytest.raises(ValueError, match="draft"):
            service._load_context("draft-session", analysis)
    finally:
        store.close()


def test_runner_reloads_the_registry_on_each_context_load(tmp_path: Path) -> None:
    """A promoted pipeline is visible to a later session without a restart."""
    request_pipeline(tmp_path, "nf-core/fastqc")
    approve_pipeline(tmp_path, "fastqc")
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        registry_path=str(tmp_path),
        explore_requires_pipeline_approval=False,
    )
    store = SessionStore(config.db_path)
    try:
        service = SessionRunnerService(
            store,
            config,
            llm=FakeLLM([AIMessage(content="unused")]),
        )
        analysis = AnalysisSpec(schema_version=1, pipeline="fastqc", session="reload", inputs={})

        _, before, _, _ = service._load_context("reload-session", analysis)
        assert before is not None and before.selector_visible is False

        promote_pipeline(tmp_path, "fastqc", acknowledge_unverified=True)

        _, after, _, registry = service._load_context("reload-session", analysis)
        assert after is not None and after.selector_visible is True
        assert registry.get("fastqc").tier == "core"
    finally:
        store.close()


def test_promote_is_the_only_step_that_puts_a_pipeline_in_front_of_the_selector(
    tmp_path: Path,
) -> None:
    request_pipeline(tmp_path, "nf-core/rnaseq")
    with pytest.raises(ValueError, match="approved"):
        promote_pipeline(tmp_path, "rnaseq")

    approve_pipeline(tmp_path, "rnaseq")
    with pytest.raises(ValueError, match="not production-ready"):
        promote_pipeline(tmp_path, "rnaseq")
    spec = promote_pipeline(tmp_path, "rnaseq", acknowledge_unverified=True)

    assert spec.tier == "core"
    assert RegistryIndex(tmp_path).entries()[0].name == "rnaseq"
