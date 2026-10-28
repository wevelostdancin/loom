"""Build a DataProfile from a directory, without network or LLM calls."""

from __future__ import annotations

import csv
import re
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from loom.explore.models import (
    DataKind,
    DataProfile,
    Evidence,
    OrganismMatch,
    OrganismRef,
    ReadLayout,
)
from loom.intake.discover import DatasetFiles, discover_dataset, fastq_stem, mate_number
from loom.intake.probe import probe_fastq

__all__ = ["build_profile"]

_MAX_PROBED_FILES = 10
_FASTQ_COLUMNS = ("fastq_1", "fastq_2", "fastq")
_MATE_SUFFIX = re.compile(r"(?i)(?:_r|read|[._])[12]$")
_KIND_PATTERNS: tuple[tuple[DataKind, re.Pattern[str]], ...] = (
    (DataKind.RNASEQ, re.compile(r"\b(?:rna|transcript\w*|differential)\b", re.I)),
    (DataKind.AMPLICON_16S, re.compile(r"\b(?:16s|its|amplicon\w*)\b", re.I)),
    (DataKind.WGS, re.compile(r"\b(?:wgs|whole[\s_-]*genome|assembl\w*|annotat\w*)\b", re.I)),
)


@dataclass(frozen=True)
class _Sheet:
    path: Path
    fields: tuple[str, ...]
    samples: tuple[str, ...]


def _read_samplesheet(path: Path) -> _Sheet | None:
    delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle, delimiter=delimiter)
            header = next(reader)
            fields = tuple(field.strip().lower() for field in header)
            if "sample" not in fields or not any(column in fields for column in _FASTQ_COLUMNS):
                return None
            sample_index = fields.index("sample")
            samples: list[str] = []
            seen: set[str] = set()
            for row in reader:
                if sample_index >= len(row):
                    continue
                sample = row[sample_index].strip()
                if sample and sample not in seen:
                    seen.add(sample)
                    samples.append(sample)
            return _Sheet(path, fields, tuple(samples))
    except (OSError, UnicodeError, csv.Error, StopIteration):
        return None


def _find_samplesheet(paths: list[Path]) -> _Sheet | None:
    for path in paths:
        sheet = _read_samplesheet(path)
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
    files: DatasetFiles, sheet: _Sheet | None, task_text: str | None
) -> tuple[DataKind, Evidence]:
    matched = _match_kind(task_text or "")
    if matched:
        kind, token = matched
        return kind, Evidence(source="task_text", detail=f"task text mentions '{token}'")
    if sheet is not None and "condition" in sheet.fields:
        return DataKind.RNASEQ, Evidence(
            source="samplesheet", detail=f"'condition' column in {sheet.path.name}"
        )
    matched = _match_kind(" ".join(path.name for path in files.fastqs))
    if matched:
        kind, token = matched
        return kind, Evidence(source="filenames", detail=f"fastq filenames mention '{token}'")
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


def _median_read_length(files: DatasetFiles) -> tuple[int | None, int]:
    lengths: list[int] = []
    probed = 0
    for path in files.fastqs[:_MAX_PROBED_FILES]:
        probe = probe_fastq(path)
        probed += 1
        if probe.read_length is not None:
            lengths.append(probe.read_length)
    if not lengths:
        return None, probed
    return round(statistics.median(lengths)), probed


def _samples(files: DatasetFiles, sheet: _Sheet | None) -> tuple[Path | None, list[str]]:
    if sheet is not None:
        return sheet.path, list(sheet.samples)
    samples: list[str] = []
    seen: set[str] = set()
    for path in files.fastqs:
        stem = fastq_stem(path)
        if mate_number(path) is not None:
            stem = _MATE_SUFFIX.sub("", stem)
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
) -> DataProfile:
    """Profile a dataset directory: kind, layout, samples, organism matches.

    Kind is inferred in priority order: task-text keywords, a samplesheet
    `condition` column, fastq filenames, then unknown. All findings are
    metadata-only; no pipeline is launched and no network is used.
    """
    root = Path(data_dir)
    files = discover_dataset(root)
    sheet = _find_samplesheet(files.samplesheets)

    kind, kind_evidence = _infer_kind(files, sheet, task_text)
    layout = _infer_layout(files)
    read_length, probed = _median_read_length(files)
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
