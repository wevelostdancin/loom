"""ExecutionPlan invariants and canonical digest (docs/pilot.md D5, B1)."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from loom.decision.plan import (
    Envelope,
    ExecutionPlan,
    ReferenceOrigin,
    build_plan,
    canonical_json,
)
from loom.explore.models import (
    ChainSpec,
    ChainStep,
    DataKind,
    DataProfile,
    ReadLayout,
    ReferenceChoice,
    ReferenceTier,
    SequenceCompatibility,
)
from tests.plan_fixtures import MANIFEST, SHA, make_plan, make_reference, make_step, make_steps


def make_profile(**overrides: object) -> DataProfile:
    fields: dict[str, object] = {
        "data_dir": "run",
        "kind": DataKind.WGS,
        "layout": ReadLayout.PAIRED,
        "n_samples": 1,
        "samples": ["S1"],
    }
    fields.update(overrides)
    return DataProfile(**fields)


def make_chain(**overrides: object) -> ChainSpec:
    fields: dict[str, object] = {
        "id": "ecoli_wgs",
        "data_kind": DataKind.WGS,
        "organism_scope": ["Escherichia coli"],
        "steps": [
            ChainStep(id="assemble", pipeline="bacass"),
            ChainStep(id="type", pipeline="mlst"),
            ChainStep(id="screen", pipeline="funcscan"),
        ],
    }
    fields.update(overrides)
    return ChainSpec(**fields)


def make_choice(**overrides: object) -> ReferenceChoice:
    fields: dict[str, object] = {
        "tier": ReferenceTier.CURATED,
        "organism": "Escherichia coli",
        "assembly": "GCF_000005845.2",
        "source": "RefSeq",
        "source_release": "ASM584v2",
        "sha256": SHA,
        "verified": True,
    }
    fields.update(overrides)
    return ReferenceChoice(**fields)


def build_default(**overrides: object) -> ExecutionPlan:
    kwargs: dict[str, object] = {
        "profile": make_profile(),
        "chain": make_chain(),
        "reference": make_choice(),
        "snapshot_id": "snap-1",
        "snapshot_manifest_sha256": MANIFEST,
        "steps": make_steps(),
        "attestation_id": "att-ecoli-001",
        "sample_ids": ["S1"],
        "required_checks": ["qc_reads_ok", "assembly_present"],
        "preflight": make_plan().preflight,
        "databases": make_plan().databases,
        "sanity_profile": "corpus_backed_engineering",
        "pack": "ecoli_k12",
        "sequence_compatibility": SequenceCompatibility.COMPATIBLE,
    }
    kwargs.update(overrides)
    return build_plan(**kwargs)


def test_bundle_digest_is_stable_and_order_independent_of_construction() -> None:
    first = make_plan()
    second = make_plan()

    assert first.bundle_digest() == second.bundle_digest()
    assert first.bundle_digest() != make_plan(policy_version="pilot-v2.0").bundle_digest()


def test_bundle_digest_changes_when_a_component_changes() -> None:
    base = make_plan()
    changed_step = base.steps[0].model_copy(update={"container_digest": "sha256:" + "e" * 64})
    changed = base.model_copy(update={"steps": (changed_step, *base.steps[1:])})

    assert base.bundle_digest() != changed.bundle_digest()


def test_canonical_json_is_sorted_and_keeps_explicit_nulls() -> None:
    plan = make_plan(
        envelope=Envelope.BACTERIAL_WGS_EXPERIMENTAL,
        attestation_id=None,
        reference=make_reference(origin=ReferenceOrigin.USER, pack=None),
    )

    text = canonical_json(plan)
    payload = json.loads(text)

    assert list(payload) == sorted(payload)
    assert payload["attestation_id"] is None
    assert '"attestation_id":null' in text
    assert text == canonical_json(plan)


def test_a_plan_is_deeply_immutable() -> None:
    plan = make_plan()

    with pytest.raises(AttributeError):
        plan.steps.append(plan.steps[0])  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        plan.sample_ids.append("S2")  # type: ignore[attr-defined]


def test_serialization_roundtrip_keeps_the_digest() -> None:
    plan = make_plan()
    restored = ExecutionPlan.model_validate(plan.model_dump(mode="json"))

    assert restored.bundle_digest() == plan.bundle_digest()


def test_a_validated_plan_must_name_its_attestation() -> None:
    with pytest.raises(ValidationError, match="attestation"):
        make_plan(attestation_id=None)


def test_a_validated_plan_cannot_rely_on_a_user_reference() -> None:
    with pytest.raises(ValidationError, match="curated"):
        make_plan(reference=make_reference(origin=ReferenceOrigin.USER, pack=None))


def test_an_experimental_plan_carries_no_attestation() -> None:
    with pytest.raises(ValidationError, match="attestation"):
        make_plan(envelope=Envelope.BACTERIAL_WGS_EXPERIMENTAL)


def test_declared_organism_must_be_inside_the_chain_scope() -> None:
    with pytest.raises(ValidationError, match="scope"):
        make_plan(declared_organism="Bacillus subtilis")


def test_reference_integrity_must_be_a_sha256() -> None:
    with pytest.raises(ValidationError, match="sha256"):
        make_plan(reference=make_reference(integrity_sha256="not-a-hash"))


def test_step_ids_are_unique() -> None:
    duplicate = make_step(id="assemble")
    with pytest.raises(ValidationError, match="unique"):
        make_plan(steps=[duplicate, duplicate])


def test_absolute_paths_are_not_allowed_in_step_inputs() -> None:
    with pytest.raises(ValidationError, match="relative"):
        make_plan(steps=[make_step(inputs={"reads": "/data/reads.fastq.gz"})])


def test_build_plan_rejects_a_chain_of_another_data_kind() -> None:
    with pytest.raises(ValueError, match="data kind"):
        build_default(chain=make_chain(data_kind=DataKind.RNASEQ))


def test_build_plan_rejects_tofu_and_relative_references() -> None:
    for tier in (ReferenceTier.TOFU, ReferenceTier.RELATIVE_GENUS):
        with pytest.raises(ValueError, match="pilot"):
            build_default(reference=make_choice(tier=tier, verified=False, sha256=None))


def test_build_plan_rejects_a_curated_reference_without_its_hash() -> None:
    with pytest.raises(ValueError, match="sha256"):
        build_default(reference=make_choice(sha256=None, verified=False))


def test_build_plan_maps_a_user_reference_to_declared_only() -> None:
    plan = build_default(
        reference=make_choice(tier=ReferenceTier.USER_PROVIDED),
        envelope=Envelope.BACTERIAL_WGS_EXPERIMENTAL,
        attestation_id=None,
        declared_organism="Escherichia coli",
    )

    assert plan.reference.origin is ReferenceOrigin.USER
    assert plan.reference.identity.value == "declared_only"
    assert plan.reference.pack is None


def test_the_profile_fingerprint_ignores_the_mount_point() -> None:
    first = build_default(profile=make_profile(data_dir="/mnt/a/run"))
    second = build_default(profile=make_profile(data_dir="/srv/b/run"))

    assert first.profile_sha256 == second.profile_sha256
    assert first.bundle_digest() == second.bundle_digest()


def test_a_validated_plan_must_declare_checks_databases_and_pack() -> None:
    with pytest.raises(ValidationError, match="required preflight"):
        make_plan(required_checks=[])
    with pytest.raises(ValidationError, match="pinned databases"):
        make_plan(databases=[])
    with pytest.raises(ValidationError, match="organism pack"):
        make_plan(reference=make_reference(pack=None))


def test_chain_data_kind_must_match_the_plan() -> None:
    from loom.explore.models import DataKind

    with pytest.raises(ValidationError, match="chain data kind"):
        make_plan(data_kind=DataKind.WGS, chain_data_kind=DataKind.RNASEQ)


def test_build_plan_rejects_steps_that_do_not_match_the_chain() -> None:
    with pytest.raises(ValueError, match="chain"):
        build_default(steps=[make_step(id="assemble")])
