"""Universal intake: format detection, cheap summaries and the folder profile."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from loom.intake.discover import discover_dataset
from loom.intake.formats import detect_format, summarize_file
from loom.intake.profile import build_universal_profile


def write_gzip(path: Path, text: str) -> None:
    path.write_bytes(gzip.compress(text.encode("utf-8")))


def test_fasta_summary_counts_sequences_lengths_and_n50(tmp_path: Path) -> None:
    path = tmp_path / "genome.fasta"
    # chr1 is wrapped over two lines on purpose: a FASTA sequence is not one line.
    path.write_text(
        ">chr1 first contig\n"
        + "A" * 150
        + "\n"
        + "A" * 150
        + "\n>chr2\n"
        + "C" * 100
        + "\n>chr3\n"
        + "G" * 200
        + "\n",
        encoding="utf-8",
    )

    summary = summarize_file(path)

    assert summary.fmt == "fasta"
    assert summary.ok
    assert summary.error is None
    assert summary.metrics["n_sequences"] == 3
    assert summary.metrics["total_length"] == 600
    assert summary.metrics["n50"] == 300
    assert summary.metrics["min_length"] == 100
    assert summary.metrics["max_length"] == 300
    assert summary.metrics["alphabet"] == "DNA"
    assert summary.metrics["first_ids"] == ["chr1", "chr2", "chr3"]
    assert summary.metrics["truncated"] is False


def test_fasta_alphabet_distinguishes_rna_and_protein(tmp_path: Path) -> None:
    rna = tmp_path / "transcripts.fna"
    rna.write_text(">t1\nACGUACGU\n", encoding="utf-8")
    protein = tmp_path / "proteins.faa"
    protein.write_text(">p1\nMKVLAAG\n", encoding="utf-8")

    assert summarize_file(rna).metrics["alphabet"] == "RNA"
    assert summarize_file(protein).metrics["alphabet"] == "protein"


def test_gzip_fasta_is_detected_from_the_decompressed_content(tmp_path: Path) -> None:
    path = tmp_path / "genome.fna.gz"
    write_gzip(path, ">s1\nACGTACGT\n>s2\nTTTT\n")

    assert detect_format(path) == "fasta"
    summary = summarize_file(path)
    assert summary.ok
    assert summary.metrics["n_sequences"] == 2
    assert summary.metrics["total_length"] == 12


def test_detect_format_sniffs_content_not_only_the_extension(tmp_path: Path) -> None:
    fasta_named_txt = tmp_path / "sequences.txt"
    fasta_named_txt.write_text(">s1\nACGT\n", encoding="utf-8")
    bam_named_bin = tmp_path / "alignment.bin"
    bam_named_bin.write_bytes(b"BAM\x01" + b"\x00" * 16)
    readme = tmp_path / "README.txt"
    readme.write_text("hello world\n", encoding="utf-8")

    assert detect_format(fasta_named_txt) == "fasta"
    assert detect_format(bam_named_bin) == "bam"
    assert detect_format(readme) == "unknown"


def test_vcf_summary_reads_samples_and_contigs(tmp_path: Path) -> None:
    path = tmp_path / "calls.vcf"
    path.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=1000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2\n"
        "chr1\t10\t.\tA\tT\t.\tPASS\t.\tGT\t0/1\t0/0\n"
        "chr1\t20\t.\tC\tG\t.\tPASS\t.\tGT\t0/0\t1/1\n"
        "chr2\t5\t.\tG\tA\t.\tPASS\t.\tGT\t0/1\t0/1\n",
        encoding="utf-8",
    )

    summary = summarize_file(path)

    assert summary.fmt == "vcf"
    assert summary.ok
    assert summary.metrics["n_variants"] == 3
    assert summary.metrics["samples"] == ["S1", "S2"]
    assert summary.metrics["contigs"] == ["chr1", "chr2"]
    assert summary.metrics["truncated"] is False


def test_gzip_vcf_is_summarized_through_the_gzip_reader(tmp_path: Path) -> None:
    path = tmp_path / "calls.vcf.gz"
    write_gzip(
        path,
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tA\tT\t.\tPASS\t.\n",
    )

    assert detect_format(path) == "vcf"
    summary = summarize_file(path)
    assert summary.ok
    assert summary.metrics["n_variants"] == 1
    assert summary.metrics["samples"] == []


def test_gff_summary_counts_feature_types(tmp_path: Path) -> None:
    path = tmp_path / "genes.gff3"
    path.write_text(
        "##gff-version 3\n"
        "chr1\t.\tgene\t1\t100\t.\t+\t.\tID=g1\n"
        "chr1\t.\tCDS\t1\t50\t.\t+\t0\tParent=g1\n"
        "chr1\t.\tCDS\t60\t100\t.\t+\t0\tParent=g1\n"
        "chr2\t.\tgene\t1\t200\t.\t-\t.\tID=g2\n",
        encoding="utf-8",
    )

    summary = summarize_file(path)

    assert summary.fmt == "gff"
    assert summary.ok
    assert summary.metrics["seqids"] == ["chr1", "chr2"]
    assert summary.metrics["feature_counts"] == {"gene": 2, "CDS": 2}
    assert summary.metrics["n_genes"] == 2
    assert summary.metrics["n_cds"] == 2
    assert summary.metrics["truncated"] is False


def test_gtf_is_reported_as_gtf(tmp_path: Path) -> None:
    path = tmp_path / "genes.gtf"
    path.write_text(
        'chr1\tensembl\tgene\t1\t100\t.\t+\t.\tgene_id "g1";\n',
        encoding="utf-8",
    )

    summary = summarize_file(path)

    assert summary.fmt == "gtf"
    assert summary.metrics["n_genes"] == 1


def test_tsv_summary_reports_shape_and_first_columns(tmp_path: Path) -> None:
    header = [f"col{index}" for index in range(25)]
    body = ["\t".join(["1"] * 25) for _ in range(3)]
    path = tmp_path / "counts.tsv"
    path.write_text("\t".join(header) + "\n" + "\n".join(body) + "\n", encoding="utf-8")

    summary = summarize_file(path)

    assert summary.fmt == "tsv"
    assert summary.ok
    assert summary.metrics["n_rows"] == 3
    assert summary.metrics["n_columns"] == 25
    assert summary.metrics["columns"] == header[:20]


def test_csv_summary_uses_the_comma_delimiter(tmp_path: Path) -> None:
    path = tmp_path / "metadata.csv"
    path.write_text("sample,condition\nS1,control\nS2,treatment\n", encoding="utf-8")

    summary = summarize_file(path)

    assert summary.fmt == "csv"
    assert summary.metrics["n_rows"] == 2
    assert summary.metrics["n_columns"] == 2
    assert summary.metrics["columns"] == ["sample", "condition"]


def test_parquet_summary_uses_duckdb(tmp_path: Path) -> None:
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "table.parquet"
    duckdb.connect().execute(
        "COPY (SELECT 1 AS a, 'x' AS b UNION ALL SELECT 2, 'y') TO ? (FORMAT PARQUET)",
        [str(path)],
    )

    summary = summarize_file(path)

    assert summary.fmt == "parquet"
    assert summary.ok
    assert summary.metrics["n_rows"] == 2
    assert summary.metrics["n_columns"] == 2
    assert summary.metrics["columns"] == ["a", "b"]


def test_bam_summary_uses_idxstats(tmp_path: Path) -> None:
    pysam = pytest.importorskip("pysam")
    path = tmp_path / "alignment.bam"
    header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": "chr1", "LN": 1000}]}
    with pysam.AlignmentFile(str(path), "wb", header=header) as handle:
        mapped = pysam.AlignedSegment()
        mapped.query_name = "r1"
        mapped.query_sequence = "ACGT"
        mapped.flag = 0
        mapped.reference_id = 0
        mapped.reference_start = 10
        mapped.mapping_quality = 60
        mapped.cigarstring = "4M"
        mapped.query_qualities = pysam.qualitystring_to_array("IIII")
        handle.write(mapped)
        unmapped = pysam.AlignedSegment()
        unmapped.query_name = "r2"
        unmapped.query_sequence = "ACGT"
        unmapped.flag = 4
        unmapped.reference_id = -1
        unmapped.reference_start = -1
        unmapped.query_qualities = pysam.qualitystring_to_array("IIII")
        handle.write(unmapped)
    pysam.index(str(path))

    summary = summarize_file(path)

    assert summary.fmt == "bam"
    assert summary.ok
    assert summary.metrics["n_references"] == 1
    assert summary.metrics["first_contigs"] == ["chr1"]
    assert summary.metrics["mapped"] == 1
    assert summary.metrics["unmapped"] == 1
    assert summary.metrics["indexed"] is True


def test_empty_corrupt_and_missing_files_are_reported_not_raised(tmp_path: Path) -> None:
    empty = tmp_path / "empty.vcf"
    empty.write_text("", encoding="utf-8")
    corrupt = tmp_path / "broken.fasta.gz"
    corrupt.write_bytes(b"\x1f\x8b" + b"\x00" * 32)

    empty_summary = summarize_file(empty)
    corrupt_summary = summarize_file(corrupt)
    missing_summary = summarize_file(tmp_path / "missing.bam")

    assert not empty_summary.ok
    assert empty_summary.error == "empty"
    assert not corrupt_summary.ok
    assert corrupt_summary.error == "unreadable"
    assert not missing_summary.ok
    assert missing_summary.error == "unreadable"


def test_unknown_binary_is_summarized_without_an_error(tmp_path: Path) -> None:
    path = tmp_path / "blob.dat"
    path.write_bytes(bytes(range(256)))

    summary = summarize_file(path)

    assert summary.fmt == "unknown"
    assert summary.ok
    assert summary.metrics == {}


def test_discover_dataset_classifies_universal_formats(tmp_path: Path) -> None:
    for name in (
        "genome.fasta",
        "aln.bam",
        "aln.cram",
        "calls.vcf",
        "calls.vcf.gz",
        "genes.gtf",
        "counts.tsv",
        "table.parquet",
        "reads_R1.fastq.gz",
        "reads_R2.fastq.gz",
        "sheet.csv",
        "notes.txt",
    ):
        (tmp_path / name).write_bytes(b"")

    files = discover_dataset(tmp_path)

    assert [path.name for path in files.genomes] == ["genome.fasta"]
    assert [path.name for path in files.alignments] == ["aln.bam", "aln.cram"]
    assert [path.name for path in files.variants] == ["calls.vcf", "calls.vcf.gz"]
    assert [path.name for path in files.annotations] == ["genes.gtf"]
    assert [path.name for path in files.tables] == ["counts.tsv", "sheet.csv", "table.parquet"]
    # Backward compatibility: every CSV/TSV is still a samplesheet and a FASTQ
    # pair is still a pair.
    assert [path.name for path in files.samplesheets] == ["counts.tsv", "sheet.csv"]
    assert [path.name for path in files.fastqs] == ["reads_R1.fastq.gz", "reads_R2.fastq.gz"]
    assert [(left.name, right.name) for left, right in files.pairs] == [
        ("reads_R1.fastq.gz", "reads_R2.fastq.gz")
    ]
    assert [path.name for path in files.others] == ["notes.txt"]


def test_build_universal_profile_groups_fasta_and_gff(tmp_path: Path) -> None:
    (tmp_path / "genome.fasta").write_text(">chr1\nACGTACGT\n", encoding="utf-8")
    (tmp_path / "genes.gff3").write_text(
        "##gff-version 3\nchr1\t.\tgene\t1\t8\t.\t+\t.\tID=g1\n",
        encoding="utf-8",
    )

    profile = build_universal_profile(tmp_path, task_text="annotate the genome")

    assert profile["formats"] == {"fasta": 1, "gff": 1}
    assert [summary.path.name for summary in profile["files"]["genomes"]] == ["genome.fasta"]
    assert [summary.path.name for summary in profile["files"]["annotations"]] == ["genes.gff3"]
    assert profile["files"]["variants"] == []
    assert profile["samplesheet"] is None
    assert profile["blockers"] == []


def test_build_universal_profile_reports_the_samplesheet(tmp_path: Path) -> None:
    sheet = tmp_path / "sheet.csv"
    sheet.write_text("sample,fastq_1\nS1,S1_R1.fastq.gz\n", encoding="utf-8")

    profile = build_universal_profile(tmp_path)

    assert profile["samplesheet"] == str(sheet)
    assert profile["formats"] == {"csv": 1}


def test_universal_profile_blocks_only_broken_files(tmp_path: Path) -> None:
    (tmp_path / "genome.fasta").write_text(">chr1\nACGT\n", encoding="utf-8")
    (tmp_path / "empty.vcf").write_text("", encoding="utf-8")
    (tmp_path / "broken.bam").write_bytes(b"not a bam")

    profile = build_universal_profile(tmp_path)

    assert set(profile["blockers"]) == {"empty.vcf: empty", "broken.bam: malformed"}
