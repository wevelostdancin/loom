"""Immutable capability attestation (docs/pilot.md B3, §6.4).

An attestation is the record that a bundle was really validated: execution
evidence (the chain ran on reference data), routing evidence (the gate routed
the validation corpus correctly) and verification evidence (the checks catch
deliberately broken results). The bundle digest is only an identity; the
evidence is what makes auto allowed.

The record is immutable on purpose: changing a pipeline, container, database,
reference, check rule or policy makes it stop covering the plan, and auto is
refused until re-validation.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from loom.decision.plan import ExecutionPlan
from loom.explore.models import DataKind

__all__ = ["Attestation", "AttestationEvidence", "AttestedStep", "load_attestation"]

_SHA256 = re.compile(r"^[0-9a-f]{64}$")

_EVIDENCE_KINDS = ("execution", "routing", "verification")


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AttestationEvidence(_Frozen):
    """The three kinds of evidence B3 requires; one is not enough."""

    execution: bool
    routing: bool
    verification: bool

    def missing(self) -> list[str]:
        return [kind for kind in _EVIDENCE_KINDS if not getattr(self, kind)]


class AttestedStep(_Frozen):
    """One step covered by the attestation, pinned to its revisions."""

    id: str
    pipeline: str
    pipeline_revision: str
    container_digest: str
    database_versions: tuple[tuple[str, str], ...] = ()
    experimental: bool = False


class Attestation(_Frozen):
    """An immutable record of a validated bundle."""

    schema_version: Literal[1] = 1
    attestation_id: str
    bundle_digest: str
    scope: str
    chain_id: str
    chain_revision: str
    organism_pack: str
    data_kind: DataKind
    steps: tuple[AttestedStep, ...] = Field(min_length=1)
    evidence: AttestationEvidence
    corpus_manifest_sha256: str
    sanity_profile: str
    policy_version: str
    created_at: str
    created_by: str
    supersedes: str | None = None
    revoked: bool = False

    @field_validator("created_at")
    @classmethod
    def _iso_timestamp(cls, value: str) -> str:
        try:
            datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("created_at must be an ISO-8601 timestamp") from exc
        return value

    @field_validator("bundle_digest", "corpus_manifest_sha256")
    @classmethod
    def _hash_shape(cls, value: str) -> str:
        value = value.lower()
        if not _SHA256.match(value):
            raise ValueError("sha256 must be 64 lowercase hex characters")
        return value

    def covers(self, plan: ExecutionPlan) -> list[str]:
        """Reasons the attestation does not cover the plan; empty means it does."""
        reasons: list[str] = []
        if self.revoked:
            reasons.append(f"attestation {self.attestation_id} is revoked")
        if self.bundle_digest != plan.bundle_digest():
            reasons.append(
                "bundle digest mismatch: a component changed after validation "
                "(pipeline, container, database, reference, rules or policy)"
            )
        if (self.chain_id, self.chain_revision) != (plan.chain_id, plan.chain_revision):
            reasons.append(
                f"chain mismatch: the attestation covers {self.chain_id}@"
                f"{self.chain_revision}, the plan is {plan.chain_id}@{plan.chain_revision}"
            )
        if self.data_kind is not plan.data_kind:
            reasons.append(
                f"data kind mismatch: the attestation covers {self.data_kind.value}, "
                f"the plan is {plan.data_kind.value}"
            )
        if self.scope != plan.envelope.value:
            reasons.append(
                f"scope mismatch: the attestation covers {self.scope}, "
                f"the plan is {plan.envelope.value}"
            )
        if self.policy_version != plan.policy_version:
            reasons.append(
                f"policy mismatch: the attestation was issued for "
                f"{self.policy_version}, the plan is {plan.policy_version}"
            )
        if self.sanity_profile != plan.sanity_profile:
            reasons.append(
                f"sanity profile mismatch: {self.sanity_profile} vs {plan.sanity_profile}"
            )
        if self.organism_pack != plan.reference.pack:
            reasons.append(f"organism pack mismatch: {self.organism_pack} vs {plan.reference.pack}")
        missing = self.evidence.missing()
        if missing:
            reasons.append("missing evidence: " + ", ".join(missing))

        attested = {step.id: step for step in self.steps}
        for step in plan.steps:
            found = attested.get(step.id)
            if found is None:
                reasons.append(f"step {step.id} is not attested")
                continue
            if found.pipeline != step.pipeline:
                reasons.append(f"step {step.id}: pipeline {step.pipeline} is not the attested one")
            if found.pipeline_revision != step.pipeline_revision:
                reasons.append(
                    f"step {step.id}: pipeline revision changed "
                    f"({found.pipeline_revision} -> {step.pipeline_revision})"
                )
            if found.container_digest != step.container_digest:
                reasons.append(f"step {step.id}: container digest changed")
            if dict(found.database_versions) != step.database_versions:
                reasons.append(f"step {step.id}: database versions changed")
            if found.experimental != step.experimental:
                reasons.append(f"step {step.id}: experimental flag changed")
        return reasons


def load_attestation(path: str | Path) -> Attestation:
    """Load an immutable attestation from its JSON file."""
    return Attestation.model_validate_json(Path(path).read_text(encoding="utf-8"))
