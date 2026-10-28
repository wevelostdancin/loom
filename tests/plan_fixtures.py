"""Builders for ExecutionPlan / Attestation fixtures (pilot D5, B3).

Not collected by pytest: the module name does not start with `test_`.
"""

from __future__ import annotations

from typing import Any

from loom.decision.gate import SnapshotCheck
from loom.decision.plan import (
    CheckOutcome,
    DatabaseRequirement,
    Envelope,
    ExecutionPlan,
    IdentityBasis,
    PlanStep,
    PreflightCheck,
    ReferenceOrigin,
    ReferenceRecord,
    ReferenceRole,
)
from loom.explore.models import DataKind, SequenceCompatibility
from loom.registry.attestation import Attestation, AttestationEvidence, AttestedStep

SHA = "a" * 64
MANIFEST = "b" * 64
PROFILE = "c" * 64
DIGEST = "sha256:" + "d" * 64


def make_step(**overrides: Any) -> PlanStep:
    fields: dict[str, Any] = {
        "id": "assemble",
        "pipeline": "bacass",
        "pipeline_revision": "2.2.0",
        "container_digest": DIGEST,
        "params": {"assembler": "unicycler"},
        "inputs": {"reads": "reads.fastq.gz"},
        "outputs": {"assembly": "assembly.fasta"},
        "database_versions": {},
        "experimental": False,
        "optional": False,
    }
    fields.update(overrides)
    return PlanStep(**fields)


def make_reference(**overrides: Any) -> ReferenceRecord:
    fields: dict[str, Any] = {
        "origin": ReferenceOrigin.CURATED,
        "organism": "Escherichia coli",
        "assembly": "GCF_000005845.2",
        "pack": "ecoli_k12",
        "integrity_sha256": SHA,
        "identity": IdentityBasis.CURATED_PACK,
        "role": ReferenceRole.USED,
        "notes": [],
    }
    fields.update(overrides)
    return ReferenceRecord(**fields)


def make_steps() -> list[PlanStep]:
    return [
        make_step(),
        make_step(
            id="type",
            pipeline="mlst",
            pipeline_revision="1.0.0",
            inputs={"assembly": "assembly.fasta"},
            outputs={"profile": "mlst.tsv"},
        ),
        make_step(
            id="screen",
            pipeline="funcscan",
            pipeline_revision="1.0.0",
            inputs={"assembly": "assembly.fasta"},
            outputs={"amr": "amr.tsv"},
            database_versions={"amrfinderplus": "3.12.8"},
        ),
    ]


def make_plan(**overrides: Any) -> ExecutionPlan:
    fields: dict[str, Any] = {
        "snapshot_id": "snap-1",
        "snapshot_manifest_sha256": MANIFEST,
        "profile_sha256": PROFILE,
        "data_kind": DataKind.WGS,
        "chain_data_kind": DataKind.WGS,
        "declared_organism": "Escherichia coli",
        "sequence_compatibility": SequenceCompatibility.COMPATIBLE,
        "envelope": Envelope.ECOLI_WGS_VALIDATED,
        "chain_id": "ecoli_wgs",
        "chain_revision": "1",
        "organism_scope": ["Escherichia coli"],
        "steps": make_steps(),
        "reference": make_reference(),
        "attestation_id": "att-ecoli-001",
        "sample_ids": ["S1"],
        "required_checks": ["qc_reads_ok", "assembly_present"],
        "preflight": [
            PreflightCheck(check="qc_reads_ok", outcome=CheckOutcome.PASS),
            PreflightCheck(check="assembly_present", outcome=CheckOutcome.PASS),
        ],
        "databases": [DatabaseRequirement(name="amrfinderplus", version="3.12.8")],
        "sanity_profile": "corpus_backed_engineering",
        "policy_version": "pilot-v2.1",
    }
    fields.update(overrides)
    return ExecutionPlan(**fields)


def make_attestation(plan: ExecutionPlan | None = None, **overrides: Any) -> Attestation:
    plan = plan or make_plan()
    fields: dict[str, Any] = {
        "attestation_id": "att-ecoli-001",
        "bundle_digest": plan.bundle_digest(),
        "scope": "ecoli_wgs_validated",
        "chain_id": plan.chain_id,
        "chain_revision": plan.chain_revision,
        "organism_pack": "ecoli_k12",
        "data_kind": plan.data_kind,
        "steps": [
            AttestedStep(
                id=step.id,
                pipeline=step.pipeline,
                pipeline_revision=step.pipeline_revision,
                container_digest=step.container_digest,
                database_versions=tuple(step.database_versions.items()),
                experimental=step.experimental,
            )
            for step in plan.steps
        ],
        "evidence": AttestationEvidence(execution=True, routing=True, verification=True),
        "corpus_manifest_sha256": MANIFEST,
        "sanity_profile": plan.sanity_profile,
        "policy_version": plan.policy_version,
        "created_at": "2026-10-28T00:00:00+00:00",
        "created_by": "pilot",
        "supersedes": None,
        "revoked": False,
    }
    fields.update(overrides)
    return Attestation(**fields)


def snapshot(unchanged: bool = True, *, manifest_sha256: str = MANIFEST) -> SnapshotCheck:
    return SnapshotCheck(unchanged=unchanged, manifest_sha256=manifest_sha256)
