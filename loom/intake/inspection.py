"""Header-level inspection of bioinformatics files, before any compute.

The agent has to see the structure of a dataset -- contig names, feature types,
matrix shape -- before a pipeline spends an hour and dies on a chromosome
called "1" where the genome says "chr1". Every reader here reuses the capped
summaries of loom.intake.formats, so a multi-gigabyte BAM costs a header read
and nothing more.

Best effort is the contract: a missing optional reader (h5py), a broken file or
a file the platform does not interpret is an absent fact, never an error and
never a blocker.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from loom.intake.discover import DatasetFiles
from loom.intake.formats import FormatSummary, summarize_file

__all__ = [
    "ContigMismatch",
    "ContigSet",
    "FormatInspection",
    "MatrixShape",
    "contig_mismatches",
    "inspect_files",
    "inspection_from_summaries",
    "inspection_paths",
]

#: Contig names kept per source: enough to compare naming schemes, not a genome.
_MAX_NAMES = 20
#: Sources compared and described: a folder rarely has more, and a report with
#: ten pairs is noise the human learns to skip.
_MAX_SOURCES = 8

#: Format families. Files of one family are never compared: two FASTAs in one
#: folder may be a host and a plasmid, which is not a naming mismatch.
_FAMILY: dict[str, str] = {
    "fasta": "genome",
    "gtf": "annotation",
    "gff": "annotation",
    "bam": "alignment",
    "cram": "alignment",
    "vcf": "variant",
    "bcf": "variant",
}
#: Pair order: the reference names come first, so a message reads "the genome
#: says chr1, the annotation says 1" whatever the file names are.
_FAMILY_ORDER: dict[str, int] = {"genome": 0, "annotation": 1, "alignment": 2, "variant": 3}


def _contig_names(summary: FormatSummary) -> tuple[list[str], bool]:
    """Contig names a summary carries, plus whether the list is capped."""
    metrics = summary.metrics
    fmt = summary.fmt
    if fmt == "fasta":
        names = metrics.get("first_contigs") or metrics.get("first_ids") or []
        truncated = bool(metrics.get("truncated")) or int(metrics.get("n_sequences") or 0) > len(
            names
        )
    elif fmt in ("gtf", "gff"):
        names = metrics.get("seqids") or []
        truncated = bool(metrics.get("truncated"))
    elif fmt in ("bam", "cram"):
        names = metrics.get("first_contigs") or []
        truncated = int(metrics.get("n_references") or 0) > len(names)
    elif fmt in ("vcf", "bcf"):
        names = metrics.get("contigs") or []
        truncated = bool(metrics.get("truncated"))
    else:
        return [], False
    return [str(name) for name in names][:_MAX_NAMES], truncated


def _facts(summary: FormatSummary) -> tuple[str, ...]:
    """The cheap, format-specific numbers worth one line of report.

    Genome length, feature types, read count, variant and sample counts: the
    facts that tell the agent whether the file is the dataset it expects,
    without opening the data.
    """
    metrics = summary.metrics
    fmt = summary.fmt
    if fmt == "fasta":
        facts: list[str] = []
        if metrics.get("total_length") is not None:
            facts.append(f"{metrics['total_length']} bp")
        if metrics.get("alphabet") not in (None, "unknown"):
            facts.append(str(metrics["alphabet"]))
        return tuple(facts)
    if fmt in ("gtf", "gff"):
        facts = []
        if metrics.get("n_features") is not None:
            facts.append(f"{metrics['n_features']} feature(s)")
        counts: dict[str, int] = metrics.get("feature_counts") or {}
        top = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:3]
        if top:
            facts.append("types " + ", ".join(f"{name} ({count})" for name, count in top))
        return tuple(facts)
    if fmt in ("bam", "cram"):
        n_reads = metrics.get("n_reads")
        return (f"{n_reads} read(s)" if n_reads is not None else "read count unknown (no index)",)
    if fmt in ("vcf", "bcf"):
        facts = []
        if metrics.get("n_variants") is not None:
            facts.append(f"{metrics['n_variants']} variant(s)")
        samples = metrics.get("samples") or ()
        if samples:
            facts.append(f"{len(samples)} sample(s)")
        return tuple(facts)
    return ()


@dataclass(frozen=True)
class ContigSet:
    """Contig names one file declares, with the format they came from."""

    file: str
    fmt: str
    names: tuple[str, ...]
    truncated: bool = False
    facts: tuple[str, ...] = ()

    def describe(self) -> str:
        """One report line: "genome.fasta: fasta, 3 contig(s) chr1, chr2; 600 bp"."""
        names = ", ".join(self.names) if self.names else "none"
        more = ", ..." if self.truncated else ""
        line = f"{self.file}: {self.fmt}, {len(self.names)} contig(s) {names}{more}"
        if self.facts:
            line = f"{line}; {', '.join(self.facts)}"
        return line


@dataclass(frozen=True)
class MatrixShape:
    """Shape of an h5ad matrix, as read from the HDF5 headers."""

    file: str
    n_obs: int | None = None
    n_vars: int | None = None
    obs_columns: tuple[str, ...] = ()

    def describe(self) -> str:
        if self.n_obs is not None and self.n_vars is not None:
            shape = f"{self.n_obs} obs x {self.n_vars} vars"
        else:
            shape = "shape unknown"
        columns = ", ".join(self.obs_columns) if self.obs_columns else "none"
        return f"{self.file}: h5ad matrix, {shape}; obs columns {columns}"


@dataclass(frozen=True)
class FormatInspection:
    """What the cheap header pass found across a dataset's files."""

    contigs: tuple[ContigSet, ...] = ()
    matrices: tuple[MatrixShape, ...] = ()
    #: file: reason -- a broken file or an unavailable reader, never a blocker.
    skipped: tuple[tuple[str, str], ...] = field(default_factory=tuple)

    def describe(self) -> list[str]:
        """Stable one-line summaries, one per inspected or skipped source."""
        lines = [source.describe() for source in self.contigs]
        lines.extend(matrix.describe() for matrix in self.matrices)
        lines.extend(f"{name}: not inspected ({reason})" for name, reason in self.skipped)
        return lines

    def evidence(self) -> list[tuple[str, str]]:
        """(source, detail) pairs for DataProfile.evidence, without paths."""
        pairs = [("contigs", source.describe()) for source in self.contigs]
        pairs.extend(("matrix", matrix.describe()) for matrix in self.matrices)
        pairs.extend(
            ("format", f"{name}: not inspected ({reason})") for name, reason in self.skipped
        )
        return pairs

    def contig_names(self) -> dict[str, list[str]]:
        """Contig names per file, for callers that need the raw mapping."""
        return {source.file: list(source.names) for source in self.contigs}


def inspection_paths(files: DatasetFiles) -> list[Path]:
    """Files whose headers carry structure worth reporting.

    Reads and tables are excluded: the FASTQ profiler already measures the
    reads, the table summary already reads the tables, and an h5ad matrix lands
    in others because discovery has no matrix group of its own.
    """
    paths = [
        *files.genomes,
        *files.annotations,
        *files.alignments,
        *files.variants,
        *files.others,
    ]
    return list(dict.fromkeys(paths))


def _collect(
    summary: FormatSummary,
    contigs: list[ContigSet],
    matrices: list[MatrixShape],
    skipped: list[tuple[str, str]],
) -> None:
    """Fold one file summary into the inspection lists."""
    name = summary.path.name
    if summary.fmt == "h5ad":
        if summary.ok:
            metrics = summary.metrics
            matrices.append(
                MatrixShape(
                    file=name,
                    n_obs=metrics.get("n_obs"),
                    n_vars=metrics.get("n_vars"),
                    obs_columns=tuple(metrics.get("obs_columns") or ()),
                )
            )
        elif summary.error is not None:
            skipped.append((name, summary.error))
        return
    if summary.fmt not in _FAMILY:
        return
    if not summary.ok:
        if summary.error is not None:
            skipped.append((name, summary.error))
        return
    names, truncated = _contig_names(summary)
    if names and len(contigs) < _MAX_SOURCES:
        contigs.append(ContigSet(name, summary.fmt, tuple(names), truncated, _facts(summary)))


def inspection_from_summaries(summaries: Iterable[FormatSummary]) -> FormatInspection:
    """Inspection from summaries the caller already paid for.

    build_universal_profile summarises every file anyway; rebuilding the
    inspection from those summaries keeps a genome from being read twice.
    """
    contigs: list[ContigSet] = []
    matrices: list[MatrixShape] = []
    skipped: list[tuple[str, str]] = []
    for summary in summaries:
        if len(contigs) >= _MAX_SOURCES and len(matrices) >= _MAX_SOURCES:
            break
        _collect(summary, contigs, matrices, skipped)
    return FormatInspection(
        contigs=tuple(contigs),
        matrices=tuple(matrices),
        skipped=tuple(skipped),
    )


def inspect_files(paths: Iterable[Path]) -> FormatInspection:
    """Inspect the given files by header only; nothing raises.

    Reads and tables are not this pass's business: the FASTQ profiler already
    measures the reads, the table summary already reads the tables, and
    re-reading them here would double the cost of profiling a folder.
    """
    return inspection_from_summaries(summarize_file(path) for path in paths)


def _key(name: str) -> str:
    """Naming-scheme key of a contig: casefolded, without the "chr" prefix.

    "chr1", "Chr1" and "1" share the key "1": that is exactly the mismatch the
    agent must be warned about, while "chrM" and "MT" stay different names.
    """
    lowered = name.strip().casefold()
    return lowered[3:] if lowered.startswith("chr") else lowered


@dataclass(frozen=True)
class ContigMismatch:
    """Two sources whose contig names do not line up."""

    kind: str
    left: ContigSet
    right: ContigSet
    #: (left name, right name) pairs that are the same contig spelled differently.
    renames: tuple[tuple[str, str], ...] = ()

    def evidence(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "files": [self.left.file, self.right.file],
            "renames": {left: right for left, right in self.renames},
        }


def _mismatch(left: ContigSet, right: ContigSet) -> ContigMismatch | None:
    """Compare two contig sets: same spelling, one contig renamed, or nothing shared."""
    left_names = {_key(name): name for name in reversed(left.names)}
    right_names = {_key(name): name for name in reversed(right.names)}
    shared = sorted(set(left_names) & set(right_names))
    if shared:
        renames = tuple(
            (left_names[key], right_names[key])
            for key in shared
            if left_names[key] != right_names[key]
        )
        return ContigMismatch("spelling", left, right, renames) if renames else None
    return ContigMismatch("disjoint", left, right)


def contig_mismatches(inspection: FormatInspection) -> list[ContigMismatch]:
    """Cross-format pairs whose contig names disagree; stable order.

    Only different format families are compared: a genome against its
    annotation, an alignment against the variants called on it. Two genomes in
    one folder (host and plasmid, say) are a legitimate dataset, not a naming
    error.
    """
    mismatches: list[ContigMismatch] = []
    for index, first in enumerate(inspection.contigs):
        for second in inspection.contigs[index + 1 :]:
            left_family = _FAMILY.get(first.fmt)
            right_family = _FAMILY.get(second.fmt)
            if left_family == right_family:
                continue
            left, right = first, second
            if _FAMILY_ORDER.get(left_family or "", 0) > _FAMILY_ORDER.get(right_family or "", 0):
                left, right = second, first
            mismatch = _mismatch(left, right)
            if mismatch is not None:
                mismatches.append(mismatch)
    return mismatches
