"""Profile artifacts: the machine-readable profile and its evidence (§3.1)."""

from __future__ import annotations

import json
from pathlib import Path

from loom.explore.models import DataKind, DataProfile, ReadLayout
from loom.intake.persist import persist_profile
from loom.intake.quality import ReadQuality
from loom.intake.report import build_report
from loom.provenance.artifacts import LocalStore


def sample_profile() -> DataProfile:
    return DataProfile(
        data_dir="/data/run1",
        kind=DataKind.WGS,
        layout=ReadLayout.PAIRED,
        read_length=150,
        n_samples=1,
        samples=["S1"],
    )


def sample_quality(**overrides) -> ReadQuality:
    fields = dict(
        path=Path("/data/run1/S1_R1.fastq.gz"),
        valid=True,
        n_reads_sampled=1000,
        read_length=150,
        mean_quality=36.0,
        q30_fraction=0.95,
        gc_fraction=0.5,
        adapter_hit=False,
        duplication_estimate=0.05,
    )
    fields.update(overrides)
    return ReadQuality(**fields)


def test_persist_writes_profile_and_evidence(tmp_path: Path) -> None:
    store = LocalStore(tmp_path)
    profile = sample_profile()
    qualities = [sample_quality()]
    report = build_report(profile, qualities)

    profile_key, evidence_key = persist_profile(
        store, "s1", profile=profile, report=report, qualities=qualities
    )

    assert profile_key == "runs/s1/profile.json"
    assert evidence_key == "runs/s1/profile.evidence.json"
    profile_payload = json.loads(store.read_bytes(profile_key))
    evidence_payload = json.loads(store.read_bytes(evidence_key))
    assert profile_payload["report"]["kind"] == "wgs"
    assert evidence_payload["files"][0]["file"] == "S1_R1.fastq.gz"
    assert evidence_payload["files"][0]["q30_fraction"] == 0.95


def test_artifacts_are_deterministic_and_hide_absolute_paths(tmp_path: Path) -> None:
    store = LocalStore(tmp_path)
    profile = sample_profile()
    qualities = [sample_quality()]
    report = build_report(profile, qualities)

    first_key, first_evidence = persist_profile(
        store, "s1", profile=profile, report=report, qualities=qualities
    )
    first = store.read_bytes(first_key)
    first_evidence_bytes = store.read_bytes(first_evidence)
    persist_profile(store, "s1", profile=profile, report=report, qualities=qualities)

    assert store.read_bytes(first_key) == first
    assert store.read_bytes(first_evidence) == first_evidence_bytes
    assert b"/data/run1" not in first


def test_unreadable_file_is_recorded_with_its_error(tmp_path: Path) -> None:
    store = LocalStore(tmp_path)
    profile = sample_profile()
    qualities = [sample_quality(valid=False, n_reads_sampled=0, error="unreadable")]
    report = build_report(profile, qualities)

    _, evidence_key = persist_profile(
        store, "s1", profile=profile, report=report, qualities=qualities
    )

    entry = json.loads(store.read_bytes(evidence_key))["files"][0]
    assert entry["error"] == "unreadable"
    assert entry["reads"] == 0
