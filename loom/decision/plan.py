"""ExecutionPlan: the only object the admission gate decides on (D5, B1).

A plan is built once, from a profile, a chain and a reference, and is then
immutable: the gate receives the plan, an immutable attestation and the result
of re-hashing the input. Collecting those as independent loose arguments is
what allowed contradictory auto-runs before (docs/pilot.md B1); the model below
makes such combinations impossible to construct (data kind, organism scope,
envelope and attestation are cross-checked).

Canonical serialization is stable ("sorted keys, explicit nulls, relative
paths"), so the bundle digest changes exactly when a component changes.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from loom.explore.models import (
    POLICY_VERSION,
    ChainSpec,
    DataKind,
    DataProfile,
    Envelope,
    ReferenceChoice,
    ReferenceTier,
    SequenceCompatibility,
)

__all__ = [
    "POLICY_VERSION",
    "CheckOutcome",
    "DatabaseRequirement",
    "Envelope",
    "ExecutionPlan",
    "IdentityBasis",
    "PlanStep",
    "PreflightCheck",
    "ReferenceOrigin",
    "ReferenceRecord",
    "ReferenceRole",
    "build_plan",
    "canonical_json",
    "is_ecoli",
    "normalize_organism",
    "reference_record",
]

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_DIGEST = re.compile(r"^(sha256:)?[0-9a-f]{64}$")
_ABSOLUTE_PATH = re.compile(r"^(/|[A-Za-z]:[\\/])")
_ECOLI_NAMES = frozenset({"e coli", "escherichia coli", "ecoli"})


def normalize_organism(name: str) -> str:
    """Case- and punctuation-insensitive organism name for equality checks."""
    return " ".join(name.casefold().replace(".", " ").split())


def is_ecoli(name: str) -> bool:
    """True for the names the validated envelope accepts (D4)."""
    return normalize_organism(name) in _ECOLI_NAMES


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CheckOutcome(StrEnum):
    """Outcome of one preflight check (it is not a metric band)."""

    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"
    NOT_RUN = "not_run"


class ReferenceOrigin(StrEnum):
    """Who is the source of the reference (D3, origin axis)."""

    CURATED = "curated"
    USER = "user"


class IdentityBasis(StrEnum):
    """What the reference identity rests on (D3, identity axis)."""

    CURATED_PACK = "curated_pack"
    DECLARED_ONLY = "declared_only"
    SEQUENCE_COMPATIBLE = "sequence_compatible"


class ReferenceRole(StrEnum):
    """Whether the chain actually consumes the reference (D3, role)."""

    USED = "used"
    NOT_USED = "not_used"


class PlanStep(_Strict):
    """One pinned step of the chain: everything that can drift is recorded."""

    id: str
    pipeline: str
    pipeline_revision: str
    container_digest: str
    params: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    inputs: dict[str, str] = Field(default_factory=dict)
    outputs: dict[str, str] = Field(default_factory=dict)
    database_versions: dict[str, str] = Field(default_factory=dict)
    experimental: bool = False
    optional: bool = False

    @field_validator("container_digest")
    @classmethod
    def _digest_shape(cls, value: str) -> str:
        value = value.lower()
        if not _DIGEST.match(value):
            raise ValueError("container digest must be sha256 hex (64 characters)")
        return value

    @field_validator("inputs", "outputs")
    @classmethod
    def _relative_paths(cls, value: dict[str, str]) -> dict[str, str]:
        for key, raw in value.items():
            if _ABSOLUTE_PATH.match(raw):
                raise ValueError(f"{key}: paths must be relative, got {raw!r}")
        return value


class ReferenceRecord(_Strict):
    """A reference on the four axes of D3, plus its role in this run."""

    origin: ReferenceOrigin
    organism: str
    assembly: str
    pack: str | None = None
    integrity_sha256: str
    identity: IdentityBasis
    role: ReferenceRole = ReferenceRole.USED
    notes: list[str] = Field(default_factory=list)

    @field_validator("integrity_sha256")
    @classmethod
    def _sha256_shape(cls, value: str) -> str:
        value = value.lower()
        if not _SHA256.match(value):
            raise ValueError("integrity sha256 must be 64 lowercase hex characters")
        return value


class PreflightCheck(_Strict):
    """One check that runs before the heavy pipeline (B5)."""

    check: str
    required: bool = True
    outcome: CheckOutcome


class DatabaseRequirement(_Strict):
    """A pinned database the chain needs (B4, D7 condition 10)."""

    name: str
    version: str
    available: bool = True


class ExecutionPlan(_Strict):
    """Everything the admission gate needs to know about a proposed run."""

    schema_version: Literal[1] = 1
    snapshot_id: str
    snapshot_manifest_sha256: str
    profile_sha256: str
    data_kind: DataKind
    chain_data_kind: DataKind
    declared_organism: str
    sequence_compatibility: SequenceCompatibility
    envelope: Envelope
    chain_id: str
    chain_revision: str
    organism_scope: tuple[str, ...] = ()
    steps: tuple[PlanStep, ...] = Field(min_length=1)
    reference: ReferenceRecord
    attestation_id: str | None = None
    sample_ids: tuple[str, ...] = ()
    required_checks: tuple[str, ...] = ()
    preflight: tuple[PreflightCheck, ...] = ()
    databases: tuple[DatabaseRequirement, ...] = ()
    sanity_profile: Literal["smoke", "corpus_backed_engineering"] = "smoke"
    policy_version: str = POLICY_VERSION

    @field_validator("snapshot_manifest_sha256", "profile_sha256")
    @classmethod
    def _hash_shape(cls, value: str) -> str:
        value = value.lower()
        if not _SHA256.match(value):
            raise ValueError("sha256 must be 64 lowercase hex characters")
        return value

    @model_validator(mode="after")
    def _no_contradictions(self) -> ExecutionPlan:
        ids = [step.id for step in self.steps]
        if len(ids) != len(set(ids)):
            raise ValueError("chain step ids must be unique")

        if self.chain_data_kind is not self.data_kind:
            raise ValueError(
                f"chain data kind {self.chain_data_kind.value} does not match the profile "
                f"data kind {self.data_kind.value}"
            )

        if self.organism_scope:
            scope = {normalize_organism(name) for name in self.organism_scope}
            declared = normalize_organism(self.declared_organism)
            if declared not in scope:
                raise ValueError(
                    f"declared organism {self.declared_organism!r} is outside the chain "
                    f"scope {self.organism_scope}"
                )

        if self.envelope is Envelope.ECOLI_WGS_VALIDATED:
            if self.data_kind is not DataKind.WGS:
                raise ValueError("the validated envelope only covers WGS data")
            if self.attestation_id is None:
                raise ValueError("a validated plan must name its attestation")
            if self.reference.origin is not ReferenceOrigin.CURATED:
                raise ValueError(
                    "a validated plan must use a curated reference; a user reference "
                    "is experimental by definition"
                )
            if self.reference.pack is None:
                raise ValueError("a validated plan must name its organism pack")
            if not self.required_checks:
                raise ValueError(
                    "a validated plan must declare its required preflight checks: an empty "
                    "list would let auto pass without evidence"
                )
            if not self.databases:
                raise ValueError(
                    "a validated plan must declare its pinned databases: an empty list "
                    "would let auto pass without evidence"
                )
        elif self.attestation_id is not None:
            raise ValueError("an experimental plan carries no attestation id")
        return self

    def bundle_digest(self) -> str:
        """SHA-256 of the canonical plan: the identity of this bundle."""
        return hashlib.sha256(canonical_json(self).encode("utf-8")).hexdigest()


def canonical_json(plan: ExecutionPlan) -> str:
    """Stable serialization: sorted keys, explicit nulls, no trailing spaces."""
    return json.dumps(
        plan.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def reference_record(
    choice: ReferenceChoice, *, role: ReferenceRole = ReferenceRole.USED
) -> ReferenceRecord:
    """Map a reference choice onto the four D3 axes.

    TOFU and genus-level references are outside the pilot: a plan either uses a
    curated pack or the user's own files, with integrity always checked.
    """
    if choice.tier in {ReferenceTier.CURATED, ReferenceTier.CURATED_DEFAULT_ASSEMBLY}:
        origin, identity = ReferenceOrigin.CURATED, IdentityBasis.CURATED_PACK
    elif choice.tier is ReferenceTier.USER_PROVIDED:
        origin, identity = ReferenceOrigin.USER, IdentityBasis.DECLARED_ONLY
    else:
        raise ValueError(
            f"reference tier {choice.tier.value!r} is not part of the pilot "
            "(curated or user-provided only)"
        )
    if choice.sha256 is None:
        raise ValueError(
            f"reference {choice.organism} {choice.assembly} must carry its sha256: "
            "integrity is mandatory"
        )
    return ReferenceRecord(
        origin=origin,
        organism=choice.organism,
        assembly=choice.assembly,
        pack=None,  # the pack is named by build_plan, not by the choice
        integrity_sha256=choice.sha256,
        identity=identity,
        role=role,
        notes=list(choice.notes),
    )


def _profile_fingerprint(profile: DataProfile) -> str:
    """Hash the profile without machine-specific absolute paths.

    The same evidence on another host (another mount point) must produce the
    same bundle digest, otherwise a registry attestation could never be reused.
    """
    payload = profile.model_dump(mode="json")
    data_dir = payload.get("data_dir")
    if isinstance(data_dir, str):
        payload["data_dir"] = Path(data_dir).name
    samplesheet = payload.get("samplesheet")
    if isinstance(samplesheet, str):
        payload["samplesheet"] = Path(samplesheet).name
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_plan(
    *,
    profile: DataProfile,
    chain: ChainSpec,
    reference: ReferenceChoice,
    snapshot_id: str,
    snapshot_manifest_sha256: str,
    steps: Sequence[PlanStep],
    attestation_id: str | None,
    sample_ids: Sequence[str],
    required_checks: Sequence[str] = (),
    preflight: Sequence[PreflightCheck] = (),
    databases: Sequence[DatabaseRequirement] = (),
    sanity_profile: str = "smoke",
    declared_organism: str | None = None,
    sequence_compatibility: SequenceCompatibility = SequenceCompatibility.NOT_RUN,
    envelope: Envelope | None = None,
    pack: str | None = None,
    chain_revision: str = "1",
    policy_version: str = POLICY_VERSION,
) -> ExecutionPlan:
    """Assemble a plan, rejecting contradictions before the gate sees it."""
    if chain.data_kind is not profile.kind:
        raise ValueError(
            f"chain {chain.id} runs {chain.data_kind.value} but the profile is "
            f"{profile.kind.value}: data kind mismatch"
        )
    chain_ids = [step.id for step in chain.steps]
    plan_ids = [step.id for step in steps]
    if chain_ids != plan_ids:
        raise ValueError(f"plan steps {plan_ids} do not match the chain steps {chain_ids}")

    record = reference_record(reference)
    if record.origin is ReferenceOrigin.CURATED and not pack:
        raise ValueError("a curated plan must name its organism pack")
    record = record.model_copy(
        update={"pack": pack if record.origin is ReferenceOrigin.CURATED else None}
    )
    organism = declared_organism or reference.organism

    if envelope is None:
        validated = (
            record.origin is ReferenceOrigin.CURATED
            and attestation_id is not None
            and sequence_compatibility is SequenceCompatibility.COMPATIBLE
            and is_ecoli(organism)
        )
        envelope = (
            Envelope.ECOLI_WGS_VALIDATED if validated else Envelope.BACTERIAL_WGS_EXPERIMENTAL
        )

    return ExecutionPlan(
        snapshot_id=snapshot_id,
        snapshot_manifest_sha256=snapshot_manifest_sha256,
        profile_sha256=_profile_fingerprint(profile),
        data_kind=profile.kind,
        chain_data_kind=chain.data_kind,
        declared_organism=organism,
        sequence_compatibility=sequence_compatibility,
        envelope=envelope,
        chain_id=chain.id,
        chain_revision=chain_revision,
        organism_scope=tuple(chain.organism_scope),
        steps=tuple(steps),
        reference=record,
        attestation_id=attestation_id,
        sample_ids=tuple(sample_ids),
        required_checks=tuple(required_checks),
        preflight=tuple(preflight),
        databases=tuple(databases),
        sanity_profile=sanity_profile,  # type: ignore[arg-type]
        policy_version=policy_version,
    )
