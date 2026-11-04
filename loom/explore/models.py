"""Shared models for the data-first explore pipeline (docs/pilot.md).

This module is the contract between the intake, reference, decision,
verification and chain layers. Keep it dependency-free (pydantic only) so
every layer can import it without pulling in the graph or the server.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

__all__ = [
    "POLICY_VERSION",
    "ChainSpec",
    "ChainStep",
    "CheckStatus",
    "DataKind",
    "DataProfile",
    "Decision",
    "DecisionAction",
    "Envelope",
    "Evidence",
    "OrganismMatch",
    "OrganismRef",
    "PipelineValidation",
    "ReadLayout",
    "ReferenceChoice",
    "ReferenceTier",
    "ResultsDigest",
    "SequenceCompatibility",
    "ValidationStatus",
    "Verification",
    "VerificationCheck",
    "VerificationStatus",
    "derive_verification_status",
]


class DataKind(StrEnum):
    """What kind of experiment the data looks like."""

    WGS = "wgs"
    RNASEQ = "rnaseq"
    AMPLICON_16S = "amplicon_16s"
    UNKNOWN = "unknown"


class ReadLayout(StrEnum):
    """Read layout inferred from filenames / fastq probes."""

    SINGLE = "single"
    PAIRED = "paired"
    MIXED = "mixed"
    UNKNOWN = "unknown"


class ReferenceTier(StrEnum):
    """How much a reference is trusted (docs/pilot.md, D3)."""

    CURATED = "curated"
    CURATED_DEFAULT_ASSEMBLY = "curated_default_assembly"
    RELATIVE_GENUS = "relative_genus"
    TOFU = "tofu"
    USER_PROVIDED = "user_provided"


class DecisionAction(StrEnum):
    """What the decision gate concluded."""

    AUTO = "auto"
    ASK = "ask"
    REFUSE = "refuse"


class VerificationStatus(StrEnum):
    """Outcome of the routine self-check (never a reproducibility verdict)."""

    PASS = "pass"
    WARN = "warn"
    REVIEW = "review"


class CheckStatus(StrEnum):
    """One check status."""

    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"
    NOT_RUN = "not_run"


class ValidationStatus(StrEnum):
    """How far a (pipeline, organism pack, data kind) combination is trusted."""

    EXPERIMENTAL = "experimental"
    VALIDATED = "validated"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(_Strict):
    """One piece of evidence behind a profile field (file, header, task text)."""

    source: str
    detail: str


class OrganismRef(_Strict):
    """An organism the panel can match against (a curated pack or a local ref)."""

    organism: str
    assembly: str
    pack: str
    aliases: list[str] = Field(default_factory=list)


class OrganismMatch(_Strict):
    """A panel candidate with an honest confidence and margin."""

    organism: str
    assembly: str
    pack: str
    confidence: float = Field(ge=0.0, le=1.0)
    margin: float = Field(ge=0.0, le=1.0)
    method: str
    evidence: list[Evidence] = Field(default_factory=list)


class DataProfile(_Strict):
    """What the platform understood about a dataset before any compute."""

    data_dir: str
    kind: DataKind = DataKind.UNKNOWN
    layout: ReadLayout = ReadLayout.UNKNOWN
    read_length: int | None = Field(default=None, ge=0)
    n_samples: int = Field(default=0, ge=0)
    samples: list[str] = Field(default_factory=list)
    samplesheet: str | None = None
    organism_matches: list[OrganismMatch] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    adapter_suspected: bool = False
    strandedness: Literal["forward", "reverse", "unstranded", "unknown"] = "unknown"


class ReferenceChoice(_Strict):
    """A reference proposed for a run, with its trust tier."""

    tier: ReferenceTier
    organism: str
    assembly: str
    source: str
    source_release: str
    sha256: str | None = None
    locator: str | None = None
    params: dict[str, str] = Field(default_factory=dict)
    local_path: str | None = None
    verified: bool = False
    notes: list[str] = Field(default_factory=list)

    @field_validator("sha256")
    @classmethod
    def _sha256_shape(cls, value: str | None) -> str | None:
        if value is None:
            return value
        value = value.lower()
        if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
            raise ValueError("sha256 must be 64 lowercase hex characters")
        return value

    @model_validator(mode="after")
    def _verified_needs_hash(self) -> ReferenceChoice:
        if self.verified and self.sha256 is None and self.tier is not ReferenceTier.TOFU:
            raise ValueError("a verified reference needs a sha256")
        return self


#: Version of the decision policy (docs/pilot.md §11.3).
POLICY_VERSION = "pilot-v2.1"


class SequenceCompatibility(StrEnum):
    """Outcome of the pinned sequence probe (docs/pilot.md D2, §7.4)."""

    COMPATIBLE = "compatible"
    INCOMPATIBLE = "incompatible"
    AMBIGUOUS = "ambiguous"
    NOT_RUN = "not_run"


class Envelope(StrEnum):
    """Which autonomy envelope an ExecutionPlan claims (docs/pilot.md D4)."""

    ECOLI_WGS_VALIDATED = "ecoli_wgs_validated"
    BACTERIAL_WGS_EXPERIMENTAL = "bacterial_wgs_experimental"


class Decision(_Strict):
    """auto / ask / refuse for one gate, with the evidence that drove it.

    No numeric confidence: it is not evidence until the classifier is
    calibrated and the calibration is part of the attestation (D2, §6.6).
    """

    gate: Literal["admission", "release"] = "admission"
    action: DecisionAction
    reasons: list[str] = Field(min_length=1)
    risks: list[str] = Field(default_factory=list)
    options: list[str] = Field(default_factory=list)
    policy: str = POLICY_VERSION
    declared_organism: str | None = None
    sequence_compatibility: SequenceCompatibility | None = None
    attestation_id: str | None = None
    snapshot_id: str | None = None
    reference_tier: ReferenceTier | None = None
    #: Machine-readable reason code (the first blocker), for audit and filters.
    code: str | None = None
    blocked_on: str | None = None
    approved_by: str | None = None

    @model_validator(mode="after")
    def _refuse_has_reason(self) -> Decision:
        if self.action is DecisionAction.REFUSE and self.blocked_on is None:
            raise ValueError("a refused decision must name what blocked it")
        return self


class VerificationCheck(_Strict):
    """One self-check result. Numbers come from data, never from an LLM."""

    check: str
    status: CheckStatus
    message: str = ""
    value: float | None = None
    range: tuple[float, float] | None = None
    kind: Literal["structural", "metric"] = "metric"
    informational: bool = False


def derive_verification_status(checks: list[VerificationCheck]) -> VerificationStatus:
    """Worst status wins; informational and not-run checks are neutral.

    A single failure makes the run review (a human looks at it); a warning
    makes it warn. With nothing asserting anything the honest answer is
    review rather than a false pass.
    """
    asserting = [
        check
        for check in checks
        if check.status is not CheckStatus.NOT_RUN and not check.informational
    ]
    if not asserting:
        return VerificationStatus.REVIEW
    if any(check.status is CheckStatus.FAIL for check in asserting):
        return VerificationStatus.REVIEW
    if any(check.status is CheckStatus.WARN for check in asserting):
        return VerificationStatus.WARN
    return VerificationStatus.PASS


class Verification(_Strict):
    """Routine self-check: pass / warn / review, plus what was not measured."""

    status: VerificationStatus
    checks: list[VerificationCheck] = Field(default_factory=list)
    not_checked: list[str] = Field(default_factory=list)
    scope: Literal["routine"] = "routine"

    @model_validator(mode="after")
    def _status_matches_checks(self) -> Verification:
        if not self.checks:
            return self
        expected = derive_verification_status(self.checks)
        if self.status is not expected:
            raise ValueError(f"status {self.status} does not match checks ({expected})")
        return self


class ChainStep(_Strict):
    """One named step of an analysis chain.

    ``needs`` declares extra ordering; inputs that reference
    ``$steps.<id>.<key>`` add their dependency implicitly
    (docs/agent-auto.md §3.5).
    """

    id: str
    pipeline: str
    params: dict[str, Any] = Field(default_factory=dict)
    inputs: dict[str, str] = Field(default_factory=dict)
    optional: bool = False
    needs: list[str] = Field(default_factory=list)


class ChainSpec(_Strict):
    """A data-kind chain: named steps, each a pipeline run."""

    id: str
    data_kind: DataKind
    organism_scope: list[str] = Field(default_factory=list)
    steps: list[ChainStep] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_step_ids(self) -> ChainSpec:
        ids = [step.id for step in self.steps]
        if len(ids) != len(set(ids)):
            raise ValueError("chain step ids must be unique")
        return self


class ResultsDigest(_Strict):
    """Machine-extracted facts from a run; the only source of report numbers."""

    outputs: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, float] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


class PipelineValidation(_Strict):
    """A validated (pipeline, organism pack, data kind) combination."""

    pipeline: str
    organism_pack: str
    data_kind: DataKind
    status: ValidationStatus = ValidationStatus.EXPERIMENTAL
    evidence_session_id: str | None = None
    actor: str = "pilot"
