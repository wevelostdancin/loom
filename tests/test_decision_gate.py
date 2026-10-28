"""Tests for the decision gate (docs/pilot.md, D6)."""

from __future__ import annotations

import pytest

from loom.decision.gate import GatePolicy, decide
from loom.explore.models import (
    ChainSpec,
    ChainStep,
    DataKind,
    DataProfile,
    DecisionAction,
    Evidence,
    OrganismMatch,
    PipelineValidation,
    ReadLayout,
    ReferenceChoice,
    ReferenceTier,
    ValidationStatus,
)

MATCH = OrganismMatch(
    organism="Escherichia coli",
    assembly="GCF_000005845.2",
    pack="ecoli_k12",
    confidence=0.93,
    margin=0.03,
    method="kmer",
)


def make_profile(**overrides: object) -> DataProfile:
    fields: dict[str, object] = {
        "data_dir": "/data/run",
        "kind": DataKind.WGS,
        "layout": ReadLayout.PAIRED,
        "n_samples": 2,
        "samples": ["S1_R1", "S1_R2"],
        "organism_matches": [MATCH],
        "evidence": [Evidence(source="files", detail="2 fastq.gz files")],
    }
    fields.update(overrides)
    return DataProfile(**fields)


def make_reference(
    tier: ReferenceTier = ReferenceTier.CURATED, *, verified: bool = True
) -> ReferenceChoice:
    return ReferenceChoice(
        tier=tier,
        organism="Escherichia coli",
        assembly="GCF_000005845.2",
        source="RefSeq",
        source_release="2024-01",
        sha256="a" * 64 if verified else None,
        verified=verified,
    )


def make_chain() -> ChainSpec:
    return ChainSpec(
        id="ecoli_wgs",
        data_kind=DataKind.WGS,
        organism_scope=["Escherichia coli"],
        steps=[ChainStep(id="assemble", pipeline="bacass")],
    )


def make_validation(
    status: ValidationStatus = ValidationStatus.VALIDATED,
) -> PipelineValidation:
    return PipelineValidation(
        pipeline="bacass",
        organism_pack="ecoli_k12",
        data_kind=DataKind.WGS,
        status=status,
        evidence_session_id="session-1",
    )


def decide_with(**overrides: object):
    kwargs: dict[str, object] = {
        "profile": make_profile(),
        "reference": make_reference(),
        "chain": make_chain(),
        "validation": make_validation(),
        "qc_passed": True,
    }
    kwargs.update(overrides)
    return decide(**kwargs)  # type: ignore[arg-type]


def joined(decision) -> str:
    """Reasons and risks lowercased into one string for substring assertions."""
    return " | ".join([*decision.reasons, *decision.risks]).lower()


def test_policy_defaults() -> None:
    policy = GatePolicy()
    assert policy.min_confidence == 0.8
    assert policy.allow_tofu is False
    assert policy.require_validated_combo is True


def test_auto_when_every_check_passes() -> None:
    decision = decide_with()

    assert decision.action is DecisionAction.AUTO
    assert decision.confidence == pytest.approx(0.93)
    assert decision.reference_tier is ReferenceTier.CURATED
    assert decision.blocked_on is None
    assert decision.policy == "explore-v1"
    assert decision.risks == []
    assert "organism match" in joined(decision)
    assert "reference tier curated" in joined(decision)
    assert "combo validated" in joined(decision)
    assert "chain ecoli_wgs" in joined(decision)
    assert "qc passed" in joined(decision)
    assert "profile complete" in joined(decision)


def test_auto_accepts_a_verified_user_reference() -> None:
    reference = make_reference(ReferenceTier.USER_PROVIDED, verified=True)
    decision = decide_with(reference=reference)

    assert decision.action is DecisionAction.AUTO
    assert decision.reference_tier is ReferenceTier.USER_PROVIDED
    assert "user_provided" in joined(decision)


def test_unverified_user_reference_asks_and_is_never_auto() -> None:
    reference = make_reference(ReferenceTier.USER_PROVIDED, verified=False)
    decision = decide_with(reference=reference)

    assert decision.action is DecisionAction.ASK
    assert decision.reference_tier is ReferenceTier.USER_PROVIDED
    assert "unverified reference" in decision.risks
    assert "not been verified" in joined(decision)


def test_auto_with_qc_not_run_but_not_failed() -> None:
    decision = decide_with(qc_passed=None)
    assert decision.action is DecisionAction.AUTO


@pytest.mark.parametrize("confidence", [0.0, 0.5, 0.79])
def test_low_confidence_asks(confidence: float) -> None:
    match = MATCH.model_copy(update={"confidence": confidence})
    decision = decide_with(profile=make_profile(organism_matches=[match]))

    assert decision.action is DecisionAction.ASK
    assert decision.confidence == pytest.approx(confidence)
    assert "threshold" in joined(decision)


def test_no_organism_match_has_zero_confidence_and_asks() -> None:
    decision = decide_with(profile=make_profile(organism_matches=[]))

    assert decision.action is DecisionAction.ASK
    assert decision.confidence == 0.0
    assert "no organism match" in joined(decision)


@pytest.mark.parametrize("kind", [DataKind.UNKNOWN])
def test_unknown_kind_asks(kind: DataKind) -> None:
    decision = decide_with(profile=make_profile(kind=kind))
    assert decision.action is DecisionAction.ASK
    assert "data kind is unknown" in joined(decision)


@pytest.mark.parametrize("layout", [ReadLayout.UNKNOWN, ReadLayout.MIXED])
def test_unknown_or_mixed_layout_asks(layout: ReadLayout) -> None:
    decision = decide_with(profile=make_profile(layout=layout))
    assert decision.action is DecisionAction.ASK
    assert f"read layout is {layout.value}" in joined(decision)


@pytest.mark.parametrize("blocker", ["no_samplesheet", "unknown_kind"])
def test_profile_blockers_ask(blocker: str) -> None:
    decision = decide_with(profile=make_profile(blockers=[blocker]))
    assert decision.action is DecisionAction.ASK
    assert blocker in joined(decision)


def test_missing_chain_asks() -> None:
    decision = decide_with(chain=None)
    assert decision.action is DecisionAction.ASK
    assert "no chain" in joined(decision)


def test_missing_validation_asks_when_required() -> None:
    decision = decide_with(validation=None)
    assert decision.action is DecisionAction.ASK
    assert "not been validated" in joined(decision)


def test_experimental_combo_asks() -> None:
    decision = decide_with(validation=make_validation(ValidationStatus.EXPERIMENTAL))
    assert decision.action is DecisionAction.ASK
    assert "experimental" in joined(decision)


def test_policy_can_relax_validation_requirement() -> None:
    policy = GatePolicy(require_validated_combo=False)
    decision = decide_with(validation=make_validation(ValidationStatus.EXPERIMENTAL), policy=policy)
    assert decision.action is DecisionAction.AUTO
    assert "allowed by policy" in joined(decision)


def test_policy_can_accept_missing_validation() -> None:
    decision = decide_with(validation=None, policy=GatePolicy(require_validated_combo=False))
    assert decision.action is DecisionAction.AUTO


def test_failed_qc_asks() -> None:
    decision = decide_with(qc_passed=False)
    assert decision.action is DecisionAction.ASK
    assert "qc failed" in joined(decision)


def test_relative_genus_reference_asks() -> None:
    reference = make_reference(ReferenceTier.RELATIVE_GENUS, verified=False)
    decision = decide_with(reference=reference)

    assert decision.action is DecisionAction.ASK
    assert "relative reference" in decision.risks
    assert "relative reference" in joined(decision)


def test_relative_genus_is_never_auto_even_with_a_permissive_policy() -> None:
    reference = make_reference(ReferenceTier.RELATIVE_GENUS, verified=False)
    policy = GatePolicy(min_confidence=0.0, allow_tofu=True)
    decision = decide_with(reference=reference, policy=policy)

    assert decision.action is DecisionAction.ASK


def test_tofu_reference_asks_when_policy_forbids_it() -> None:
    reference = make_reference(ReferenceTier.TOFU, verified=False)
    decision = decide_with(reference=reference)

    assert decision.action is DecisionAction.ASK
    assert "unverified reference" in decision.risks
    assert "disabled by policy" in joined(decision)


def test_tofu_reference_still_asks_when_policy_allows_it() -> None:
    reference = make_reference(ReferenceTier.TOFU, verified=False)
    decision = decide_with(reference=reference, policy=GatePolicy(allow_tofu=True))

    assert decision.action is DecisionAction.ASK
    assert "unverified reference" in decision.risks
    assert "explicit approval" in joined(decision)


def test_refuses_without_fastq() -> None:
    decision = decide_with(profile=make_profile(blockers=["no_fastq"]))

    assert decision.action is DecisionAction.REFUSE
    assert decision.blocked_on == "data"
    assert "fastq" in joined(decision)
    assert decision.reference_tier is None


def test_refuses_without_a_reference() -> None:
    decision = decide_with(reference=None)

    assert decision.action is DecisionAction.REFUSE
    assert decision.blocked_on == "reference"
    assert decision.reference_tier is None
    assert decision.confidence == pytest.approx(0.93)
    assert "no acceptable reference" in joined(decision)


def test_data_refusal_wins_over_a_missing_reference() -> None:
    decision = decide_with(profile=make_profile(blockers=["no_fastq"]), reference=None)

    assert decision.action is DecisionAction.REFUSE
    assert decision.blocked_on == "data"
    assert "no acceptable reference" in joined(decision)


def test_refusal_keeps_match_evidence_and_no_risks() -> None:
    decision = decide_with(profile=make_profile(blockers=["no_fastq"]), reference=None)

    assert "organism match" in joined(decision)
    assert decision.risks == []
    assert "no organism match" not in joined(decision)


def test_ask_lists_both_positives_and_blockers() -> None:
    decision = decide_with(profile=make_profile(layout=ReadLayout.UNKNOWN), chain=None)

    assert decision.action is DecisionAction.ASK
    assert any("organism match" in reason for reason in decision.reasons)
    assert any("read layout" in reason for reason in decision.reasons)
    assert any("no chain" in reason for reason in decision.reasons)


def test_policy_threshold_is_respected() -> None:
    match = MATCH.model_copy(update={"confidence": 0.6})
    profile = make_profile(organism_matches=[match])

    assert decide_with(profile=profile).action is DecisionAction.ASK
    relaxed = GatePolicy(min_confidence=0.6)
    assert decide_with(profile=profile, policy=relaxed).action is DecisionAction.AUTO


def test_confidence_comes_from_the_top_match_not_the_first() -> None:
    weak = MATCH.model_copy(update={"organism": "Shigella", "confidence": 0.4, "margin": 0.01})
    profile = make_profile(organism_matches=[weak, MATCH])
    decision = decide_with(profile=profile)

    assert decision.confidence == pytest.approx(0.93)
    assert decision.action is DecisionAction.AUTO
