"""Tests for the pilot manifests, the E. coli pack and the chain definition."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from loom.chains.loader import load_chain
from loom.chains.pack import load_pack
from loom.registry.enums import AnalysisType
from loom.registry.index import RegistryIndex
from loom.registry.loader import PipelineSpec

REPO = Path(__file__).resolve().parents[1]
PILOT_PIPELINES = ("bacass", "funcscan", "mlst")


@pytest.mark.parametrize("name", PILOT_PIPELINES)
def test_pilot_manifests_are_valid_drafts(name: str) -> None:
    payload = yaml.safe_load((REPO / "pipelines" / name / "pipeline.yaml").read_text("utf-8"))
    spec = PipelineSpec.model_validate(payload)

    assert spec.name == name
    assert spec.tier == "optional"
    assert spec.status == "draft"
    assert spec.selector_visible is False
    assert spec.runnable is False
    assert spec.expected_outputs


def test_pilot_analysis_types_are_real_enum_values() -> None:
    assert AnalysisType.GENOME_ASSEMBLY.value == "genome_assembly"
    assert AnalysisType.FUNCTIONAL_SCREENING.value == "functional_screening"
    assert AnalysisType.TYPING.value == "typing"


def test_registry_index_sees_the_drafts_but_the_selector_does_not() -> None:
    index = RegistryIndex(str(REPO / "pipelines"))

    for name in PILOT_PIPELINES:
        assert index.get(name).status == "draft"

    visible = {entry.name for entry in index.entries()}
    assert not (set(PILOT_PIPELINES) & visible)
    with pytest.raises(ValueError, match="draft"):
        index.require_runnable("bacass")


def test_ecoli_pack_is_pinned_with_real_hashes() -> None:
    pack = load_pack(REPO / "references" / "packs" / "ecoli_k12" / "pack.yaml")

    assert pack.id == "ecoli_k12"
    assert pack.organism == "Escherichia coli"
    assert pack.assembly == "GCF_000005845.2"
    assert pack.pinned is True
    assert set(pack.urls) == {"fasta", "annotation"}
    assert pack.params == {"fasta": "genome.fa", "gtf": "annotation.gff"}
    assert pack.ranges["genome_size"] == (4_000_000, 5_200_000)
    for digest in pack.sha256.values():
        assert len(digest) == 64


def test_pack_rejects_a_bad_hash(tmp_path) -> None:
    payload = yaml.safe_load(
        (REPO / "references" / "packs" / "ecoli_k12" / "pack.yaml").read_text("utf-8")
    )
    payload["sha256"]["fasta"] = "PLACEHOLDER"
    path = tmp_path / "pack.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="sha256"):
        load_pack(path)


def test_ecoli_chain_matches_the_pilot_definition() -> None:
    chain = load_chain(REPO / "pipelines" / "chains" / "ecoli_wgs.yaml")

    assert chain.id == "ecoli_wgs"
    assert chain.data_kind.value == "wgs"
    assert [step.pipeline for step in chain.steps] == ["bacass", "mlst", "funcscan"]
    assert chain.steps[1].inputs["assembly"] == "$steps.assemble.assembly"
    assert chain.steps[2].optional is True
