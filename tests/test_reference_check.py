"""Tests for user-provided reference checks (docs/pilot.md, path A)."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from loom.registry.reference_check import (
    annotation_contigs,
    check_annotation,
    check_fasta,
    contig_overlap,
    detect_annotation_format,
    fasta_contigs,
    require_contig_overlap,
)

GTF_LINE = 'chr1\tensembl\tgene\t1\t100\t.\t+\t.\tgene_id "g1"; gene_name "dnaA";\n'
GFF3_HEADER = "##gff-version 3\n"
GFF3_LINE = "chr1\t.\tgene\t1\t100\t.\t+\t.\tID=gene:g1;Name=dnaA\n"


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_chr_prefix_is_not_a_contig_mismatch(tmp_path: Path) -> None:
    fasta = _write(tmp_path / "genome.fa", ">chr1\nACGT\n>chr2\nACGTACGT\n")
    gtf = _write(tmp_path / "annotation.gtf", GTF_LINE + GTF_LINE.replace("chr1", "chr2"))

    overlap = contig_overlap(fasta, gtf)

    assert overlap.ratio == 1.0
    assert overlap.only_fasta == ()
    assert overlap.only_annotation == ()
    assert overlap.shared == ("chr1", "chr2")
    assert check_fasta(fasta) == []
    assert check_annotation(gtf) == []
    assert detect_annotation_format(gtf) == "gtf"
    require_contig_overlap(fasta, gtf)


@pytest.mark.parametrize("seqid", ["MT", "mito"])
def test_mitochondrial_aliases_are_normalised(tmp_path: Path, seqid: str) -> None:
    fasta = _write(tmp_path / "genome.fa", ">chrM\nACGT\n")
    gff3 = _write(tmp_path / "annotation.gff3", GFF3_HEADER + GFF3_LINE.replace("chr1", seqid))

    overlap = contig_overlap(fasta, gff3)

    assert overlap.ratio == 1.0
    assert overlap.shared == ("chrM",)
    assert overlap.only_fasta == ()
    assert overlap.only_annotation == ()
    require_contig_overlap(fasta, gff3)


def test_mismatched_names_report_examples_and_are_refused(tmp_path: Path) -> None:
    fasta = _write(tmp_path / "genome.fa", ">scaffold_1\nACGT\n>scaffold_2\nACGT\n")
    gff3 = _write(tmp_path / "annotation.gff3", GFF3_HEADER + GFF3_LINE.replace("chr1", "contigA"))

    overlap = contig_overlap(fasta, gff3)

    assert overlap.ratio == 0.0
    assert overlap.only_fasta == ("scaffold_1", "scaffold_2")
    assert overlap.only_annotation == ("contigA",)
    assert any("scaffold_1" in hint for hint in overlap.suggestions)
    with pytest.raises(ValueError, match="contig") as excinfo:
        require_contig_overlap(fasta, gff3)
    assert "scaffold_1" in str(excinfo.value)
    assert "contigA" in str(excinfo.value)


def test_gzip_inputs_are_read_transparently(tmp_path: Path) -> None:
    fasta = tmp_path / "genome.fa.gz"
    fasta.write_bytes(gzip.compress(b">chr1\nACGTACGT\n"))
    gtf = tmp_path / "annotation.gtf.gz"
    gtf.write_bytes(gzip.compress(GTF_LINE.encode()))

    assert fasta_contigs(fasta) == ["chr1"]
    assert check_fasta(fasta) == []
    assert detect_annotation_format(gtf) == "gtf"
    assert annotation_contigs(gtf) == ["chr1"]
    assert check_annotation(gtf) == []


def test_check_fasta_reports_unusable_files(tmp_path: Path) -> None:
    assert check_fasta(tmp_path / "missing.fa")
    assert any("empty" in problem for problem in check_fasta(_write(tmp_path / "zero.fa", "")))
    no_headers = _write(tmp_path / "no_headers.fa", "ACGT\nACGT\n")
    assert any("header" in problem for problem in check_fasta(no_headers))

    bad = _write(tmp_path / "bad.fa", ">chr1\nACGT\n>chr1\nACGT\n>chr2\n")
    problems = check_fasta(bad)
    assert any("duplicate" in problem and "chr1" in problem for problem in problems)
    assert any("empty" in problem and "chr2" in problem for problem in problems)


def test_check_annotation_summarizes_malformed_lines_and_unknown_format(tmp_path: Path) -> None:
    gff3 = _write(
        tmp_path / "annotation.gff3",
        GFF3_HEADER
        + GFF3_LINE
        + "chr1\t.\tgene\n"
        + "not even an annotation line\n"
        + "\t.\tgene\t1\t100\t.\t+\t.\tID=gene:g2\n",
    )
    problems = check_annotation(gff3)
    assert any("2 malformed lines" in problem for problem in problems)
    assert any("empty seqid" in problem and "line 5" in problem for problem in problems)

    garbage = tmp_path / "annotation.gff3"
    garbage.write_bytes(b"this is not an annotation\n\x00nor this\n")
    assert detect_annotation_format(garbage) == "unknown"
    assert any("format" in problem for problem in check_annotation(garbage))
