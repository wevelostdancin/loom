"""Admission gate on a single ExecutionPlan (docs/pilot.md D6, D7, B1)."""

from __future__ import annotations

import pytest
import yaml
from pydantic import ValidationError

from loom.decision.gate import GatePolicy, SnapshotCheck, decide_plan
from loom.decision.plan import (
    CheckOutcome,
    DatabaseRequirement,
    Envelope,
    ExecutionPlan,
    PreflightCheck,
    ReferenceOrigin,
    ReferenceRole,
)
from loom.decision.profiles import EnvelopeProfile, find_profile, load_profiles
from loom.explore.models import (
    DataKind,
    Decision,
    DecisionAction,
    ReferenceTier,
    SequenceCompatibility,
)
from tests.plan_fixtures import make_attestation, make_plan, make_reference, snapshot

_AUTO = object()


def decide(
    plan: ExecutionPlan | None = None,
    *,
    attestation: object = _AUTO,
    snapshot_check: SnapshotCheck | None = None,
    policy: GatePolicy | None = None,
) -> Decision:
    plan = plan or make_plan()
    if attestation is _AUTO:
        attestation = make_attestation(plan) if plan.attestation_id is not None else None
    return decide_plan(
        plan,
        snapshot=snapshot_check or snapshot(),
        attestation=attestation,  # type: ignore[arg-type]
        policy=policy,
    )


def text(decision: Decision) -> str:
    return " | ".join(decision.reasons)


def experimental_plan(**overrides: object) -> ExecutionPlan:
    fields: dict[str, object] = {
        "envelope": Envelope.BACTERIAL_WGS_EXPERIMENTAL,
        "attestation_id": None,
        "reference": make_reference(
            origin=ReferenceOrigin.USER,
            pack=None,
            identity="declared_only",
        ),
        "sanity_profile": "smoke",
        "sequence_compatibility": SequenceCompatibility.NOT_RUN,
        "organism_scope": [],
        "databases": [],
        "required_checks": ["files_present"],
        "preflight": [PreflightCheck(check="files_present", outcome=CheckOutcome.PASS)],
    }
    fields.update(overrides)
    return make_plan(**fields)


# --- validated envelopes beyond the built-in E. coli pack ---------------------


def _profile(**overrides: object):
    fields: dict[str, object] = {
        "organism": "Oryza_sativa",
        "assay": "wgs",
        "validated": True,
        "owner": "lab",
        "known_good_run": "run-1",
        "reference": "Oryza_sativa/IRGSP-1.0",
    }
    fields.update(overrides)
    return EnvelopeProfile(**fields)


def test_a_validated_profile_admits_another_organism() -> None:
    plan = experimental_plan(
        declared_organism="Oryza_sativa",
        reference=make_reference(
            origin=ReferenceOrigin.USER,
            pack=None,
            identity="declared_only",
            organism="Oryza_sativa",
            assembly="IRGSP-1.0",
        ),
    )

    decision = decide(plan, policy=GatePolicy(profiles=(_profile(),)))

    assert any("validated envelope profile" in reason for reason in decision.reasons)
    assert not any("experimental bacterial envelope" in reason for reason in decision.reasons)


def test_an_unvalidated_profile_changes_nothing() -> None:
    plan = experimental_plan(declared_organism="Oryza_sativa")

    decision = decide(plan, policy=GatePolicy(profiles=(_profile(validated=False),)))

    assert any("experimental bacterial envelope" in reason for reason in decision.reasons)


def test_a_profile_for_another_organism_changes_nothing() -> None:
    plan = experimental_plan(declared_organism="Solanum_lycopersicum")

    decision = decide(plan, policy=GatePolicy(profiles=(_profile(),)))

    assert any("experimental bacterial envelope" in reason for reason in decision.reasons)


def test_a_wgs_profile_does_not_admit_another_assay() -> None:
    """M1: a WGS profile must never admit an RNA-seq plan."""
    plan = experimental_plan(
        declared_organism="Oryza_sativa",
        data_kind=DataKind.RNASEQ,
        chain_data_kind=DataKind.RNASEQ,
    )

    decision = decide(plan, policy=GatePolicy(profiles=(_profile(),)))

    assert any("experimental bacterial envelope" in reason for reason in decision.reasons)
    assert not any("validated envelope profile" in reason for reason in decision.reasons)


def test_a_profile_for_another_reference_does_not_admit() -> None:
    """The profile's evidence is one assembly; another assembly must ask."""
    plan = experimental_plan(declared_organism="Oryza_sativa")

    decision = decide(
        plan,
        policy=GatePolicy(profiles=(_profile(reference="Oryza_sativa/OTHER-1.0"),)),
    )

    assert any("calibrated on" in reason for reason in decision.reasons)
    assert not any("validated envelope profile" in reason for reason in decision.reasons)


def test_a_validated_profile_needs_evidence() -> None:
    with pytest.raises(ValidationError, match="owner"):
        EnvelopeProfile(organism="Oryza_sativa", validated=True)


def test_duplicate_profiles_are_refused(tmp_path) -> None:
    path = tmp_path / "profiles.yaml"
    path.write_text(
        yaml.safe_dump(
            [
                {"organism": "Oryza_sativa", "validated": False},
                {"organism": "Oryza sativa", "validated": False},
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="duplicate envelope profile"):
        load_profiles(path)


def test_profiles_load_from_yaml(tmp_path) -> None:
    path = tmp_path / "profiles.yaml"
    path.write_text(
        yaml.safe_dump(
            [
                {
                    "organism": "Oryza_sativa",
                    "validated": True,
                    "owner": "lab",
                    "known_good_run": "run-1",
                    "reference": "Oryza_sativa/IRGSP-1.0",
                }
            ]
        ),
        encoding="utf-8",
    )

    profiles = load_profiles(path)

    profile = find_profile(profiles, "Oryza sativa")
    assert profile is not None and profile.validated


def test_a_missing_profiles_file_means_no_profiles(tmp_path) -> None:
    assert load_profiles(tmp_path / "missing.yaml") == ()


def test_the_clean_ecoli_plan_is_auto() -> None:
    decision = decide()

    assert decision.action is DecisionAction.AUTO
    assert decision.gate == "admission"
    assert decision.attestation_id == "att-ecoli-001"
    assert decision.snapshot_id == "snap-1"
    assert decision.declared_organism == "Escherichia coli"
    assert decision.sequence_compatibility is SequenceCompatibility.COMPATIBLE
    assert decision.reference_tier is ReferenceTier.CURATED
    assert not hasattr(decision, "confidence")


def test_the_decision_is_keyword_only_after_the_plan() -> None:
    with pytest.raises(TypeError):
        decide_plan(make_plan(), snapshot(), make_attestation(make_plan()))  # type: ignore[misc]


def test_the_four_object_gate_is_gone() -> None:
    import loom.decision.gate as gate

    assert not hasattr(gate, "decide")


def test_a_changed_snapshot_invalidates_the_plan_and_asks() -> None:
    decision = decide(snapshot_check=SnapshotCheck(unchanged=False))

    assert decision.action is DecisionAction.ASK
    assert "snapshot" in text(decision)


def test_two_samples_never_auto() -> None:
    decision = decide(make_plan(sample_ids=["S1", "S2"]))

    assert decision.action is DecisionAction.ASK
    assert "sample" in text(decision)


def test_an_empty_snapshot_is_refused() -> None:
    decision = decide(make_plan(sample_ids=[]))

    assert decision.action is DecisionAction.REFUSE
    assert decision.blocked_on is not None
    assert "sample" in text(decision)


def test_incompatible_and_ambiguous_compatibility_are_not_auto() -> None:
    for value in (SequenceCompatibility.INCOMPATIBLE, SequenceCompatibility.AMBIGUOUS):
        decision = decide(make_plan(sequence_compatibility=value))
        assert decision.action is DecisionAction.ASK
        assert "sequence compatibility" in text(decision)


def test_not_run_compatibility_is_not_auto() -> None:
    decision = decide(make_plan(sequence_compatibility=SequenceCompatibility.NOT_RUN))

    assert decision.action is DecisionAction.ASK


def test_a_user_reference_is_experimental_and_asks() -> None:
    decision = decide(experimental_plan())

    assert decision.action is DecisionAction.ASK
    assert "user-provided reference" in text(decision)
    assert "unverified reference" in decision.risks
    assert decision.reference_tier is ReferenceTier.USER_PROVIDED


def test_a_required_experimental_step_forbids_auto() -> None:
    steps = list(make_plan().steps)
    steps[2] = steps[2].model_copy(update={"experimental": True})
    decision = decide(make_plan(steps=steps))

    assert decision.action is DecisionAction.ASK
    assert "experimental" in text(decision)


def test_a_missing_required_database_refuses_before_compute() -> None:
    decision = decide(
        make_plan(
            databases=[DatabaseRequirement(name="amrfinderplus", version="0", available=False)]
        )
    )

    assert decision.action is DecisionAction.REFUSE
    assert decision.blocked_on == "required_database_missing"
    assert "amrfinderplus" in text(decision)


def test_a_reference_of_another_organism_refuses() -> None:
    plan = make_plan(
        organism_scope=["Escherichia coli", "Bacillus subtilis"],
        reference=make_reference(organism="Bacillus subtilis", pack="bsub"),
    )
    decision = decide(plan)

    assert decision.action is DecisionAction.REFUSE
    assert "reference" in text(decision)


def test_a_validated_envelope_outside_ecoli_refuses() -> None:
    plan = make_plan(
        declared_organism="Bacillus subtilis",
        organism_scope=["Bacillus subtilis"],
        reference=make_reference(organism="Bacillus subtilis", pack="bsub"),
    )
    decision = decide(plan)

    assert decision.action is DecisionAction.REFUSE
    assert "E. coli" in text(decision)


def test_a_missing_attestation_asks() -> None:
    decision = decide(attestation=None)

    assert decision.action is DecisionAction.ASK
    assert "attestation" in text(decision)


def test_a_stale_attestation_asks() -> None:
    plan = make_plan()
    decision = decide(plan, attestation=make_attestation(plan, bundle_digest="f" * 64))

    assert decision.action is DecisionAction.ASK
    assert "bundle digest" in text(decision)


def test_a_revoked_attestation_refuses() -> None:
    plan = make_plan()
    decision = decide(plan, attestation=make_attestation(plan, revoked=True))

    assert decision.action is DecisionAction.REFUSE
    assert "revoked" in text(decision)


def test_a_policy_mismatch_asks() -> None:
    plan = make_plan(policy_version="pilot-v2.0")
    decision = decide(plan, attestation=make_attestation(plan))

    assert decision.action is DecisionAction.ASK
    assert "policy" in text(decision)


def test_a_smoke_sanity_profile_asks() -> None:
    plan = make_plan(sanity_profile="smoke")
    decision = decide(plan, attestation=make_attestation(plan))

    assert decision.action is DecisionAction.ASK
    assert "sanity" in text(decision)


def test_preflight_must_be_run_and_passed() -> None:
    plan = make_plan(preflight=[PreflightCheck(check="qc_reads_ok", outcome=CheckOutcome.NOT_RUN)])
    decision = decide(plan, attestation=make_attestation(plan))

    assert decision.action is DecisionAction.ASK
    assert "preflight" in text(decision)


def test_a_missing_required_preflight_check_asks() -> None:
    plan = make_plan(preflight=[])
    decision = decide(plan, attestation=make_attestation(plan))

    assert decision.action is DecisionAction.ASK
    assert "preflight" in text(decision)


def test_a_reference_registered_but_not_used_is_a_risk() -> None:
    plan = make_plan(reference=make_reference(role=ReferenceRole.NOT_USED))
    decision = decide(plan, attestation=make_attestation(plan))

    assert decision.action is DecisionAction.AUTO
    assert "reference registered but not used" in decision.risks


def test_a_snapshot_manifest_mismatch_asks() -> None:
    decision = decide(snapshot_check=SnapshotCheck(unchanged=True, manifest_sha256="0" * 64))

    assert decision.action is DecisionAction.ASK
    assert "snapshot" in text(decision)
    assert decision.snapshot_id == "snap-1"
