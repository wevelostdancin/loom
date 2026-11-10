"""Admission before any compute: refuse or ask about unusable data (D6).

This is the last survivor of the pilot decision layer. It runs on the snapshot
and the profile alone, before any heavy work:

- refuse when there is nothing to analyse (empty or unreadable files, missing
  mates, no sample);
- ask when a human can fix the ambiguity (several samples, mixed layout).

A folder of reads is not the only analysable dataset: genomes, alignments,
variants and matrices are first-class inputs too. The caller therefore says
whether the folder holds such data (``has_other_data``), and a dataset without
FASTQ is then not refused -- the agent inspects it and decides what to run.
"""

from __future__ import annotations

from loom.explore.models import POLICY_VERSION, DataProfile, Decision, DecisionAction
from loom.intake.snapshot import DatasetSnapshot

__all__ = ["admission_decision"]

_REFUSAL_OPTIONS = (
    "fix the reads or the reference and submit a new session",
    "cancel the session",
)


def admission_decision(
    snapshot: DatasetSnapshot,
    profile: DataProfile,
    *,
    has_other_data: bool = False,
) -> Decision | None:
    """Return a refusal, an ask, or None when the run may proceed.

    Args:
        snapshot: The durable snapshot of the input folder.
        profile: What the profiler understood about the dataset.
        has_other_data: True when the folder holds analysable non-FASTQ data
            (genomes, alignments, variants, annotations, matrices). Such a
            dataset is not "nothing to analyse": the absence of reads is a
            fact about the assay, not a refusal.

    """
    blockers = set(snapshot.blockers) | set(profile.blockers)
    if "no_fastq" in blockers and not has_other_data:
        return _decision(
            DecisionAction.REFUSE,
            "no_reads",
            "no FASTQ reads or other analysable data were found in the folder: "
            "there is nothing to analyse",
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
    if not snapshot.sample_ids and not has_other_data:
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
        policy=POLICY_VERSION,
        snapshot_id=snapshot.snapshot_id,
        code=code,
        blocked_on=code if action is DecisionAction.REFUSE else None,
    )
