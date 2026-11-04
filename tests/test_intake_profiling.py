"""Dataset profiling: profile + quality + report + artifacts (spec §3.1)."""

from __future__ import annotations

import gzip
from pathlib import Path

from loom.intake.profiling import profile_dataset
from loom.provenance.artifacts import LocalStore


def write_pair(root: Path, sample: str = "S1", reads: int = 600) -> None:
    for mate in (1, 2):
        text = "".join(f"@r{index}/{mate}\nACGTACGTAC\n+\nIIIIIIIIII\n" for index in range(reads))
        (root / f"{sample}_R{mate}.fastq.gz").write_bytes(gzip.compress(text.encode("utf-8")))


def test_profile_dataset_builds_report_from_a_fastq_pair(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    write_pair(data)
    artifacts = LocalStore(tmp_path / "runs")

    result = profile_dataset(
        data, task_text="wgs full cycle", session_id="s1", artifact_store=artifacts
    )

    assert result.profile.n_samples == 1
    assert result.profile.read_length == 10
    assert [risk for risk in result.report.risks if risk.level.value == "blocking"] == []
    assert {option.mode for option in result.report.options} == {"auto", "manual"}
    assert len(result.artifacts) == 2
    assert all(artifacts.exists(key) for key in result.artifacts)


def test_profile_dataset_without_a_store_skips_artifacts(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    write_pair(data)

    result = profile_dataset(data)

    assert result.artifacts == ()
    assert result.report.data_dir == "data"
