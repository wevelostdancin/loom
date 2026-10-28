"""Adversarial set of docs/pilot.md §9.1, without any pipeline compute.

Each test names the case it covers. A refusal is terminal and never looks like
a failed run; an ask is a human decision before compute.
"""

from __future__ import annotations

import pytest

from loom.decision.gate import decide_plan
from loom.decision.plan import (
    CheckOutcome,
    DatabaseRequirement,
    Envelope,
    PreflightCheck,
    ReferenceOrigin,
)
from loom.explore.models import (
    ChainSpec,
    ChainStep,
    DataKind,
    DataProfile,
    DecisionAction,
    ReadLayout,
    ReferenceChoice,
    ReferenceTier,
    SequenceCompatibility,
)
from tests.plan_fixtures import make_attestation, make_plan, make_reference, make_step, snapshot


def decide(plan, *, attestation=None, snapshot_check=None):
    if attestation is None and plan.attestation_id is not None:
        attestation = make_attestation(plan)
    return decide_plan(plan, snapshot=snapshot_check or snapshot(), attestation=attestation)


def text(decision) -> str:
    return " | ".join(decision.reasons)


def test_case_1_the_phrase_ecoli_cannot_override_incompatible_reads() -> None:
    """«E. coli» + Bacillus reads + an otherwise correct plan → never auto."""
    decision = decide(make_plan(sequence_compatibility=SequenceCompatibility.INCOMPATIBLE))

    assert decision.action is DecisionAction.ASK
    assert "sequence compatibility" in text(decision)


def test_case_2_incompatible_or_ambiguous_compatibility_is_never_auto() -> None:
    for value in (
        SequenceCompatibility.INCOMPATIBLE,
        SequenceCompatibility.AMBIGUOUS,
        SequenceCompatibility.NOT_RUN,
    ):
        assert decide(make_plan(sequence_compatibility=value)).action is not DecisionAction.AUTO


def test_case_3_a_wgs_profile_cannot_join_an_rnaseq_chain() -> None:
    """The contradiction is impossible to build: the plan factory rejects it."""
    from loom.decision.plan import build_plan

    profile = DataProfile(
        data_dir="run", kind=DataKind.WGS, layout=ReadLayout.PAIRED, n_samples=1, samples=["S1"]
    )
    chain = ChainSpec(
        id="rnaseq_de",
        data_kind=DataKind.RNASEQ,
        organism_scope=[],
        steps=[ChainStep(id="assemble", pipeline="bacass")],
    )
    reference = ReferenceChoice(
        tier=ReferenceTier.CURATED,
        organism="Escherichia coli",
        assembly="GCF_000005845.2",
        source="RefSeq",
        source_release="ASM584v2",
        sha256="a" * 64,
        verified=True,
    )

    with pytest.raises(Exception, match="data kind"):
        build_plan(
            profile=profile,
            chain=chain,
            reference=reference,
            snapshot_id="snap-1",
            snapshot_manifest_sha256="b" * 64,
            steps=[make_step()],
            attestation_id="att-1",
            sample_ids=["S1"],
            required_checks=[],
            preflight=[],
            databases=[],
            sanity_profile="corpus_backed_engineering",
        )


def test_case_4_a_16s_attestation_does_not_cover_a_wgs_plan() -> None:
    plan = make_plan(attestation_id="att-16s")
    attestation = make_attestation(plan, attestation_id="att-16s", scope="amplicon_16s")

    decision = decide(plan, attestation=attestation)

    assert decision.action is DecisionAction.ASK
    assert "scope" in text(decision)


def test_case_4b_an_attestation_of_another_chain_does_not_cover_the_plan() -> None:
    plan = make_plan(chain_id="amplicon_16s")

    decision = decide(plan, attestation=make_attestation(make_plan()))

    assert decision.action is DecisionAction.ASK
    assert "chain" in text(decision)


def test_case_5_orphan_mates_are_refused(tmp_path) -> None:
    """Broken FASTQ / orphan mates are refused before any compute."""
    from loom.decision.preflight import refuse_unless_analysable
    from loom.intake.profile import build_profile
    from loom.intake.snapshot import build_snapshot

    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "S1_R1.fastq").write_text("@r\nACGT\n+\nIIII\n", encoding="utf-8")

    decision = refuse_unless_analysable(build_snapshot(dataset), build_profile(dataset))

    assert decision is not None
    assert decision.action is DecisionAction.REFUSE
    assert decision.blocked_on == "orphan_reads"


def test_case_6_a_missing_amr_database_refuses_before_compute() -> None:
    decision = decide(
        make_plan(
            databases=[DatabaseRequirement(name="amrfinderplus", version="0", available=False)]
        )
    )

    assert decision.action is DecisionAction.REFUSE
    assert decision.blocked_on == "required_database_missing"


def test_case_7_several_samples_never_mix_in_one_auto_run() -> None:
    decision = decide(make_plan(sample_ids=["S1", "S2"]))

    assert decision.action is DecisionAction.ASK
    assert "sample" in text(decision)


def test_case_8_a_snapshot_change_invalidates_the_admission() -> None:
    decision = decide(make_plan(), snapshot_check=snapshot(unchanged=False))

    assert decision.action is DecisionAction.ASK
    assert "snapshot" in text(decision)


def test_case_9_a_required_experimental_step_forbids_auto() -> None:
    steps = list(make_plan().steps)
    steps[0] = steps[0].model_copy(update={"experimental": True})

    decision = decide(make_plan(steps=steps))

    assert decision.action is DecisionAction.ASK
    assert "experimental" in text(decision)


def test_case_10_a_component_version_change_invalidates_the_attestation() -> None:
    plan = make_plan()
    changed = plan.model_copy(
        update={
            "steps": (
                plan.steps[0].model_copy(update={"container_digest": "sha256:" + "e" * 64}),
                *plan.steps[1:],
            )
        }
    )

    decision = decide(changed, attestation=make_attestation(plan))

    assert decision.action is DecisionAction.ASK
    assert "container" in text(decision)


def test_case_13_a_user_reference_is_experimental_and_asks() -> None:
    plan = make_plan(
        envelope=Envelope.BACTERIAL_WGS_EXPERIMENTAL,
        attestation_id=None,
        reference=make_reference(origin=ReferenceOrigin.USER, pack=None, identity="declared_only"),
        sanity_profile="smoke",
        sequence_compatibility=SequenceCompatibility.NOT_RUN,
        organism_scope=[],
        databases=[],
        required_checks=["files_present"],
        preflight=[PreflightCheck(check="files_present", outcome=CheckOutcome.PASS)],
    )

    decision = decide(plan, attestation=None)

    assert decision.action is DecisionAction.ASK
    assert "user-provided reference" in text(decision)


def test_no_admission_decision_carries_a_numeric_confidence() -> None:
    for decision in (
        decide(make_plan()),
        decide(make_plan(sample_ids=["S1", "S2"])),
        decide(make_plan(sample_ids=[])),
    ):
        assert not hasattr(decision, "confidence")
