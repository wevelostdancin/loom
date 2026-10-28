"""Tests for the shared explore models (docs/pilot.md contract)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from loom.explore.models import (
    ChainSpec,
    ChainStep,
    CheckStatus,
    DataKind,
    Decision,
    DecisionAction,
    ReferenceChoice,
    ReferenceTier,
    Verification,
    VerificationCheck,
    VerificationStatus,
    derive_verification_status,
)


def test_refused_decision_must_name_the_blocker() -> None:
    with pytest.raises(ValidationError):
        Decision(action=DecisionAction.REFUSE, reasons=["no reference"])


def test_refused_decision_keeps_the_reason() -> None:
    decision = Decision(
        action=DecisionAction.REFUSE,
        reasons=["organism outside the panel"],
        blocked_on="reference",
    )
    assert decision.blocked_on == "reference"


def test_decisions_carry_no_numeric_confidence() -> None:
    """Uncalibrated confidence is not evidence (docs/pilot.md D2, §6.6)."""
    with pytest.raises(ValidationError):
        Decision(action=DecisionAction.AUTO, reasons=["ok"], confidence=0.9)  # type: ignore[call-arg]


def test_verified_reference_requires_a_hash() -> None:
    with pytest.raises(ValidationError):
        ReferenceChoice(
            tier=ReferenceTier.CURATED,
            organism="Escherichia coli",
            assembly="GCF_000005845.2",
            source="RefSeq",
            source_release="2024",
            verified=True,
        )


def test_tofu_reference_may_be_unverified_without_a_hash() -> None:
    choice = ReferenceChoice(
        tier=ReferenceTier.TOFU,
        organism="Bacillus velezensis",
        assembly="GCF_000000000.1",
        source="NCBI",
        source_release="first fetch",
        verified=False,
    )
    assert choice.tier is ReferenceTier.TOFU


def test_verification_status_follows_the_worst_check() -> None:
    warn = VerificationCheck(check="n50", status=CheckStatus.WARN, value=15000)
    fail = VerificationCheck(check="genome_size", status=CheckStatus.FAIL, value=1.0)
    informational = VerificationCheck(
        check="reads", status=CheckStatus.PASS, value=10, informational=True
    )
    assert derive_verification_status([warn]) is VerificationStatus.WARN
    assert derive_verification_status([warn, informational]) is VerificationStatus.WARN
    assert derive_verification_status([warn, fail]) is VerificationStatus.REVIEW


def test_verification_with_no_asserting_checks_is_review_not_pass() -> None:
    checks = [VerificationCheck(check="busco", status=CheckStatus.NOT_RUN)]
    assert derive_verification_status(checks) is VerificationStatus.REVIEW


def test_verification_rejects_a_status_that_contradicts_its_checks() -> None:
    checks = [VerificationCheck(check="n50", status=CheckStatus.FAIL, value=1.0)]
    with pytest.raises(ValidationError):
        Verification(status=VerificationStatus.PASS, checks=checks)

    verification = Verification(status=VerificationStatus.REVIEW, checks=checks)
    assert verification.scope == "routine"


def test_chain_step_ids_must_be_unique() -> None:
    with pytest.raises(ValidationError):
        ChainSpec(
            id="ecoli_wgs",
            data_kind=DataKind.WGS,
            steps=[
                ChainStep(id="assemble", pipeline="bacass"),
                ChainStep(id="assemble", pipeline="funcscan"),
            ],
        )


def test_chain_roundtrip() -> None:
    spec = ChainSpec(
        id="ecoli_wgs",
        data_kind=DataKind.WGS,
        organism_scope=["Escherichia coli"],
        steps=[ChainStep(id="assemble", pipeline="bacass")],
    )
    assert ChainSpec.model_validate_json(spec.model_dump_json()) == spec
