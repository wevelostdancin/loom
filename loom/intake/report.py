"""The human-readable profile report (docs/agent-auto.md §3.2).

Deterministic: the same profile and the same measurements produce the same
report. No timestamps, no absolute paths — the report is safe to store as an
artifact and to show to the human.
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from loom.explore.models import DataKind, DataProfile, ReadLayout
from loom.intake.quality import ReadQuality

__all__ = ["Option", "ProfileReport", "Risk", "RiskLevel", "build_report"]

_MIN_READS = 1000
_MIN_Q30 = 0.8
_MAX_DUPLICATION = 0.5


class RiskLevel(StrEnum):
    """How hard a risk blocks the autonomous run."""

    BLOCKING = "blocking"
    WARNING = "warning"
    INFO = "info"


class Risk(BaseModel):
    """One thing the profile found, with the evidence behind it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str
    level: RiskLevel
    message: str
    evidence: dict[str, Any] = Field(default_factory=dict)


class Option(BaseModel):
    """A way to continue that the human can pick after reading the report."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: str
    description: str


class ProfileReport(BaseModel):
    """What the platform understood, what looks wrong, and what it can do."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    data_dir: str
    kind: DataKind
    layout: ReadLayout
    n_samples: int
    read_length: int | None = None
    q30_fraction: float | None = None
    gc_fraction: float | None = None
    duplication: float | None = None
    risks: list[Risk] = Field(default_factory=list)
    options: list[Option] = Field(default_factory=list)
    summary: list[str] = Field(default_factory=list)


def _weighted(values: list[tuple[float, int]]) -> float | None:
    total = sum(weight for _, weight in values)
    if not total:
        return None
    return round(sum(value * weight for value, weight in values) / total, 4)


def build_report(
    profile: DataProfile,
    qualities: Sequence[ReadQuality] = (),
    *,
    min_reads: int = _MIN_READS,
    min_q30: float = _MIN_Q30,
    max_duplication: float = _MAX_DUPLICATION,
) -> ProfileReport:
    """Turn the profile and the read measurements into risks and options."""
    risks: list[Risk] = []
    measured = [item for item in qualities if item.valid]

    for item in qualities:
        if item.valid:
            continue
        code = "empty_input" if item.error == "empty" else "unreadable_input"
        risks.append(
            Risk(
                code=code,
                level=RiskLevel.BLOCKING,
                message=f"{item.path.name}: the file could not be measured",
                evidence={"file": item.path.name, "error": item.error or "unknown"},
            )
        )

    total_reads = sum(item.n_reads_sampled for item in measured)
    if measured and total_reads < min_reads:
        risks.append(
            Risk(
                code="too_few_reads",
                level=RiskLevel.BLOCKING,
                message=f"only {total_reads} reads were sampled; {min_reads} is the floor",
                evidence={"reads": total_reads, "minimum": min_reads},
            )
        )

    adapter_files = [item.path.name for item in measured if item.adapter_hit]
    if adapter_files:
        risks.append(
            Risk(
                code="adapters_present",
                level=RiskLevel.WARNING,
                message="adapter sequence is still in the reads (trim before assembly)",
                evidence={"files": adapter_files},
            )
        )

    q30 = _weighted([(item.q30_fraction or 0.0, item.n_reads_sampled) for item in measured])
    if q30 is not None and q30 < min_q30:
        risks.append(
            Risk(
                code="low_quality",
                level=RiskLevel.WARNING,
                message=f"Q30 fraction {q30:.2f} is below {min_q30:.2f}",
                evidence={"q30_fraction": q30, "minimum": min_q30},
            )
        )

    gc = _weighted([(item.gc_fraction or 0.0, item.n_reads_sampled) for item in measured])
    duplication = _weighted(
        [(item.duplication_estimate or 0.0, item.n_reads_sampled) for item in measured]
    )
    if duplication is not None and duplication > max_duplication:
        risks.append(
            Risk(
                code="high_duplication",
                level=RiskLevel.INFO,
                message=f"duplication estimate {duplication:.2f} is high",
                evidence={"duplication": duplication},
            )
        )

    if profile.n_samples == 0:
        risks.append(
            Risk(
                code="no_samples",
                level=RiskLevel.BLOCKING,
                message="no samples were found in the dataset",
                evidence={},
            )
        )
    elif profile.n_samples > 1:
        risks.append(
            Risk(
                code="mixed_samples",
                level=RiskLevel.WARNING,
                message=f"{profile.n_samples} samples in one session; the platform analyses one isolate",
                evidence={"samples": profile.n_samples},
            )
        )

    if profile.kind is DataKind.UNKNOWN:
        risks.append(
            Risk(
                code="unknown_kind",
                level=RiskLevel.WARNING,
                message="the assay could not be inferred from the data",
                evidence={"files": len(profile.evidence)},
            )
        )

    if profile.layout is ReadLayout.MIXED:
        risks.append(
            Risk(
                code="mixed_layout",
                level=RiskLevel.WARNING,
                message="paired and single-end reads are mixed in one dataset",
                evidence={},
            )
        )

    blocking = [risk for risk in risks if risk.level is RiskLevel.BLOCKING]
    options = [Option(mode="manual", description="review the risks and run step by step")]
    if not blocking:
        options.insert(0, Option(mode="auto", description="run the whole chain unattended"))

    summary = [
        f"{profile.kind.value} data, {profile.layout.value} layout, {profile.n_samples} sample(s)",
    ]
    if measured:
        summary.append(f"{total_reads} reads sampled, read length {profile.read_length or 0}")
        if q30 is not None and gc is not None:
            summary.append(f"Q30 {q30:.2f}, GC {gc:.2f}")
    summary.append(f"blocked by {len(blocking)} risk(s)" if blocking else "no blocking risks")

    return ProfileReport(
        data_dir=Path(profile.data_dir).name,
        kind=profile.kind,
        layout=profile.layout,
        n_samples=profile.n_samples,
        read_length=profile.read_length,
        q30_fraction=q30,
        gc_fraction=gc,
        duplication=duplication,
        risks=risks,
        options=options,
        summary=summary,
    )
