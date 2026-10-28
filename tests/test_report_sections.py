"""Tests for the five deterministic explore report sections (docs/pilot.md D8)."""

from __future__ import annotations

import pytest

from loom.explore.models import (
    ChainSpec,
    ChainStep,
    CheckStatus,
    DataKind,
    DataProfile,
    Decision,
    DecisionAction,
    Evidence,
    OrganismMatch,
    ReadLayout,
    ReferenceChoice,
    ReferenceTier,
    Verification,
    VerificationCheck,
    VerificationStatus,
)
from loom.provenance.report_sections import render_explore_report


def _profile() -> DataProfile:
    return DataProfile(
        data_dir="/data/ecoli_2024",
        kind=DataKind.WGS,
        layout=ReadLayout.PAIRED,
        read_length=150,
        n_samples=12,
        samples=["S1", "S2"],
        samplesheet="/data/ecoli_2024/samplesheet.csv",
        organism_matches=[
            OrganismMatch(
                organism="Escherichia coli",
                assembly="GCF_000005845.2",
                pack="ecoli_k12",
                confidence=0.93,
                margin=0.9,
                method="metadata_match",
            )
        ],
        evidence=[Evidence(source="samplesheet.csv", detail="sample column has 12 rows")],
    )


def test_report_has_all_five_sections_and_trust_label() -> None:
    text = render_explore_report(
        session_id="s1",
        profile=_profile(),
        decision=Decision(
            action=DecisionAction.AUTO,
            reasons=["all required checks passed", "reference origin curated"],
            reference_tier=ReferenceTier.CURATED,
            attestation_id="att-ecoli-001",
        ),
        reference=ReferenceChoice(
            tier=ReferenceTier.CURATED,
            organism="Escherichia coli",
            assembly="GCF_000005845.2",
            source="RefSeq",
            source_release="2024",
            sha256="a" * 64,
            verified=True,
        ),
        chain=ChainSpec(
            id="ecoli_wgs",
            data_kind=DataKind.WGS,
            steps=[
                ChainStep(id="assemble", pipeline="bacass"),
                ChainStep(id="screen", pipeline="funcscan", optional=True),
            ],
        ),
        verification=Verification(
            status=VerificationStatus.PASS,
            checks=[
                VerificationCheck(
                    check="genome_size",
                    status=CheckStatus.PASS,
                    value=4.62e6,
                    range=(4e6, 5.2e6),
                )
            ],
            not_checked=["busco"],
        ),
    )

    for heading in (
        "## What I understood about the data",
        "## Decision",
        "## Chain and reference",
        "## Self-check",
        "## Applicability limits",
    ):
        assert heading in text
    assert "execution completed · required checks passed" in text
    assert "gate: admission" in text
    assert "attestation: att-ecoli-001" in text
    assert "Escherichia coli" in text
    assert "4.62e+06" in text
    assert "busco" in text
    assert "bacass" in text and "funcscan (optional)" in text


def _verification(status: VerificationStatus) -> Verification:
    """A valid Verification: its status must agree with its checks."""
    check_status = {
        VerificationStatus.PASS: CheckStatus.PASS,
        VerificationStatus.WARN: CheckStatus.WARN,
        VerificationStatus.REVIEW: CheckStatus.FAIL,
    }[status]
    return Verification(
        status=status,
        checks=[VerificationCheck(check="genome_size", status=check_status)],
    )


@pytest.mark.parametrize(
    ("verification", "label"),
    [
        (None, "verification not run"),
        (_verification(VerificationStatus.PASS), "execution completed · required checks passed"),
        (_verification(VerificationStatus.WARN), "completed with caveats"),
        (_verification(VerificationStatus.REVIEW), "needs review"),
    ],
    ids=["none", "pass", "warn", "review"],
)
def test_trust_label_is_derived_from_verification(
    verification: Verification | None, label: str
) -> None:
    text = render_explore_report(
        session_id="s4",
        profile=_profile(),
        decision=Decision(action=DecisionAction.ASK, reasons=["decision needs a human"]),
        verification=verification,
    )

    assert f"- trust label: {label} · not a reproducibility verdict" in text
    assert "self-verified" not in text


def test_refusal_is_explicit_and_has_no_chain() -> None:
    text = render_explore_report(
        session_id="s2",
        profile=_profile(),
        decision=Decision(
            action=DecisionAction.REFUSE,
            reasons=["no public reference for this organism"],
            blocked_on="reference",
        ),
    )

    assert "action: refuse" in text
    assert "blocked on: reference" in text
    assert "No pipeline was run for this session." in text
    assert "chain: none" in text
    assert "Self-check" in text and "Not run." in text


def test_missing_verification_is_not_silently_passed() -> None:
    text = render_explore_report(
        session_id="s3",
        profile=_profile(),
        decision=Decision(action=DecisionAction.ASK, reasons=["decision needs a human"]),
    )

    assert "Not run." in text
    assert "passed" not in text.lower().split("self-check")[1].split("applicability")[0]
