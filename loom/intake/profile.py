"""Build a DataProfile from a directory, without network or LLM calls."""

from __future__ import annotations

import csv
import re
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loom.explore.models import (
    DataKind,
    DataProfile,
    Evidence,
    OrganismMatch,
    OrganismRef,
    ReadLayout,
)
from loom.intake.discover import DatasetFiles, discover_dataset, sample_stem
from loom.intake.formats import FormatSummary, summarize_file
from loom.intake.inspection import (
    FormatInspection,
    inspect_files,
    inspection_from_summaries,
    inspection_paths,
)
from loom.intake.probe import probe_fastq
from loom.intake.report import contig_risk

__all__ = ["build_profile", "build_universal_profile"]

_MAX_PROBED_FILES = 10
_FASTQ_COLUMNS = ("fastq_1", "fastq_2", "fastq")

#: Universal profiling groups, keyed by the summary group the caller sees.
#: The order is the order of the returned mapping.
_FORMAT_GROUPS: dict[str, tuple[str, ...]] = {
    "reads": ("fastq",),
    "genomes": ("fasta",),
    "alignments": ("bam", "cram"),
    "variants": ("vcf", "bcf"),
    "annotations": ("gff", "gtf"),
    "tables": ("csv", "tsv", "parquet", "table"),
    "matrices": ("h5ad",),
    "other": ("unknown",),
}
_FORMAT_CATEGORY: dict[str, str] = {
    fmt: category for category, formats in _FORMAT_GROUPS.items() for fmt in formats
}
#: Errors caused by the environment, not by the file: never a dataset blocker.
_ENVIRONMENT_ERRORS = frozenset({"pysam unavailable", "duckdb unavailable", "h5py unavailable"})

#: Header spellings real samplesheets use for the columns the profiler reads.
#: Folded to the canonical names, so a sheet that calls the sample column
#: "sample_id", "SampleName" or "Run" is profiled instead of being ignored.
#: Aliases only ever add a canonical name; an unknown column keeps its own.
_COLUMN_SYNONYMS: dict[str, str] = {
    "sample_id": "sample",
    "sampleid": "sample",
    "sample_name": "sample",
    "samplename": "sample",
    "run": "sample",
    "run_accession": "sample",
    "library": "sample",
    "fastq1": "fastq_1",
    "fastq_1_path": "fastq_1",
    "read1": "fastq_1",
    "r1": "fastq_1",
    "fastq2": "fastq_2",
    "fastq_2_path": "fastq_2",
    "read2": "fastq_2",
    "r2": "fastq_2",
    "group": "condition",
    "treatment": "condition",
    "condition_name": "condition",
}


def _canonical_field(field: str) -> str:
    """The canonical name of a samplesheet column (its synonym, or itself)."""
    normalized = field.strip().lower()
    return _COLUMN_SYNONYMS.get(normalized, normalized)


#: Preference order when several columns fold to the same canonical name: an
#: exact canonical spelling wins, then the more specific synonym. A sample
#: name identifies a sample; a run accession identifies a sequencing run.
_COLUMN_PRIORITY: dict[str, tuple[str, ...]] = {
    "sample": (
        "sample",
        "sample_name",
        "samplename",
        "sample_id",
        "sampleid",
        "library",
        "run",
        "run_accession",
    ),
}


def _preferred_index(raw: tuple[str, ...], fields: tuple[str, ...], canonical: str) -> int | None:
    """Index of a canonical column, resolved by explicit priority.

    "Run" and "SampleName" both fold to "sample". Picking whichever column
    came first silently profiled run accessions as sample names; the priority
    table makes the choice deliberate and independent of column order.
    """
    order = _COLUMN_PRIORITY.get(canonical, (canonical,))
    best: int | None = None
    # One past the known ranks: a synonym that folds to the canonical name but
    # is missing from the priority tuple still resolves instead of dropping the
    # whole samplesheet (adding a synonym must not silently disable the file).
    best_rank = len(order) + 1
    for position, name in enumerate(raw):
        if fields[position] != canonical:
            continue
        rank = order.index(name) if name in order else len(order)
        if rank < best_rank:
            best, best_rank = position, rank
    return best


_KIND_PATTERNS: tuple[tuple[DataKind, re.Pattern[str]], ...] = (
    (DataKind.RNASEQ, re.compile(r"\b(?:rna|transcript\w*|differential)\b", re.I)),
    (DataKind.AMPLICON_16S, re.compile(r"\b(?:16s|its|amplicon\w*)\b", re.I)),
    (DataKind.WGS, re.compile(r"\b(?:wgs|whole[\s_-]*genome|assembl\w*|annotat\w*)\b", re.I)),
)


@dataclass(frozen=True)
class Samplesheet:
    path: Path
    fields: tuple[str, ...]
    samples: tuple[str, ...]


def read_samplesheet(path: Path) -> Samplesheet | None:
    delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle, delimiter=delimiter)
            header = next(reader)
            raw = tuple(field.strip().lower() for field in header)
            fields = tuple(_canonical_field(field) for field in raw)
            if "sample" not in fields or not any(column in fields for column in _FASTQ_COLUMNS):
                return None
            sample_index = _preferred_index(raw, fields, "sample")
            if sample_index is None:
                return None
            samples: list[str] = []
            seen: set[str] = set()
            for row in reader:
                if sample_index >= len(row):
                    continue
                sample = row[sample_index].strip()
                if sample and sample not in seen:
                    seen.add(sample)
                    samples.append(sample)
            return Samplesheet(path, fields, tuple(samples))
    except (OSError, UnicodeError, csv.Error, StopIteration):
        return None


def find_samplesheet(paths: list[Path]) -> Samplesheet | None:
    for path in paths:
        sheet = read_samplesheet(path)
        if sheet is not None:
            return sheet
    return None


def _match_kind(text: str) -> tuple[DataKind, str] | None:
    for kind, pattern in _KIND_PATTERNS:
        match = pattern.search(text)
        if match:
            return kind, match.group(0)
    return None


def _infer_kind(
    files: DatasetFiles,
    sheet: Samplesheet | None,
    task_text: str | None,
    *,
    amplicon_signal: str | None = None,
) -> tuple[DataKind, Evidence]:
    matched = _match_kind(task_text or "")
    if matched:
        kind, token = matched
        return kind, Evidence(source="task_text", detail=f"task text mentions '{token}'")
    matched = _match_kind(" ".join(path.name for path in files.fastqs))
    if matched:
        kind, token = matched
        return kind, Evidence(source="filenames", detail=f"fastq filenames mention '{token}'")
    # The reads outrank the metadata: a "condition" column is as common in
    # amplicon studies as in RNA-seq, while a shared 5-prime primer is not.
    if amplicon_signal is not None:
        # The reads themselves carry the answer when names and task text do
        # not: an amplicon library starts with the same primer in every read.
        return DataKind.AMPLICON_16S, Evidence(
            source="read_content", detail=f"shared read prefix {amplicon_signal}"
        )
    if sheet is not None and "condition" in sheet.fields:
        return DataKind.RNASEQ, Evidence(
            source="samplesheet", detail=f"'condition' column in {sheet.path.name}"
        )
    return DataKind.UNKNOWN, Evidence(source="files", detail="no data-kind signal")


def _infer_layout(files: DatasetFiles) -> ReadLayout:
    if not files.fastqs:
        return ReadLayout.UNKNOWN
    paired_paths = {path for pair in files.pairs for path in pair}
    has_singles = any(path not in paired_paths for path in files.fastqs)
    if files.pairs and has_singles:
        return ReadLayout.MIXED
    if files.pairs:
        return ReadLayout.PAIRED
    return ReadLayout.SINGLE


def _probe_dataset(files: DatasetFiles) -> tuple[int | None, int, str | None]:
    """Median read length, probed file count and the amplicon signal.

    One probe pass answers three questions at once: how long the reads are,
    how many files were sampled, and whether the reads share a 5-prime prefix
    (an amplicon library). Probing twice for the same data was pure cost.
    """
    lengths: list[int] = []
    probed = 0
    amplicon_signal: str | None = None
    for path in files.fastqs[:_MAX_PROBED_FILES]:
        probe = probe_fastq(path)
        probed += 1
        if probe.read_length is not None:
            lengths.append(probe.read_length)
        if amplicon_signal is None and probe.amplicon_signal is not None:
            amplicon_signal = probe.amplicon_signal
    read_length = round(statistics.median(lengths)) if lengths else None
    return read_length, probed, amplicon_signal


def _samples(files: DatasetFiles, sheet: Samplesheet | None) -> tuple[Path | None, list[str]]:
    if sheet is not None:
        return sheet.path, list(sheet.samples)
    samples: list[str] = []
    seen: set[str] = set()
    for path in files.fastqs:
        stem = sample_stem(path)
        if stem and stem not in seen:
            seen.add(stem)
            samples.append(stem)
    return None, samples


def _normalize(text: str) -> str:
    return " ".join(re.split(r"[^a-z0-9]+", text.casefold())).strip()


def _mentions(haystack: str, needle: str) -> bool:
    needle_norm = _normalize(needle)
    if not needle_norm:
        return False
    return f" {needle_norm} " in f" {_normalize(haystack)} "


def _match_organisms(
    panel: Sequence[OrganismRef], task_text: str | None, fastqs: list[Path]
) -> list[OrganismMatch]:
    task = _normalize(task_text or "")
    filenames = _normalize(" ".join(path.name for path in fastqs))
    scored: list[tuple[float, OrganismRef, list[Evidence]]] = []

    for ref in panel:
        names = [ref.organism, *ref.aliases]
        confidence = 0.0
        evidence: list[Evidence] = []

        assembly = ref.assembly.strip()
        if assembly and (_mentions(task, assembly) or _mentions(task, assembly.split(".")[0])):
            confidence = max(confidence, 0.9)
            evidence.append(
                Evidence(source="task_text", detail=f"assembly {assembly} in task text")
            )

        alias_in_task = next((name for name in names if _mentions(task, name)), None)
        if alias_in_task is not None:
            confidence = max(confidence, 0.9)
            evidence.append(
                Evidence(source="task_text", detail=f"alias '{alias_in_task}' in task text")
            )

        alias_in_files = next((name for name in names if _mentions(filenames, name)), None)
        if alias_in_files is not None:
            confidence = max(confidence, 0.7)
            evidence.append(
                Evidence(
                    source="filenames",
                    detail=f"alias '{alias_in_files}' in fastq filenames",
                )
            )

        if confidence == 0.0:
            genus = ref.organism.split()[0] if ref.organism.split() else ""
            if genus and _mentions(task, genus):
                confidence = 0.55
                evidence.append(
                    Evidence(source="task_text", detail=f"genus '{genus}' only in task text")
                )
            elif genus and _mentions(filenames, genus):
                confidence = 0.55
                evidence.append(
                    Evidence(source="filenames", detail=f"genus '{genus}' only in fastq filenames")
                )

        if confidence > 0.0:
            scored.append((confidence, ref, evidence))

    scored.sort(key=lambda item: (-item[0], item[1].organism))
    matches: list[OrganismMatch] = []
    for index, (confidence, ref, evidence) in enumerate(scored):
        next_confidence = scored[index + 1][0] if index + 1 < len(scored) else 0.0
        matches.append(
            OrganismMatch(
                organism=ref.organism,
                assembly=ref.assembly,
                pack=ref.pack,
                confidence=confidence,
                margin=round(confidence - next_confidence, 4),
                method="metadata_match",
                evidence=evidence,
            )
        )
    return matches


def build_profile(
    data_dir: str | Path,
    *,
    panel: Sequence[OrganismRef] = (),
    task_text: str | None = None,
    inspection: FormatInspection | None = None,
) -> DataProfile:
    """Profile a dataset directory: kind, layout, samples, organism matches.

    Kind is inferred in priority order: task-text keywords, a samplesheet
    `condition` column, fastq filenames, then unknown. All findings are
    metadata-only; no pipeline is launched and no network is used.

    The header-level structure of genomes, annotations, alignments, variants
    and matrices is appended to the evidence, so the agent sees the contigs and
    the matrix shape before it plans a run. Pass a precomputed inspection to
    avoid reading the same headers twice; without one it is computed here.
    """
    root = Path(data_dir)
    files = discover_dataset(root)
    if inspection is None:
        inspection = inspect_files(inspection_paths(files))
    sheet = find_samplesheet(files.samplesheets)

    # Probe once: the read length, the sampled count and the amplicon signal
    # all come from the same pass over the first reads.
    read_length, probed, amplicon_signal = _probe_dataset(files)
    kind, kind_evidence = _infer_kind(files, sheet, task_text, amplicon_signal=amplicon_signal)
    layout = _infer_layout(files)
    samplesheet, samples = _samples(files, sheet)

    evidence = [kind_evidence]
    evidence.append(
        Evidence(
            source="files",
            detail=(
                f"{len(files.fastqs)} fastq file(s), "
                f"{len(files.pairs)} pair(s), layout {layout.value}"
            ),
        )
    )
    if sheet is not None:
        evidence.append(
            Evidence(
                source="samplesheet",
                detail=f"using {sheet.path.name} with {len(samples)} sample(s)",
            )
        )
    if read_length is not None:
        evidence.append(
            Evidence(
                source="read_length",
                detail=f"median {read_length} bp over {probed} probed file(s)",
            )
        )
    evidence.extend(
        Evidence(source=source, detail=detail) for source, detail in inspection.evidence()
    )

    blockers: list[str] = []
    if not files.fastqs:
        blockers.append("no_fastq")
    if sheet is None:
        blockers.append("no_samplesheet")
    if layout is ReadLayout.MIXED:
        blockers.append("mixed_layout")
    if kind is DataKind.UNKNOWN:
        blockers.append("unknown_kind")

    return DataProfile(
        data_dir=str(root),
        kind=kind,
        layout=layout,
        read_length=read_length,
        n_samples=len(samples),
        samples=samples,
        samplesheet=str(samplesheet) if samplesheet is not None else None,
        organism_matches=_match_organisms(panel, task_text, files.fastqs),
        evidence=evidence,
        blockers=blockers,
    )


def _all_dataset_files(files: DatasetFiles) -> list[Path]:
    """Every discovered file exactly once, in a stable discovery order.

    tables overlaps samplesheets (a CSV is both the legacy samplesheet view
    and a table), so duplicates are dropped by path.
    """
    paths = [
        *files.fastqs,
        *files.genomes,
        *files.alignments,
        *files.variants,
        *files.annotations,
        *files.samplesheets,
        *files.tables,
        *files.others,
    ]
    return list(dict.fromkeys(paths))


def build_universal_profile(data_dir: str | Path, task_text: str | None = None) -> dict[str, Any]:
    """Profile any folder: formats, per-group summaries, samplesheet, blockers.

    Unlike build_profile this does not require FASTQ or a samplesheet: FASTA,
    BAM, VCF, GFF, tables and h5ad matrices are first-class datasets. A file
    blocks only when it cannot be read at all (empty, unreadable, malformed);
    an unavailable optional reader (pysam/h5py/duckdb) is reported inside the
    summary, because the file itself may be perfectly fine.

    The returned mapping also carries the header-level inspection (contig names
    per source, matrix shapes) and the risks derived from it -- today the
    contig naming mismatch that would only surface inside the pipeline.

    task_text is accepted for symmetry with build_profile; format detection is
    deterministic and metadata-only, so the text cannot change it.
    """
    root = Path(data_dir)
    files = discover_dataset(root)
    summaries = [summarize_file(path) for path in _all_dataset_files(files)]
    # The same headers the summaries above already read: no second pass.
    by_path = {summary.path: summary for summary in summaries}
    inspection = inspection_from_summaries(
        by_path[path] for path in inspection_paths(files) if path in by_path
    )

    formats: dict[str, int] = {}
    grouped: dict[str, list[FormatSummary]] = {category: [] for category in _FORMAT_GROUPS}
    for summary in summaries:
        formats[summary.fmt] = formats.get(summary.fmt, 0) + 1
        grouped[_FORMAT_CATEGORY.get(summary.fmt, "other")].append(summary)

    sheet = find_samplesheet(files.samplesheets)
    blockers = [
        f"{summary.path.name}: {summary.error}"
        for summary in summaries
        if not summary.ok and summary.error is not None and summary.error not in _ENVIRONMENT_ERRORS
    ]
    risk = contig_risk(inspection)
    return {
        "formats": formats,
        "files": grouped,
        "inspection": inspection,
        "risks": [risk.model_dump(mode="json")] if risk is not None else [],
        "samplesheet": str(sheet.path) if sheet is not None else None,
        "blockers": blockers,
    }
