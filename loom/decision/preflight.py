"""Admission before any compute: refuse or ask about unusable data (D6).

The full admission gate needs an ExecutionPlan, a chain and an attestation
(loom.decision.gate). This narrower check runs first, on the snapshot and the
profile alone:

- refuse when there is nothing to analyse (no reads, empty or unreadable files,
  missing mates, no sample);
- ask when a human can fix the ambiguity (several samples, mixed layout) before
  any heavy work starts.

It never auto-runs: auto requires a plan, which needs a curated chain and an
attestation. The ask loop is honest: approving re-runs this check on the
current folder, so the human has actually to fix the data.
"""

from __future__ import annotations

from loom.decision.gate import POLICY_NAME
from loom.explore.models import DataProfile, Decision, DecisionAction
from loom.intake.snapshot import DatasetSnapshot

__all__ = ["admission_decision"]

_REFUSAL_OPTIONS = (
    "fix the reads or the reference and submit a new session",
    "cancel the session",
)


def admission_decision(snapshot: DatasetSnapshot, profile: DataProfile) -> Decision | None:
    """Return a refusal, an ask, or None when the run may proceed."""
    blockers = set(snapshot.blockers) | set(profile.blockers)
    if "no_fastq" in blockers:
        return _decision(
            DecisionAction.REFUSE,
            "no_reads",
            "no FASTQ reads were found in the folder: there is nothing to analyse",
            snapshot,
        )
    if "empty_fastq" in blockers:
        return _decision(
            DecisionAction.REFUSE,
            "empty_reads",
            "the FASTQ files are empty",
            snapshot,
        )
    if "unreadable_fastq" in blockers:
        return _decision(
            DecisionAction.REFUSE,
            "unreadable_reads",
            "the FASTQ files could not be read as valid records",
            snapshot,
        )
    if "orphan_mates" in blockers:
        return _decision(
            DecisionAction.REFUSE,
            "orphan_reads",
            "the read pairs are incomplete: a mate is missing",
            snapshot,
        )
    if not snapshot.sample_ids:
        return _decision(
            DecisionAction.REFUSE,
            "no_samples",
            "the snapshot contains no sample",
            snapshot,
        )
    if len(snapshot.sample_ids) > 1:
        return _decision(
            DecisionAction.ASK,
            "multiple_samples",
            f"the folder holds {len(snapshot.sample_ids)} samples: one isolate per run",
            snapshot,
            options=(
                "isolate one sample and confirm to re-check the folder",
                "cancel the session",
            ),
        )
    if "mixed_layout" in blockers:
        return _decision(
            DecisionAction.ASK,
            "mixed_layout",
            "single-end and paired-end reads are mixed: provide a samplesheet or one layout",
            snapshot,
            options=(
                "fix the layout or provide a samplesheet and confirm to re-check the folder",
                "cancel the session",
            ),
        )
    return None


def _decision(
    action: DecisionAction,
    code: str,
    text: str,
    snapshot: DatasetSnapshot,
    *,
    options: tuple[str, ...] = _REFUSAL_OPTIONS,
) -> Decision:
    return Decision(
        gate="admission",
        action=action,
        reasons=[text],
        options=list(options),
        policy=POLICY_NAME,
        snapshot_id=snapshot.snapshot_id,
        code=code,
        blocked_on=code if action is DecisionAction.REFUSE else None,
    )
