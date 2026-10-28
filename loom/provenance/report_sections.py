"""Five deterministic sections of an explore report (docs/pilot.md D8).

Every number rendered here comes from a typed model (DataProfile, Decision,
ReferenceChoice, ChainSpec, Verification). The LLM never produces them; a
reader can trace each line to a fact stored on the session.
"""

from __future__ import annotations

from pathlib import Path

from loom.explore.models import (
    ChainSpec,
    DataProfile,
    Decision,
    DecisionAction,
    ReferenceChoice,
    Verification,
    VerificationStatus,
)

__all__ = ["render_explore_report"]

_TRUST_LABEL = {
    VerificationStatus.PASS: "execution completed · required checks passed",
    VerificationStatus.WARN: "completed with caveats",
    VerificationStatus.REVIEW: "needs review",
}

_STATUS_LABEL = {
    VerificationStatus.PASS: "прошло самопроверку",
    VerificationStatus.WARN: "есть предупреждения",
    VerificationStatus.REVIEW: "нужна проверка человеком",
}


def _fmt(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:g}"


def _trust_label(verification: Verification | None) -> str:
    """Trust label of the run: honest about whether verification ran at all."""
    if verification is None:
        return "verification not run"
    return _TRUST_LABEL[verification.status]


def _data_section(profile: DataProfile) -> list[str]:
    lines = [
        "## What I understood about the data",
        "",
        f"- directory: {Path(profile.data_dir).name}",
        f"- kind: {profile.kind.value}; layout: {profile.layout.value}; "
        f"read length: {profile.read_length or 'n/a'}; samples: {profile.n_samples}",
    ]
    if profile.samplesheet:
        lines.append(f"- samplesheet: {Path(profile.samplesheet).name}")
    if profile.samples:
        lines.append("- samples: " + ", ".join(profile.samples[:12]))
    if profile.organism_matches:
        lines.extend(
            [
                "",
                "| organism | assembly | confidence | margin | method |",
                "|---|---|---:|---:|---|",
            ]
        )
        for match in profile.organism_matches:
            lines.append(
                f"| {match.organism} | {match.assembly} | {match.confidence:.2f} | "
                f"{match.margin:.2f} | {match.method} |"
            )
        top = profile.organism_matches[0]
        lines.extend(
            [
                "",
                f"Closest panel match: {top.organism} {top.assembly} "
                f"({top.confidence:.0%}, margin {top.margin:.0%}).",
            ]
        )
    else:
        lines.extend(["", "No panel match: the organism was not identified from the data."])
    if profile.evidence:
        lines.extend(["", "Evidence:"])
        lines.extend(f"- {item.source}: {item.detail}" for item in profile.evidence[:20])
    if profile.blockers:
        lines.extend(["", "Blockers: " + ", ".join(profile.blockers)])
    return lines


def _decision_section(decision: Decision) -> list[str]:
    lines = [
        "## Decision",
        "",
        f"- gate: {decision.gate}",
        f"- action: {decision.action.value} (policy {decision.policy})",
    ]
    if decision.declared_organism:
        lines.append(f"- declared organism: {decision.declared_organism}")
    if decision.sequence_compatibility is not None:
        lines.append(f"- sequence compatibility: {decision.sequence_compatibility.value}")
    if decision.attestation_id:
        lines.append(f"- attestation: {decision.attestation_id}")
    if decision.snapshot_id:
        lines.append(f"- snapshot: {decision.snapshot_id}")
    if decision.reference_tier is not None:
        lines.append(f"- reference tier: {decision.reference_tier.value}")
    if decision.blocked_on:
        lines.append(f"- blocked on: {decision.blocked_on}")
    if decision.approved_by:
        lines.append(f"- approved by: {decision.approved_by}")
    lines.extend(["", "Reasons:"])
    lines.extend(f"- {reason}" for reason in decision.reasons)
    if decision.options:
        lines.extend(["", "Options:"])
        lines.extend(f"- {option}" for option in decision.options)
    if decision.risks:
        lines.extend(["", "Risks:"])
        lines.extend(f"- {risk}" for risk in decision.risks)
    if decision.action is DecisionAction.REFUSE:
        lines.extend(["", "No pipeline was run for this session."])
    return lines


def _reference_chain_section(
    reference: ReferenceChoice | None, chain: ChainSpec | None
) -> list[str]:
    lines = ["## Chain and reference", ""]
    if reference is None:
        lines.append("- reference: none")
    else:
        hash_text = reference.sha256 or "not computed"
        lines.extend(
            [
                f"- reference: {reference.organism} {reference.assembly} "
                f"({reference.source}, {reference.source_release})",
                f"- tier: {reference.tier.value}; verified: {reference.verified}; "
                f"sha256: {hash_text}",
            ]
        )
    if chain is None:
        lines.append("- chain: none")
    else:
        lines.append(f"- chain: {chain.id} ({chain.data_kind.value})")
        for index, step in enumerate(chain.steps, start=1):
            optional = " (optional)" if step.optional else ""
            lines.append(f"  {index}. {step.pipeline}{optional}")
    return lines


def _verification_section(verification: Verification | None) -> list[str]:
    lines = ["## Self-check", ""]
    if verification is None:
        lines.extend(["Not run."])
        return lines
    lines.append(f"{verification.status.value} — {_STATUS_LABEL[verification.status]}")
    if verification.checks:
        lines.extend(["", "| check | value | expected | status |", "|---|---:|---|---|"])
        for check in verification.checks:
            expected = f"[{_fmt(check.range[0])}, {_fmt(check.range[1])}]" if check.range else "n/a"
            lines.append(
                f"| {check.check} | {_fmt(check.value)} | {expected} | {check.status.value} |"
            )
    if verification.not_checked:
        lines.extend(["", "Not checked: " + ", ".join(verification.not_checked)])
    return lines


def _limits_section(
    profile: DataProfile,
    decision: Decision,
    reference: ReferenceChoice | None,
    verification: Verification | None,
) -> list[str]:
    lines = ["## Applicability limits", ""]
    tier_note = {
        "curated": "curated pack: reference and indexes were reviewed",
        "curated_default_assembly": "default assembly of a curated species",
        "relative_genus": "reference of a relative species: results are less precise",
        "tofu": "reference downloaded on first use: hash recorded, not cross-checked",
        "user_provided": "reference supplied by the user: formats and contig names checked",
    }
    if reference is None:
        lines.append("- no reference was used")
    else:
        lines.append(
            f"- reference tier: {tier_note.get(reference.tier.value, reference.tier.value)}"
        )
    if decision.risks:
        lines.extend(f"- {risk}" for risk in decision.risks)
    if profile.blockers:
        lines.extend(f"- blocker: {blocker}" for blocker in profile.blockers)
    if verification is not None and verification.not_checked:
        lines.append("- not measured: " + ", ".join(verification.not_checked))
    if len(lines) == 2:
        lines.append("- none recorded")
    return lines


def render_explore_report(
    *,
    session_id: str,
    profile: DataProfile,
    decision: Decision,
    reference: ReferenceChoice | None = None,
    chain: ChainSpec | None = None,
    verification: Verification | None = None,
) -> str:
    """Render the five explore report sections as Markdown."""
    lines = [
        "# Loom explore report",
        "",
        f"- session: {session_id}",
        f"- trust label: {_trust_label(verification)} · not a reproducibility verdict",
        "",
    ]
    lines.extend(_data_section(profile))
    lines.append("")
    lines.extend(_decision_section(decision))
    lines.append("")
    lines.extend(_reference_chain_section(reference, chain))
    lines.append("")
    lines.extend(_verification_section(verification))
    lines.append("")
    lines.extend(_limits_section(profile, decision, reference, verification))
    lines.append("")
    return "\n".join(lines)
