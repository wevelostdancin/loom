"""The human-readable profile report (docs/agent-auto.md §3.2)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from loom.explore.models import DataKind, DataProfile, ReadLayout
from loom.intake.inspection import inspect_files
from loom.intake.profile import build_profile, build_universal_profile
from loom.intake.profiling import profile_dataset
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


def write_fasta(path: Path, contigs: list[str]) -> None:
    path.write_text(
        "".join(f">{name} description\nACGTACGT\n" for name in contigs),
        encoding="utf-8",
    )


def write_gtf(path: Path, seqids: list[str]) -> None:
    path.write_text(
        "".join(
            f'{seqid}\tensembl\tgene\t1\t8\t.\t+\t.\tgene_id "g{index}";\n'
            for index, seqid in enumerate(seqids)
        ),
        encoding="utf-8",
    )


def write_vcf(path: Path, contigs: list[str], rows: list[str]) -> None:
    header = ["##fileformat=VCFv4.2"]
    header.extend(f"##contig=<ID={name},length=1000>" for name in contigs)
    header.append("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO")
    body = [f"{chrom}\t10\t.\tA\tT\t.\tPASS\t." for chrom in rows]
    path.write_text("\n".join([*header, *body]) + "\n", encoding="utf-8")


def report_for(dataset: Path):
    """The report the session runner would build for a folder."""
    inspection = inspect_files(sorted(dataset.iterdir()))
    return build_report(profile(data_dir=str(dataset)), [quality()], inspection=inspection)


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


def test_unknown_kind_and_multiple_samples_are_reported() -> None:
    report = build_report(
        profile(kind=DataKind.UNKNOWN, n_samples=3, samples=["A", "B", "C"]),
        [quality(), quality(path=Path("/data/run1/B_R1.fastq.gz"))],
    )

    assert "unknown_kind" in codes(report)
    assert "multiple_samples" in codes(report)


def test_a_cohort_is_information_and_never_blocks_the_autonomous_run() -> None:
    """Several samples are the normal shape of an experiment, not a defect."""
    report = build_report(
        profile(n_samples=4, samples=["A", "B", "C", "D"]),
        [quality(), quality(path=Path("/data/run1/B_R1.fastq.gz"))],
    )

    risk = next(risk for risk in report.risks if risk.code == "multiple_samples")
    assert risk.level is RiskLevel.INFO
    assert risk.level is not RiskLevel.BLOCKING
    assert {option.mode for option in report.options} == {"auto", "manual"}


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


# --- bio-format inspection: contigs, samples, matrices -----------------------


def test_a_chr1_vs_1_naming_mismatch_is_a_warning_with_the_names(tmp_path: Path) -> None:
    """The genome says chr1, the annotation says 1: the run would fail inside."""
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_fasta(dataset / "genome.fasta", ["chr1", "chr2"])
    write_gtf(dataset / "genes.gtf", ["1", "2"])

    report = report_for(dataset)

    risk = next(risk for risk in report.risks if risk.code == "contig_naming_mismatch")
    assert risk.level is RiskLevel.WARNING
    assert "genome.fasta" in risk.message and "genes.gtf" in risk.message
    assert risk.evidence["sources"]["genome.fasta"]["contigs"] == ["chr1", "chr2"]
    assert risk.evidence["sources"]["genes.gtf"]["contigs"] == ["1", "2"]
    assert risk.evidence["pairs"][0]["renames"] == {"chr1": "1", "chr2": "2"}
    # A warning must not take the autonomous path away from the agent.
    assert {option.mode for option in report.options} == {"auto", "manual"}


def test_matching_contig_names_raise_no_false_risk(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_fasta(dataset / "genome.fasta", ["chr1", "chr2"])
    write_gtf(dataset / "genes.gtf", ["chr1", "chr2"])
    write_vcf(dataset / "calls.vcf", ["chr1", "chr2"], ["chr1", "chr2"])

    report = report_for(dataset)

    assert "contig_naming_mismatch" not in codes(report)
    assert report.formats
    assert any("genome.fasta" in line for line in report.formats)
    assert any("calls.vcf" in line for line in report.formats)


def test_a_vcf_on_a_subset_of_the_contigs_is_not_a_mismatch(tmp_path: Path) -> None:
    """Variants on one chromosome of a many-contig genome are the normal case."""
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_fasta(dataset / "genome.fasta", ["chr1", "chr2", "chr3"])
    write_vcf(dataset / "calls.vcf", ["chr1"], ["chr1"])

    assert "contig_naming_mismatch" not in codes(report_for(dataset))


def test_two_genomes_in_one_folder_are_not_a_naming_mismatch(tmp_path: Path) -> None:
    """A host genome and a plasmid legitimately have different contig sets."""
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_fasta(dataset / "host.fasta", ["chr1", "chr2"])
    write_fasta(dataset / "plasmid.fasta", ["p1", "p2"])

    assert "contig_naming_mismatch" not in codes(report_for(dataset))


def test_disjoint_names_are_reported_as_different_assemblies(tmp_path: Path) -> None:
    """An accession-based FASTA and a chromosome-named annotation cannot line up."""
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_fasta(dataset / "genome.fasta", ["NC_000001.11"])
    write_gtf(dataset / "genes.gtf", ["chr1"])

    risk = next(risk for risk in report_for(dataset).risks if risk.code == "contig_naming_mismatch")

    assert risk.evidence["pairs"][0]["kind"] == "disjoint"
    assert "share no contig names" in risk.message
    assert risk.evidence["sources"]["genome.fasta"]["contigs"] == ["NC_000001.11"]


def test_vcf_header_contigs_are_read_without_variant_rows(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_vcf(dataset / "empty.vcf", ["chr1", "chr2"], [])
    write_fasta(dataset / "genome.fasta", ["1", "2"])

    inspection = inspect_files(sorted(dataset.iterdir()))
    names = inspection.contig_names()

    assert names["empty.vcf"] == ["chr1", "chr2"]
    assert "contig_naming_mismatch" in codes(report_for(dataset))


def test_bam_references_are_compared_with_the_genome(tmp_path: Path) -> None:
    pysam = pytest.importorskip("pysam")
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_fasta(dataset / "genome.fasta", ["1", "2"])
    header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": "chr1", "LN": 1000}]}
    with pysam.AlignmentFile(str(dataset / "aln.bam"), "wb", header=header):
        pass

    inspection = inspect_files(sorted(dataset.iterdir()))

    assert inspection.contig_names()["aln.bam"] == ["chr1"]
    risk = next(risk for risk in report_for(dataset).risks if risk.code == "contig_naming_mismatch")
    assert risk.evidence["pairs"][0]["renames"] == {"1": "chr1"}


def test_broken_and_unreadable_files_are_skipped_not_raised(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_fasta(dataset / "genome.fasta", ["chr1"])
    (dataset / "broken.gtf").write_bytes(b"\x1f\x8b" + b"\x00" * 32)
    (dataset / "broken.bam").write_bytes(b"not a bam")

    inspection = inspect_files(sorted(dataset.iterdir()))
    report = report_for(dataset)

    assert [name for name, _ in inspection.skipped] == ["broken.bam", "broken.gtf"]
    assert "contig_naming_mismatch" not in codes(report)
    assert any("not inspected" in line for line in report.formats)


def test_the_report_hides_absolute_paths_and_stays_deterministic(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_fasta(dataset / "genome.fasta", ["chr1"])
    write_gtf(dataset / "genes.gtf", ["1"])

    first = report_for(dataset)
    second = report_for(dataset)

    assert first.model_dump() == second.model_dump()
    assert str(tmp_path) not in first.model_dump_json()


def test_h5ad_is_detected_and_a_missing_reader_is_not_a_blocker(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "matrix.h5ad").write_bytes(b"\x89HDF\r\n\x1a\n" + b"\x00" * 64)

    inspection = inspect_files(sorted(dataset.iterdir()))
    report = build_report(profile(), [quality()], inspection=inspection)

    assert [name for name, _ in inspection.skipped] == ["matrix.h5ad"]
    assert any("h5ad" in line for line in report.formats)
    universal = build_universal_profile(dataset)
    assert universal["formats"] == {"h5ad": 1}
    assert [summary.path.name for summary in universal["files"]["matrices"]] == ["matrix.h5ad"]
    if importlib.util.find_spec("h5py") is None:
        # No reader is an absent fact, not a defect of the dataset.
        assert universal["blockers"] == []
        assert "contig_naming_mismatch" not in codes(report)


def test_build_profile_puts_the_structure_into_evidence(tmp_path: Path) -> None:
    """The agent reads DataProfile.evidence before it plans the run."""
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_fasta(dataset / "genome.fasta", ["chr1", "chr2"])
    write_gtf(dataset / "genes.gtf", ["chr1"])

    profile_ = build_profile(dataset)

    contigs = [item.detail for item in profile_.evidence if item.source == "contigs"]
    assert contigs == [
        "genome.fasta: fasta, 2 contig(s) chr1, chr2; 16 bp, DNA",
        "genes.gtf: gtf, 1 contig(s) chr1; 1 feature(s), types gene (1)",
    ]
    assert all(str(tmp_path) not in item.detail for item in profile_.evidence)


def test_universal_profile_exposes_contigs_and_the_risk(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_fasta(dataset / "genome.fasta", ["chr1"])
    write_gtf(dataset / "genes.gtf", ["1"])

    universal = build_universal_profile(dataset)

    assert universal["formats"] == {"fasta": 1, "gtf": 1}
    assert universal["inspection"].contig_names() == {"genome.fasta": ["chr1"], "genes.gtf": ["1"]}
    assert [risk["code"] for risk in universal["risks"]] == ["contig_naming_mismatch"]
    assert json.loads(json.dumps(universal["risks"]))[0]["level"] == "warning"
    assert universal["blockers"] == []


def test_a_report_without_an_inspection_keeps_the_old_behaviour() -> None:
    """Callers that only have a profile never pay for a header pass."""
    report = build_report(profile(), [quality()])

    assert report.formats == []
    assert "contig_naming_mismatch" not in codes(report)


def test_profile_dataset_wires_the_inspection_into_the_report(tmp_path: Path) -> None:
    """The session runner path: one header pass feeds both profile and report."""
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_fasta(dataset / "genome.fasta", ["chr1"])
    write_gtf(dataset / "genes.gtf", ["1"])

    result = profile_dataset(dataset)

    assert result.report.formats
    assert "contig_naming_mismatch" in {risk.code for risk in result.report.risks}
    assert any(item.source == "contigs" for item in result.profile.evidence)
