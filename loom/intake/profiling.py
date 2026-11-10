"""One deterministic call that profiles a dataset before any compute (§3.1).

Discovery and profiling already live in this package; this module composes them
into the single step the session runner calls, and persists the artifacts.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from loom.explore.models import DataProfile
from loom.intake.discover import discover_dataset
from loom.intake.inspection import inspect_files, inspection_paths
from loom.intake.persist import persist_profile
from loom.intake.profile import build_profile
from loom.intake.quality import ReadQuality, measure_reads
from loom.intake.report import ProfileReport, build_report
from loom.provenance.artifacts import ArtifactStore

__all__ = ["MAX_PROBED_FILES", "SessionProfile", "profile_dataset"]

#: A dataset may hold dozens of files; the profile samples the first ones in
#: name order so a 10 GB folder costs seconds, not minutes.
MAX_PROBED_FILES = 12


@dataclass(frozen=True)
class SessionProfile:
    """Everything one profiling pass produced, ready for facts and the UI."""

    profile: DataProfile
    report: ProfileReport
    qualities: tuple[ReadQuality, ...] = ()
    artifacts: tuple[str, ...] = ()


def profile_dataset(
    data_dir: str | Path,
    *,
    task_text: str | None = None,
    session_id: str | None = None,
    artifact_store: ArtifactStore | None = None,
    sample_reads: int = 1000,
) -> SessionProfile:
    """Profile a folder: kind/layout/samples, read quality and the report.

    Artifacts are written only when both a session and a store are given: the
    same function serves the runner and read-only callers.
    """
    files = discover_dataset(data_dir)
    # One header pass: the profile keeps the structure as evidence and the
    # report turns a contig naming mismatch into a risk.
    inspection = inspect_files(inspection_paths(files))
    profile = build_profile(data_dir, task_text=task_text, inspection=inspection)
    qualities = tuple(
        measure_reads(path, sample_reads=sample_reads) for path in files.fastqs[:MAX_PROBED_FILES]
    )
    report = build_report(profile, qualities, inspection=inspection)
    artifacts: tuple[str, ...] = ()
    if session_id is not None and artifact_store is not None:
        artifacts = persist_profile(
            artifact_store,
            session_id,
            profile=profile,
            report=report,
            qualities=qualities,
        )
    return SessionProfile(profile=profile, qualities=qualities, report=report, artifacts=artifacts)
