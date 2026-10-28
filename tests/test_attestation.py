"""Immutable capability attestation and its coverage of a plan (pilot B3, §6.4)."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from loom.decision.plan import Envelope
from loom.registry.attestation import Attestation, load_attestation
from tests.plan_fixtures import make_attestation, make_plan, make_reference, make_step


def test_a_matching_attestation_covers_the_plan() -> None:
    plan = make_plan()

    assert make_attestation(plan).covers(plan) == []


def test_bundle_digest_mismatch_is_reported() -> None:
    plan = make_plan()
    attestation = make_attestation(plan, bundle_digest="f" * 64)

    assert any("bundle digest" in reason for reason in attestation.covers(plan))


def test_an_attestation_of_another_chain_does_not_cover_the_plan() -> None:
    plan = make_plan()
    attestation = make_attestation(plan, attestation_id="att-16s", scope="amplicon_16s")

    reasons = attestation.covers(plan.model_copy(update={"chain_id": "amplicon_16s"}))
    assert any("chain" in reason for reason in reasons)


def test_a_changed_step_revision_invalidates_the_attestation() -> None:
    plan = make_plan()
    attestation = make_attestation(plan)
    changed_step = plan.steps[0].model_copy(update={"pipeline_revision": "2.3.0"})
    changed = plan.model_copy(update={"steps": (changed_step, *plan.steps[1:])})

    assert any("revision" in reason for reason in attestation.covers(changed))


def test_a_changed_container_digest_invalidates_the_attestation() -> None:
    plan = make_plan()
    attestation = make_attestation(plan)
    changed_step = plan.steps[0].model_copy(update={"container_digest": "sha256:" + "e" * 64})
    changed = plan.model_copy(update={"steps": (changed_step, *plan.steps[1:])})

    assert any("container" in reason for reason in attestation.covers(changed))


def test_a_database_version_change_invalidates_the_attestation() -> None:
    plan = make_plan()
    attestation = make_attestation(plan)
    changed_step = plan.steps[2].model_copy(
        update={"database_versions": {"amrfinderplus": "3.12.9"}}
    )
    changed = plan.model_copy(update={"steps": (*plan.steps[:2], changed_step)})

    assert any("database" in reason for reason in attestation.covers(changed))


def test_a_step_missing_from_the_attestation_is_reported() -> None:
    plan = make_plan()
    attestation = make_attestation(plan)
    changed = plan.model_copy(
        update={"steps": (*plan.steps, make_step(id="extra", pipeline="extra"))}
    )

    assert any("extra" in reason for reason in attestation.covers(changed))


def test_all_three_evidence_kinds_are_required() -> None:
    plan = make_plan()
    attestation = make_attestation(plan)
    partial = attestation.model_copy(
        update={"evidence": attestation.evidence.model_copy(update={"verification": False})}
    )

    assert any("evidence" in reason for reason in partial.covers(plan))


def test_policy_and_sanity_profile_must_match() -> None:
    policy = make_attestation(make_plan(), policy_version="pilot-v2.0")

    assert any("policy" in reason for reason in policy.covers(make_plan()))


def test_data_kind_must_match() -> None:
    plan = make_plan()
    attestation = make_attestation(plan)
    from loom.explore.models import DataKind

    changed = plan.model_copy(update={"data_kind": DataKind.AMPLICON_16S})

    assert any("data kind" in reason for reason in attestation.covers(changed))


def test_a_revoked_attestation_is_reported() -> None:
    plan = make_plan()

    assert any("revoked" in reason for reason in make_attestation(plan, revoked=True).covers(plan))


def test_an_attestation_is_immutable_and_strict() -> None:
    plan = make_plan()
    attestation = make_attestation(plan)

    with pytest.raises(ValidationError):
        attestation.revoked = True  # type: ignore[misc]
    with pytest.raises(AttributeError):
        attestation.steps.append(attestation.steps[0])  # type: ignore[attr-defined]
    with pytest.raises(ValidationError):
        Attestation.model_validate({**attestation.model_dump(), "unexpected": 1})


def test_load_attestation_reads_immutable_json(tmp_path) -> None:
    plan = make_plan()
    path = tmp_path / "att.json"
    path.write_text(json.dumps(make_attestation(plan).model_dump(mode="json")), encoding="utf-8")

    loaded = load_attestation(path)

    assert loaded.bundle_digest == plan.bundle_digest()
    assert loaded.covers(plan) == []


def test_an_experimental_plan_has_no_attestation() -> None:
    plan = make_plan(
        envelope=Envelope.BACTERIAL_WGS_EXPERIMENTAL,
        attestation_id=None,
        reference=make_reference(pack=None),
    )

    assert plan.attestation_id is None
