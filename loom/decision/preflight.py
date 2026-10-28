"""Refusal before any compute: data that cannot be analysed at all (D6).

The full admission gate needs an ExecutionPlan, a chain and an attestation
(loom.decision.gate). This narrower check runs first, on the snapshot alone:
when the folder has no readable reads there is no acceptable plan to build, so
the session is refused before any heavy work. It never asks and never
auto-runs — it only protects the terminal "nothing to analyse" case.
"""

from __future__ import annotations

from loom.decision.gate import POLICY_NAME
from loom.explore.models import DataProfile, Decision, DecisionAction
from loom.intake.snapshot import DatasetSnapshot

__all__ = ["refuse_unless_analysable"]


def refuse_unless_analysable(snapshot: DatasetSnapshot, profile: DataProfile) -> Decision | None:
    """Return a terminal refusal when the data cannot be analysed, else None."""
    blockers = set(snapshot.blockers) | set(profile.blockers)
    if "no_fastq" in blockers:
        return _refuse(
            "no_reads",
            "no FASTQ reads were found in the folder: there is nothing to analyse",
            snapshot,
        )
    if "empty_fastq" in blockers:
        return _refuse("empty_reads", "the FASTQ files are empty", snapshot)
    if "unreadable_fastq" in blockers:
        return _refuse(
            "unreadable_reads",
            "the FASTQ files could not be read as valid records",
            snapshot,
        )
    if "orphan_mates" in blockers:
        return _refuse(
            "orphan_reads",
            "the read pairs are incomplete: a mate is missing",
            snapshot,
        )
    if not snapshot.sample_ids:
        return _refuse("no_samples", "the snapshot contains no sample", snapshot)
    return None


_OPTIONS = (
    "fix the reads or the reference and submit a new session",
    "cancel the session",
)


def _refuse(code: str, text: str, snapshot: DatasetSnapshot) -> Decision:
    return Decision(
        gate="admission",
        action=DecisionAction.REFUSE,
        reasons=[text],
        options=list(_OPTIONS),
        policy=POLICY_NAME,
        snapshot_id=snapshot.snapshot_id,
        blocked_on=code,
    )
