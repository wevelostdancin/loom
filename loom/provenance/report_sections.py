"""Five deterministic sections of an explore report (docs/pilot.md D8).

Every number rendered here comes from a typed model (DataProfile, Decision,
ReferenceChoice, ChainSpec, Verification). The LLM never produces them; a
reader can trace each line to a fact stored on the session.

``render_research_report`` is the Explore research report (spec §10): it reads
only typed corpus entities, so each synthesis statement maps to a claim marker,
a paper, a locator and the quote, and each number maps to the artifact that
produced it and the journal step that recorded the run.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from loom.corpus.models import CorpusEntity
from loom.explore.models import (
    ChainSpec,
    DataProfile,
    Decision,
    DecisionAction,
    ReferenceChoice,
    Verification,
    VerificationStatus,
)

__all__ = ["render_explore_report", "render_research_report"]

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


def _identifiers(payload: Mapping[str, Any]) -> list[str]:
    """The publication identifiers a paper carries, in a stable order."""
    identifiers: list[str] = []
    for key, label in (("pmid", "PMID"), ("pmcid", "PMCID"), ("doi", "DOI")):
        value = payload.get(key)
        if value:
            identifiers.append(f"{label} {value}")
    return identifiers


def _paper_citation(payload: Mapping[str, Any]) -> str:
    """``Paper "Title" (PMID 123456)`` — the citable form of one paper."""
    title = str(payload.get("title") or "(untitled)")
    identifiers = "; ".join(_identifiers(payload)) or "no identifier"
    return f'Paper "{title}" ({identifiers})'


def _authors(payload: Mapping[str, Any]) -> str:
    raw = payload.get("authors") or ()
    authors = [str(author) for author in raw]
    if not authors:
        return ""
    listed = ", ".join(authors[:3])
    return f"{listed} et al." if len(authors) > 3 else listed


def _read_paper_line(paper: CorpusEntity) -> str:
    payload = paper.payload
    title = str(payload.get("title") or "(untitled)")
    year = payload.get("year")
    line = f'- "{title}"' + (f" ({year})" if year else "")
    identifiers = "; ".join(_identifiers(payload)) or "no identifier"
    authors = _authors(payload)
    return f"{line} — {identifiers}" + (f" — {authors}" if authors else "")


def _artifact_digests(
    corpus: Sequence[CorpusEntity], artifacts: Sequence[Mapping[str, Any]]
) -> dict[str, str]:
    """Artifact path → sha256, from the corpus algorithms and the caller's list."""
    digests: dict[str, str] = {}
    for entity in corpus:
        if entity.kind != "algorithm":
            continue
        path, sha = entity.payload.get("artifact_path"), entity.payload.get("sha256")
        if path and sha:
            digests.setdefault(str(path), str(sha))
    for entry in artifacts:
        path, sha = entry.get("path"), entry.get("sha256")
        if path and sha:
            digests[str(path)] = str(sha)
    return digests


def _journal_steps(journal_steps: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Artifact path → the first journal step that recorded it."""
    steps: dict[str, int] = {}
    for row in journal_steps:
        seq = row.get("seq")
        if seq is None:
            continue
        recorded = row.get("artifacts") or ()
        if isinstance(recorded, str):
            try:
                recorded = json.loads(recorded)
            except json.JSONDecodeError:
                recorded = ()
        for path in recorded:
            steps.setdefault(str(path), int(seq))
    return steps


def _number_reference(
    payload: Mapping[str, Any],
    digests: Mapping[str, str],
    steps: Mapping[str, int],
) -> str:
    """The run + artifact + sha256 + journal step a note's numbers came from.

    A note may be attached with a run id alone (``corpus.service`` accepts it):
    that run is the provenance of its numbers, so the reference never reports
    it as unrecorded.
    """
    raw_run = payload.get("run_id")
    run = str(raw_run) if raw_run else ""
    raw_path = payload.get("artifact_path")
    path = str(raw_path) if raw_path else ""
    sha = digests.get(path) if path else ""
    step = steps.get(path) if path else None
    parts = [f"run {run}"] if run else []
    if path:
        parts.append(f"artifact {path} sha256 {sha or 'not recorded'}")
        parts.append(f"journal step {step if step is not None else 'not recorded'}")
    if not parts:
        return "[run not recorded; artifact not recorded; journal step not recorded]"
    return "[" + "; ".join(parts) + "]"


def _algorithm_line(payload: Mapping[str, Any], digests: Mapping[str, str]) -> str:
    name = str(payload.get("name") or "(unnamed)")
    description = str(payload.get("description") or "")
    raw_path = payload.get("artifact_path")
    path = str(raw_path) if raw_path else ""
    sha = payload.get("sha256") or (digests.get(path) if path else "")
    line = f"- {name}"
    if description:
        line += f": {description}"
    return f"{line} (artifact {path or 'not recorded'}; sha256 {sha or 'not recorded'})"


def render_research_report(
    *,
    session_id: str,
    question: str,
    corpus: Sequence[CorpusEntity],
    artifacts: Sequence[Mapping[str, Any]] = (),
    journal_steps: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Render the seven Explore research report sections as Markdown (spec §10).

    Args:
        session_id: Session the report belongs to.
        question: The research question the session pursued.
        corpus: Typed corpus entities attached by the session, in insertion
            order — the report never invents an entity that is not here.
        artifacts: Artifact records (``path`` + ``sha256``) a number can point
            at; corpus algorithms are a fallback digest source.
        journal_steps: Session journal rows (``seq`` + ``artifacts``) that map
            an artifact to the step that produced it.

    Returns:
        Markdown text; a claim that is not in the corpus is never cited, and a
        number whose artifact or step is unknown says so instead of guessing.

    """
    papers = [entity for entity in corpus if entity.kind == "paper"]
    claims = [entity for entity in corpus if entity.kind == "claim"]
    hypotheses = [entity for entity in corpus if entity.kind == "hypothesis"]
    experiments = [entity for entity in corpus if entity.kind == "experiment_note"]
    algorithms = [entity for entity in corpus if entity.kind == "algorithm"]
    papers_by_id = {entity.id: entity for entity in papers}
    digests = _artifact_digests(corpus, artifacts)
    steps = _journal_steps(journal_steps)

    lines = [
        "# Loom research report",
        "",
        f"- session: {session_id}",
        "- trust label: research notes only · not a reproducibility verdict",
        "",
        "## Вопрос",
        "",
        question.strip() or "No question was recorded for this session.",
        "",
        "## Что прочитано",
        "",
    ]
    if papers:
        lines.extend(_read_paper_line(paper) for paper in papers)
    else:
        lines.append("No papers were read in this session.")
    lines.extend(["", "## Синтез", ""])
    if claims:
        lines.extend(
            f"- [C{index}] {entity.payload.get('text') or '(no claim text)'}"
            for index, entity in enumerate(claims, start=1)
        )
    else:
        lines.append("No claims are attached to this session yet.")
    lines.extend(["", "## Гипотезы", ""])
    if hypotheses:
        lines.extend(
            f"- [{entity.payload.get('status') or 'open'}]"
            f" {entity.payload.get('text') or '(no hypothesis text)'}"
            for entity in hypotheses
        )
    else:
        lines.append("No hypotheses were recorded.")
    lines.extend(["", "## Эксперименты", ""])
    if experiments:
        lines.extend(
            f"- {entity.payload.get('text') or '(no observation text)'}"
            f" {_number_reference(entity.payload, digests, steps)}"
            for entity in experiments
        )
    else:
        lines.append("No experiments were run.")
    lines.extend(["", "## Алгоритмы", ""])
    if algorithms:
        lines.extend(_algorithm_line(entity.payload, digests) for entity in algorithms)
    else:
        lines.append("No algorithms were written.")
    lines.extend(["", "## Источники", ""])
    if claims:
        for index, claim in enumerate(claims, start=1):
            payload = claim.payload
            paper = papers_by_id.get(str(payload.get("paper_id") or ""))
            source = (
                _paper_citation(paper.payload)
                if paper is not None
                else f"Paper {payload.get('paper_id') or '(no paper id)'} (not in this corpus)"
            )
            locator = payload.get("locator") or "no locator"
            quote = payload.get("quote") or ""
            lines.append(f'- C{index} → {source} + locator "{locator}" + quote "{quote}"')
    else:
        lines.append("No claims to cite.")
    lines.append("")
    return "\n".join(lines)
