"""Decision gate: auto / ask / refuse for an explore run (docs/pilot.md, D6).

The gate turns the evidence collected before compute into one of three
outcomes:

- `auto` — every check passed; the run may proceed unattended;
- `ask` — a human has to choose something named in `reasons`;
- `refuse` — there is no acceptable data or reference at all (D9: terminal,
  no compute, reported as `refused` rather than `failed`).

Why TOFU never reaches `auto`
------------------------------
`GatePolicy.allow_tofu` mirrors `LOOM_REFERENCE_POLICY=tofu`: it only says
whether the download path may be **offered** at all. Even when it is allowed,
an unverified download is not evidence that the reference is the organism in
the tube — that is exactly the "silent wrong reference = 0" invariant
(docs/pilot.md §6). So a TOFU reference always produces `ask` with the risk
"unverified reference", and `allow_tofu=True` merely changes the wording
("needs explicit approval" instead of "disabled by policy"). A relative
(genus-level) reference behaves the same way: it is never auto.

An unverified `user_provided` reference (D3 path A before validation) is
also never auto. Curated tiers are trusted by their curation record, so a
missing optional sha256 does not, by itself, block `auto`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from loom.explore.models import (
    ChainSpec,
    DataKind,
    DataProfile,
    Decision,
    DecisionAction,
    OrganismMatch,
    PipelineValidation,
    ReadLayout,
    ReferenceChoice,
    ReferenceTier,
    ValidationStatus,
)

__all__ = ["POLICY_NAME", "GatePolicy", "decide"]

#: Recorded on every decision (docs/pilot.md §5, invariant 7).
POLICY_NAME = "explore-v1"

#: Tiers that are trusted by their own provenance record.
_TRUSTED_TIERS = frozenset({ReferenceTier.CURATED, ReferenceTier.CURATED_DEFAULT_ASSEMBLY})

#: Profile blockers that make the gate ask instead of refuse.
_ASK_BLOCKERS = frozenset({"no_samplesheet", "unknown_kind"})

#: Profile blockers that make the gate refuse: there is nothing to run.
_REFUSE_BLOCKERS = frozenset({"no_fastq"})

_BLOCKER_TEXT = {
    "no_samplesheet": "profile blocker no_samplesheet: a multi-sample run needs a samplesheet",
    "unknown_kind": "profile blocker unknown_kind: the data kind could not be inferred",
}


@dataclass(frozen=True)
class GatePolicy:
    """Thresholds and permissions for the gate.

    `allow_tofu` does not make a TOFU reference auto-eligible; it only lets
    the gate offer that option to a human (see the module docstring).
    """

    min_confidence: float = 0.8
    allow_tofu: bool = False
    require_validated_combo: bool = True


def decide(
    *,
    profile: DataProfile,
    reference: ReferenceChoice | None,
    chain: ChainSpec | None,
    validation: PipelineValidation | None,
    qc_passed: bool | None = None,
    policy: GatePolicy | None = None,
) -> Decision:
    """Return the gate decision for a profiled dataset.

    `reasons` lists what passed first, then every blocker; `risks` lists the
    caveats that must survive into the report's "boundary" section.
    """
    policy = policy or GatePolicy()
    top = _top_match(profile)
    confidence = top.confidence if top is not None else 0.0

    # Refusal is terminal (D9) and comes first: no compute is attempted.
    data_blockers = [blocker for blocker in profile.blockers if blocker in _REFUSE_BLOCKERS]
    if data_blockers or reference is None:
        refuse_reasons: list[str] = []
        if top is not None:
            refuse_reasons.append(_match_reason(top))
        else:
            refuse_reasons.append("no organism match against the panel")
        if data_blockers:
            refuse_reasons.append("no FASTQ reads found")
        if reference is None:
            refuse_reasons.append("no acceptable reference for the organism")
        return Decision(
            action=DecisionAction.REFUSE,
            confidence=confidence,
            reasons=refuse_reasons,
            policy=POLICY_NAME,
            reference_tier=None,
            blocked_on="data" if data_blockers else "reference",
        )

    reasons: list[str] = []
    blockers: list[str] = []
    risks: list[str] = []

    # Positives first: what the gate understood about the data.
    if top is not None:
        reasons.append(_match_reason(top))
    if _profile_is_complete(profile):
        reasons.append(
            "profile complete "
            f"({profile.kind.value}, {profile.layout.value}, {profile.n_samples} samples)"
        )

    # Reference tier (D3/D6): only trusted or explicitly verified tiers count.
    if reference.tier in _TRUSTED_TIERS:
        reasons.append(f"reference tier {reference.tier.value}")
    elif reference.tier is ReferenceTier.USER_PROVIDED:
        if reference.verified:
            reasons.append("reference tier user_provided (verified)")
        else:
            blockers.append("user-provided reference has not been verified")
            risks.append("unverified reference")
    elif reference.tier is ReferenceTier.RELATIVE_GENUS:
        blockers.append("relative reference: genus-level match, not the same organism")
        risks.append("relative reference")
    elif reference.tier is ReferenceTier.TOFU:
        if policy.allow_tofu:
            blockers.append("TOFU reference needs explicit approval")
        else:
            blockers.append("TOFU reference disabled by policy")
        risks.append("unverified reference")
    else:  # pragma: no cover - every ReferenceTier is handled above
        blockers.append(f"unsupported reference tier {reference.tier.value}")

    # Profile completeness.
    if profile.kind is DataKind.UNKNOWN and "unknown_kind" not in profile.blockers:
        blockers.append("data kind is unknown")
    if profile.layout in {ReadLayout.UNKNOWN, ReadLayout.MIXED}:
        blockers.append(f"read layout is {profile.layout.value}")
    for blocker in profile.blockers:
        if blocker in _ASK_BLOCKERS:
            blockers.append(_BLOCKER_TEXT[blocker])

    # Panel confidence (D2: "matched against the panel", not "identified").
    if top is None:
        blockers.append("no organism match against the panel")
    elif top.confidence < policy.min_confidence:
        blockers.append(
            f"organism match {top.confidence:.0%} below the {policy.min_confidence:.0%} threshold"
        )

    # Chain and validated combination (D5).
    if chain is None:
        blockers.append(f"no chain for data kind {profile.kind.value}")
    else:
        reasons.append(f"chain {chain.id}")

    if validation is None:
        if policy.require_validated_combo:
            blockers.append("combination has not been validated")
    elif validation.status is ValidationStatus.VALIDATED:
        reasons.append("combo validated")
    elif policy.require_validated_combo:
        blockers.append(f"combination is {validation.status.value}, not validated")
    else:
        reasons.append(f"combination is {validation.status.value} (allowed by policy)")

    # QC: only an explicit failure stops auto; "not run" is honest rather
    # than a pass and is reported by the verification section instead.
    if qc_passed is False:
        blockers.append("QC failed")
    elif qc_passed is True:
        reasons.append("QC passed")

    if blockers:
        return Decision(
            action=DecisionAction.ASK,
            confidence=confidence,
            reasons=_unique([*reasons, *blockers]),
            risks=_unique(risks),
            policy=POLICY_NAME,
            reference_tier=reference.tier,
        )

    return Decision(
        action=DecisionAction.AUTO,
        confidence=confidence,
        reasons=_unique(reasons),
        risks=_unique(risks),
        policy=POLICY_NAME,
        reference_tier=reference.tier,
    )


def _top_match(profile: DataProfile) -> OrganismMatch | None:
    """Best panel match, independent of the order intake produced."""
    if not profile.organism_matches:
        return None
    return max(profile.organism_matches, key=lambda match: (match.confidence, match.margin))


def _match_reason(match: OrganismMatch) -> str:
    return f"organism match {match.confidence:.0%} vs {match.margin:.0%}"


def _profile_is_complete(profile: DataProfile) -> bool:
    return profile.kind is not DataKind.UNKNOWN and profile.layout in {
        ReadLayout.SINGLE,
        ReadLayout.PAIRED,
    }


def _unique(items: Iterable[str]) -> list[str]:
    """Drop duplicate reasons while keeping the deterministic order."""
    return list(dict.fromkeys(items))
