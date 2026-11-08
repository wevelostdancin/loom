"""Admission gate over one ExecutionPlan (docs/pilot.md D6, D7, B1).

The gate receives exactly three things: the plan, an immutable attestation and
the result of re-checking the snapshot. It never accepts loose reference
strings, organism guesses or check lists — that is what made contradictory
auto-runs possible before (B1).

Every refusal is terminal and carries a machine code in `blocked_on`; every
"ask" names the human choice that is missing. Auto requires all of D7's
conditions at once.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from loom.decision.plan import (
    POLICY_VERSION,
    CheckOutcome,
    Envelope,
    ExecutionPlan,
    ReferenceOrigin,
    ReferenceRole,
    is_ecoli,
    normalize_organism,
)
from loom.decision.profiles import EnvelopeProfile, find_profile
from loom.explore.models import (
    DataKind,
    Decision,
    DecisionAction,
    ReferenceTier,
    SequenceCompatibility,
)
from loom.registry.attestation import Attestation

__all__ = ["POLICY_NAME", "GatePolicy", "SnapshotCheck", "decide_plan"]

#: Recorded on every decision (docs/pilot.md §5, invariant 14).
POLICY_NAME = POLICY_VERSION

#: The assays a validated envelope profile can cover. A profile is keyed by
#: assay, and only WGS has a validated pack today: a profile must never admit a
#: plan whose data kind it was not calibrated for.
_ASSAY_BY_DATA_KIND = {DataKind.WGS: "wgs"}


def _reference_key(value: str) -> str:
    """A folded comparison key for a reference identity (case, - and space)."""
    return value.strip().casefold().replace("-", "_").replace(" ", "_")


@dataclass(frozen=True)
class GatePolicy:
    """The policy that decides; its version must match the plan and attestation.

    Args:
        policy_version: Version recorded on every decision.
        profiles: Validated envelopes for organisms beyond the built-in E. coli
            pack. A validated match admits that organism's WGS; every other
            condition of the gate still applies. An empty tuple keeps the
            historical behaviour (any other organism asks).
    """

    policy_version: str = POLICY_NAME
    profiles: tuple[EnvelopeProfile, ...] = ()


@dataclass(frozen=True)
class SnapshotCheck:
    """Result of re-hashing the input after admission (D1, invariant 7)."""

    unchanged: bool
    manifest_sha256: str | None = None


class _Action(StrEnum):
    """Internal label so each blocker carries its own gate outcome."""

    ASK = "ask"
    REFUSE = "refuse"


@dataclass(frozen=True)
class _Blocker:
    action: _Action
    code: str
    text: str


def _unique(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def decide_plan(
    plan: ExecutionPlan,
    *,
    snapshot: SnapshotCheck,
    attestation: Attestation | None = None,
    policy: GatePolicy | None = None,
) -> Decision:
    """Decide auto / ask / refuse for one plan (docs/pilot.md D7).

    Args:
        plan: The immutable ExecutionPlan to admit.
        snapshot: Re-check of the input; a changed snapshot invalidates the plan.
        attestation: The immutable record that covers the plan, when it claims one.
        policy: Acting policy; its version must match the plan.

    Returns:
        A Decision whose `reasons` list what passed and what blocked, and whose
        `blocked_on` names the first refusing code.

    """
    policy = policy or GatePolicy()
    reasons: list[str] = []
    risks: list[str] = []
    blockers: list[_Blocker] = []

    def block(action: _Action, code: str, text: str) -> None:
        blockers.append(_Blocker(action=action, code=code, text=text))

    # 1. The input must still be the snapshot the plan was built from.
    if not snapshot.unchanged:
        block(
            _Action.ASK,
            "snapshot_changed",
            "snapshot changed after admission: the plan is invalidated and a new decision "
            "is required",
        )
    elif (
        snapshot.manifest_sha256 is not None
        and snapshot.manifest_sha256 != plan.snapshot_manifest_sha256
    ):
        block(
            _Action.ASK,
            "snapshot_manifest_mismatch",
            "snapshot manifest does not match the plan's snapshot: a new decision is required",
        )
    else:
        reasons.append("snapshot unchanged")

    # 2. Exactly one isolate per automatic run (D7 condition 3).
    if not plan.sample_ids:
        block(
            _Action.REFUSE,
            "no_samples",
            "the snapshot contains no sample: nothing to analyse",
        )
    elif len(plan.sample_ids) > 1:
        block(
            _Action.ASK,
            "multiple_samples",
            f"the snapshot holds {len(plan.sample_ids)} samples: one isolate per run "
            "(choose one or split the data)",
        )
    else:
        reasons.append(f"single sample {plan.sample_ids[0]}")

    # 3. Organism and envelope (D4, conditions 4 and 6).
    if plan.envelope is Envelope.ECOLI_WGS_VALIDATED:
        if not is_ecoli(plan.declared_organism):
            block(
                _Action.REFUSE,
                "organism_outside_validated_envelope",
                "the validated envelope is E. coli only; declared organism is "
                f"{plan.declared_organism!r}",
            )
        else:
            reasons.append("declared organism Escherichia coli")
    else:
        # A validated profile for this organism/ASSAY is the one way past the
        # experimental envelope: a human has already calibrated it and recorded
        # the evidence. The assay must match the plan's data kind -- a WGS
        # profile must never admit an RNA-seq run -- and every other condition
        # below still applies.
        assay = _ASSAY_BY_DATA_KIND.get(plan.data_kind)
        profile = (
            find_profile(policy.profiles, plan.declared_organism, assay)
            if assay is not None
            else None
        )
        # A profile is evidence for one reference: admitting a plan that uses
        # another assembly would extend the validation to data nobody checked.
        plan_reference = f"{plan.reference.organism}/{plan.reference.assembly}"
        reference_mismatch = (
            profile is not None
            and profile.validated
            and bool(profile.reference)
            and _reference_key(profile.reference) != _reference_key(plan_reference)
        )
        if profile is not None and profile.validated and not reference_mismatch:
            reasons.append(
                f"validated envelope profile for {profile.organism}/{profile.assay} "
                f"(owner {profile.owner}, run {profile.known_good_run})"
            )
        elif reference_mismatch and profile is not None:
            block(
                _Action.ASK,
                "profile_reference_mismatch",
                f"the validated profile for {profile.organism} was calibrated on "
                f"{profile.reference}, but the plan uses {plan_reference}: a human must "
                "confirm or re-validate the profile",
            )
        else:
            block(
                _Action.ASK,
                "experimental_envelope",
                "experimental bacterial envelope: one human confirmation is required "
                "before compute",
            )

    # 4. Sequence compatibility (D2, condition 5).
    if plan.sequence_compatibility is SequenceCompatibility.COMPATIBLE:
        reasons.append("sequence compatibility compatible")
    else:
        block(
            _Action.ASK,
            "sequence_compatibility_not_compatible",
            f"sequence compatibility is {plan.sequence_compatibility.value}: "
            "auto requires compatible",
        )

    # 5. Reference axes and role (D3, condition 14/15 of the invariants).
    if plan.reference.origin is ReferenceOrigin.USER:
        block(
            _Action.ASK,
            "user_reference",
            "user-provided reference: experimental path, never auto",
        )
        risks.append("unverified reference")
    else:
        reasons.append("reference origin curated")
    if plan.reference.role is ReferenceRole.NOT_USED:
        risks.append("reference registered but not used")
    if normalize_organism(plan.reference.organism) != normalize_organism(plan.declared_organism):
        block(
            _Action.REFUSE,
            "reference_organism_mismatch",
            f"the reference belongs to {plan.reference.organism}, not to the declared "
            f"{plan.declared_organism}",
        )

    # 6. No required step may be experimental (B4, condition 11).
    experimental = [step.id for step in plan.steps if step.experimental and not step.optional]
    if experimental:
        block(
            _Action.ASK,
            "required_step_experimental",
            "required step(s) are experimental: " + ", ".join(experimental),
        )
    else:
        reasons.append("all required steps are non-experimental")

    # 7. All required preflight checks ran and passed (B5, condition 9).
    passed = {check.check for check in plan.preflight if check.outcome is CheckOutcome.PASS}
    missing = [name for name in plan.required_checks if name not in passed]
    if missing:
        block(
            _Action.ASK,
            "required_preflight_not_passed",
            "required preflight checks were not run and passed: " + ", ".join(missing),
        )
    elif plan.required_checks:
        reasons.append("all required preflight checks passed")

    # 8. Required databases are available and pinned (condition 10).
    unavailable = [database.name for database in plan.databases if not database.available]
    if unavailable:
        block(
            _Action.REFUSE,
            "required_database_missing",
            "required database(s) unavailable: " + ", ".join(unavailable),
        )
    elif plan.databases:
        reasons.append("all required databases available")

    # 9. The acting policy must be the one the plan was built under (condition 12).
    if plan.policy_version != policy.policy_version:
        block(
            _Action.ASK,
            "policy_version_mismatch",
            f"policy version {plan.policy_version} does not match the acting policy "
            f"{policy.policy_version}: re-validation is required",
        )
    else:
        reasons.append(f"policy {plan.policy_version}")

    # 10. Only a corpus-backed sanity profile may feed auto (condition 13).
    if plan.sanity_profile != "corpus_backed_engineering":
        block(
            _Action.ASK,
            "sanity_profile_not_corpus_backed",
            f"sanity profile {plan.sanity_profile!r} is not corpus_backed_engineering: "
            "auto stays off",
        )
    else:
        reasons.append("sanity profile corpus_backed_engineering")

    # 11. An immutable attestation must cover every pinned component (B3, B4).
    if plan.attestation_id is not None:
        if attestation is None:
            block(
                _Action.ASK,
                "attestation_missing",
                f"the plan names attestation {plan.attestation_id} but it is not available",
            )
        elif attestation.revoked:
            block(
                _Action.REFUSE,
                "attestation_revoked",
                f"attestation {attestation.attestation_id} is revoked",
            )
        elif attestation.attestation_id != plan.attestation_id:
            block(
                _Action.ASK,
                "attestation_mismatch",
                f"attestation id mismatch: {attestation.attestation_id} does not cover "
                f"{plan.attestation_id}",
            )
        else:
            mismatches = attestation.covers(plan)
            if mismatches:
                block(
                    _Action.ASK,
                    "attestation_mismatch",
                    "attestation does not cover the plan: " + "; ".join(mismatches),
                )
            else:
                reasons.append(f"attestation {attestation.attestation_id} covers the plan")

    if any(blocker.action is _Action.REFUSE for blocker in blockers):
        action = DecisionAction.REFUSE
        blocked_on: str | None = next(
            blocker.code for blocker in blockers if blocker.action is _Action.REFUSE
        )
    elif blockers:
        action = DecisionAction.ASK
        blocked_on = None
    else:
        action = DecisionAction.AUTO
        blocked_on = None

    tier = (
        ReferenceTier.CURATED
        if plan.reference.origin is ReferenceOrigin.CURATED
        else ReferenceTier.USER_PROVIDED
    )
    return Decision(
        gate="admission",
        action=action,
        reasons=_unique([*reasons, *(blocker.text for blocker in blockers)]),
        risks=_unique(risks),
        policy=policy.policy_version,
        declared_organism=plan.declared_organism,
        sequence_compatibility=plan.sequence_compatibility,
        attestation_id=plan.attestation_id,
        snapshot_id=plan.snapshot_id,
        reference_tier=tier,
        options=_options_for(blockers),
        code=blockers[0].code if blockers else None,
        blocked_on=blocked_on,
    )


def _options_for(blockers: list[_Blocker]) -> list[str]:
    """What a human can do about the first blocker (D10: refusal has options)."""
    if not blockers:
        return []
    code = blockers[0].code
    if code in {"multiple_samples", "no_samples"}:
        return ["isolate one sample and submit a new session", "cancel the session"]
    if code in {
        "required_database_missing",
        "attestation_missing",
        "attestation_mismatch",
        "policy_version_mismatch",
        "sanity_profile_not_corpus_backed",
    }:
        return ["re-validate the bundle or supply the missing database", "cancel the session"]
    if code in {"snapshot_changed", "snapshot_manifest_mismatch"}:
        return ["re-submit with the current data", "cancel the session"]
    return ["review the plan evidence and submit a new session", "cancel the session"]
