"""The human-readable profile report (docs/agent-auto.md §3.2)."""

from __future__ import annotations

from pathlib import Path

from loom.explore.models import DataKind, DataProfile, ReadLayout
from loom.intake.quality import ReadQuality
from loom.intake.report import RiskLevel, build_report


def profile(**overrides) -> DataProfile:
    fields = dict(
        data_dir="/data/run1",
        kind=DataKind.WGS,
        layout=ReadLayout.PAIRED,
        read_length=150,
        n_samples=1,
        samples=["S1"],
    )
    fields.update(overrides)
    return DataProfile(**fields)


def quality(**overrides) -> ReadQuality:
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


def codes(report) -> set[str]:
    return {risk.code for risk in report.risks}


def test_healthy_paired_dataset_offers_both_modes() -> None:
    report = build_report(profile(), [quality()])

    assert not [risk for risk in report.risks if risk.level is RiskLevel.BLOCKING]
    assert {option.mode for option in report.options} == {"auto", "manual"}
    assert report.kind is DataKind.WGS
    assert report.n_samples == 1


def test_too_few_reads_blocks_auto() -> None:
    report = build_report(profile(), [quality(n_reads_sampled=12)])

    risk = next(risk for risk in report.risks if risk.code == "too_few_reads")
    assert risk.level is RiskLevel.BLOCKING
    assert risk.evidence["reads"] == 12
    assert {option.mode for option in report.options} == {"manual"}


def test_unknown_kind_and_mixed_samples_are_reported() -> None:
    report = build_report(
        profile(kind=DataKind.UNKNOWN, n_samples=3, samples=["A", "B", "C"]),
        [quality(), quality(path=Path("/data/run1/B_R1.fastq.gz"))],
    )

    assert "unknown_kind" in codes(report)
    assert "mixed_samples" in codes(report)


def test_low_q30_and_adapters_are_warnings() -> None:
    report = build_report(profile(), [quality(q30_fraction=0.4, adapter_hit=True)])

    levels = {risk.code: risk.level for risk in report.risks}
    assert levels["low_quality"] is RiskLevel.WARNING
    assert levels["adapters_present"] is RiskLevel.WARNING


def test_unreadable_input_is_blocking() -> None:
    report = build_report(
        profile(),
        [quality(valid=False, n_reads_sampled=0, error="unreadable")],
    )

    assert "unreadable_input" in codes(report)
    assert {option.mode for option in report.options} == {"manual"}


def test_report_is_deterministic_and_has_no_absolute_paths() -> None:
    first = build_report(profile(), [quality()])
    second = build_report(profile(), [quality()])

    assert first.model_dump() == second.model_dump()
    assert "/data/run1" not in first.model_dump_json()
