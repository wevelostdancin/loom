"""Non-recursive dataset discovery: reads, genomes, alignments and the rest."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["DatasetFiles", "discover_dataset", "fastq_stem", "mate_number", "sample_stem"]

_MATE_RE = re.compile(r"(?i)^(.*?)(?:_r|read|[._])([12])$")
_MATE_SUFFIX = re.compile(r"(?i)(?:_r|read|[._])[12]$")

#: Suffix groups of the non-FASTQ formats intake understands. They stay
#: extension-based on purpose: discovery must stay cheap (no file is opened),
#: while content sniffing belongs to loom.intake.formats.
_GENOME_SUFFIXES = (".fasta", ".fa", ".fna", ".faa", ".fnn", ".ffn", ".frn", ".mpfa")
_ALIGNMENT_SUFFIXES = (".bam", ".cram")
_VARIANT_SUFFIXES = (".vcf", ".bcf")
_ANNOTATION_SUFFIXES = (".gff", ".gff3", ".gtf")
_TABLE_SUFFIXES = (".csv", ".tsv", ".parquet")


@dataclass(frozen=True)
class DatasetFiles:
    """Files found at the top level of a dataset directory."""

    data_dir: Path
    fastqs: list[Path] = field(default_factory=list)
    samplesheets: list[Path] = field(default_factory=list)
    others: list[Path] = field(default_factory=list)
    pairs: list[tuple[Path, Path]] = field(default_factory=list)
    #: Universal groups. They are disjoint from each other and from others,
    #: except that a CSV/TSV is both a legacy samplesheet and a table.
    genomes: list[Path] = field(default_factory=list)
    alignments: list[Path] = field(default_factory=list)
    variants: list[Path] = field(default_factory=list)
    annotations: list[Path] = field(default_factory=list)
    tables: list[Path] = field(default_factory=list)


def _is_fastq(name: str) -> bool:
    lower = name.lower()
    return lower.endswith((".fastq", ".fq", ".fastq.gz", ".fq.gz"))


def _is_samplesheet(path: Path) -> bool:
    return path.suffix.lower() in (".csv", ".tsv")


def _plain_name(name: str) -> str:
    """Lowercased filename with one trailing gzip suffix removed."""
    lower = name.lower()
    return lower[:-3] if lower.endswith(".gz") else lower


def fastq_stem(path: Path) -> str:
    """Filename without its gzip/FASTQ suffixes."""
    name = path.name
    for suffix in (".gz", ".fastq", ".fq"):
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
    return name


def sample_stem(path: Path) -> str:
    """Sample id of one FASTQ: the stem without its mate suffix (S1_R1 → S1)."""
    stem = fastq_stem(path)
    if mate_number(path) is None:
        return stem
    return _MATE_SUFFIX.sub("", stem).rstrip("._-") or stem


def _mate_match(path: Path) -> re.Match[str] | None:
    return _MATE_RE.match(fastq_stem(path))


def mate_number(path: Path) -> int | None:
    """1/2 for `_R1`/`_R2`, `_1`/`_2`, `.1`/`.2`, `read1`/`read2`; else None."""
    match = _mate_match(path)
    return int(match.group(2)) if match else None


def _pairs(fastqs: list[Path]) -> list[tuple[Path, Path]]:
    by_key: dict[str, dict[int, Path]] = {}
    for path in fastqs:
        match = _mate_match(path)
        if match is None:
            continue
        by_key.setdefault(match.group(1).casefold(), {})[int(match.group(2))] = path
    return [
        (mates[1], mates[2]) for _, mates in sorted(by_key.items()) if 1 in mates and 2 in mates
    ]


def discover_dataset(data_dir: str | Path) -> DatasetFiles:
    """List top-level files by role: reads, genomes, alignments, variants, ...

    A read pair is reported only when both mates are present. Hidden files
    and subdirectories are ignored; a missing directory yields empty lists.
    Files no group claims land in others, so nothing is silently dropped.
    """
    root = Path(data_dir)
    try:
        entries = sorted(root.iterdir(), key=lambda entry: entry.name.casefold())
    except OSError:
        return DatasetFiles(root)

    fastqs: list[Path] = []
    samplesheets: list[Path] = []
    others: list[Path] = []
    genomes: list[Path] = []
    alignments: list[Path] = []
    variants: list[Path] = []
    annotations: list[Path] = []
    tables: list[Path] = []
    for path in entries:
        if path.name.startswith(".") or not path.is_file():
            continue
        plain = _plain_name(path.name)
        if _is_fastq(path.name):
            fastqs.append(path)
        elif plain.endswith(_GENOME_SUFFIXES):
            genomes.append(path)
        elif plain.endswith(_ALIGNMENT_SUFFIXES):
            alignments.append(path)
        elif plain.endswith(_VARIANT_SUFFIXES):
            variants.append(path)
        elif plain.endswith(_ANNOTATION_SUFFIXES):
            annotations.append(path)
        elif plain.endswith(_TABLE_SUFFIXES):
            tables.append(path)
            if _is_samplesheet(path):
                # Legacy view: the FASTQ profiler and the snapshot still look
                # for samplesheets, while tables is the format view.
                samplesheets.append(path)
        else:
            others.append(path)
    return DatasetFiles(
        data_dir=root,
        fastqs=fastqs,
        samplesheets=samplesheets,
        others=others,
        pairs=_pairs(fastqs),
        genomes=genomes,
        alignments=alignments,
        variants=variants,
        annotations=annotations,
        tables=tables,
    )
