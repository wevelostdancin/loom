"""Chain selection by profile (planned-execution design, S6b slice)."""

from __future__ import annotations

from pathlib import Path

from loom.chains.registry import load_chains, select_chain
from loom.explore.models import ChainSpec, ChainStep, DataKind, DataProfile, OrganismMatch


def chain(
    chain_id: str = "wgs", kind: DataKind = DataKind.WGS, scope: list[str] | None = None
) -> ChainSpec:
    return ChainSpec(
        id=chain_id,
        data_kind=kind,
        organism_scope=list(scope or []),
        steps=[ChainStep(id="a", pipeline="p")],
    )


def profile(kind: DataKind = DataKind.WGS, organisms: list[str] | None = None) -> DataProfile:
    return DataProfile(
        data_dir="/data",
        kind=kind,
        organism_matches=[
            OrganismMatch(
                organism=name,
                assembly="ASM1",
                pack="ecoli",
                confidence=0.9,
                margin=0.2,
                method="panel",
            )
            for name in (organisms or [])
        ],
    )


def test_load_chains_reads_the_registry_directory() -> None:
    repo = Path(__file__).resolve().parents[1]
    chains = load_chains(repo / "pipelines" / "chains")
    assert [item.id for item in chains] == ["ecoli_wgs", "synthetic_fastq"]


def test_the_synthetic_fastq_chain_chains_trim_into_qc() -> None:
    """Every step names a runnable pipeline, and QC consumes the trim output."""
    from loom.registry.index import RegistryIndex

    repo = Path(__file__).resolve().parents[1]
    index = RegistryIndex(repo / "pipelines")
    chains = {item.id: item for item in load_chains(repo / "pipelines" / "chains")}
    chain = chains["synthetic_fastq"]

    assert [step.id for step in chain.steps] == ["trim", "qc"]
    assert [step.pipeline for step in chain.steps] == ["fastq-trim-local", "fastq-qc-local"]
    for step in chain.steps:
        assert index.require_runnable(step.pipeline).name == step.pipeline
    assert chain.steps[1].inputs == {"fastq": "$steps.trim.trimmed"}
    outputs = {output.name for output in index.get("fastq-trim-local").expected_outputs}
    assert "trimmed" in outputs


def test_selects_the_chain_for_the_profile_kind() -> None:
    chains = [chain()]
    assert select_chain(profile(), chains) is chains[0]
    assert select_chain(profile(kind=DataKind.RNASEQ), chains) is None
    assert select_chain(profile(kind=DataKind.UNKNOWN), chains) is None


def test_organism_match_breaks_the_tie_between_candidates() -> None:
    ecoli = chain("ecoli", scope=["Escherichia coli"])
    subtilis = chain("subtilis", scope=["Bacillus subtilis"])

    assert select_chain(profile(organisms=["Bacillus subtilis"]), [ecoli, subtilis]) is subtilis
    # No organism evidence and two candidates: do not guess.
    assert select_chain(profile(), [ecoli, subtilis]) is None


def test_a_single_kind_match_wins_without_organism_evidence() -> None:
    only = chain(scope=["Escherichia coli"])
    assert select_chain(profile(), [only]) is only
