"""Load file-backed expected results for a reproducibility verdict (§12).

``analysis.yaml`` (or a paper manifest) can point at machine-readable expected
results instead of the flat ``ground_truth`` label map. Paths in
:class:`~loom.registry.loader.ExpectedResults` are resolved relative to the
manifest directory, i.e. the directory of the ``analysis.yaml`` that declared
them (see :func:`loom.provenance.finalize.finalize_provenance` for the exact
resolution order).

Accepted formats (deterministic, stdlib ``csv`` only — no pandas):

- ``.txt`` — one label per line (a DE gene list or a genus list). Blank lines
  and ``#`` comment lines are skipped.
- ``.tsv`` / ``.csv`` — a delimited table with or without a header row:

  - with a header, the label column is the first column whose name is one of
    ``gene``, ``gene_id``, ``geneid``, ``genus``, ``taxon``, ``taxon_name``,
    ``label``, ``id``, ``feature``, ``feature_id``, ``name``; a numeric value
    column is recognised by ``log2fc``, ``log2_fc``, ``logFC`` (also
    ``log2_fold_change``). Header names are matched case-insensitively and
    with spaces normalised to underscores;
  - without a header, the first column is the label and, when present, the
    second column is the numeric value (``label<TAB>value``);
  - a one-column table without a header is a plain label list.

Parsing rules, applied uniformly: surrounding whitespace is stripped, empty
rows and ``#`` comment rows are ignored, labels are deduplicated, and two
occurrences of the same label with different values raise :class:`ValueError`
with the file path and line number. Malformed numeric values are rejected the
same way (the message names the file and the 1-based line from the source,
header included).
"""

from __future__ import annotations

import csv
import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loom.registry.loader import ExpectedResults

__all__ = ["load_expected_results"]

logger = logging.getLogger(__name__)

#: Header names (normalised: lowercase, spaces → ``_``) that denote labels.
_LABEL_ALIASES = frozenset(
    {
        "gene",
        "gene_id",
        "geneid",
        "genus",
        "taxon",
        "taxon_name",
        "label",
        "id",
        "feature",
        "feature_id",
        "name",
    }
)

#: Header names (normalised) that denote the numeric log2 fold-change value.
_VALUE_ALIASES = frozenset({"log2fc", "log2_fc", "logfc", "log2_fold_change", "log2foldchange"})

#: Suffixes with one label per line.
_TEXT_SUFFIXES = frozenset({".txt"})

#: Delimited table suffixes → the ``csv`` delimiter.
_TABLE_DELIMITERS = {".tsv": "\t", ".csv": ","}


@dataclass(frozen=True)
class _ParsedFile:
    """Labels (in first-seen order) and label → numeric values from one file."""

    labels: list[str]
    values: dict[str, float]


def _normalise_header(name: str) -> str:
    """Header cell → comparison key (lowercase, spaces → underscores)."""
    return "_".join(name.strip().lower().split())


def _error(path: Path, lineno: int, message: str) -> ValueError:
    """Malformed-content error carrying the file path and 1-based line."""
    return ValueError(f"{path}:{lineno}: {message}")


def _parse_float(path: Path, lineno: int, raw: str) -> float:
    """Parse one numeric cell; reject non-finite and non-numeric values."""
    try:
        value = float(raw)
    except ValueError as exc:
        raise _error(path, lineno, f"invalid log2FC value {raw!r}") from exc
    if not math.isfinite(value):
        raise _error(path, lineno, f"non-finite log2FC value {raw!r}")
    return value


def _add_value(
    path: Path,
    lineno: int,
    values: dict[str, float],
    label: str,
    value: float,
) -> None:
    """Record ``label → value``, rejecting a conflicting duplicate."""
    existing = values.get(label)
    if existing is not None and existing != value:
        raise _error(
            path,
            lineno,
            f"duplicate label {label!r} with conflicting values {existing!r} and {value!r}",
        )
    values[label] = value


def _read_text(path: Path) -> _ParsedFile:
    """Parse a ``.txt`` file: one label per line, ``#`` comments skipped."""
    labels: list[str] = []
    seen: set[str] = set()
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for raw in handle:
            label = raw.strip()
            if not label or label.startswith("#"):
                continue
            if label not in seen:
                seen.add(label)
                labels.append(label)
    return _ParsedFile(labels=labels, values={})


def _read_table(path: Path, delimiter: str, *, require_values: bool) -> _ParsedFile:
    """Parse a delimited table with or without a header row.

    ``require_values`` is set for the log2FC table: every data row must then
    carry a numeric value. For a label-only file (DE gene / genus list) a
    recognised value column is still parsed, but a blank cell is tolerated.
    """
    rows: list[tuple[int, list[str]]] = []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle, delimiter=delimiter)
        for record in reader:
            cells = [cell.strip() for cell in record]
            if not any(cells):
                continue
            if cells[0].startswith("#"):
                continue
            rows.append((reader.line_num, cells))
    if not rows:
        return _ParsedFile(labels=[], values={})

    _, first_cells = rows[0]
    normalised = [_normalise_header(cell) for cell in first_cells]
    header = any(cell in _LABEL_ALIASES or cell in _VALUE_ALIASES for cell in normalised)
    if header:
        label_index = next(
            (index for index, cell in enumerate(normalised) if cell in _LABEL_ALIASES),
            0,
        )
        value_index = next(
            (index for index, cell in enumerate(normalised) if cell in _VALUE_ALIASES),
            None,
        )
        data = rows[1:]
    else:
        label_index = 0
        value_index = 1 if len(first_cells) >= 2 else None
        data = rows

    labels: list[str] = []
    seen: set[str] = set()
    values: dict[str, float] = {}
    for lineno, cells in data:
        label = cells[label_index] if label_index < len(cells) else ""
        if not label:
            raise _error(path, lineno, "missing label in the first (label) column")
        if label not in seen:
            seen.add(label)
            labels.append(label)
        if value_index is None:
            continue
        raw_value = cells[value_index] if value_index < len(cells) else ""
        if not raw_value:
            if require_values:
                raise _error(path, lineno, f"missing log2FC value for {label!r}")
            continue
        _add_value(path, lineno, values, label, _parse_float(path, lineno, raw_value))
    return _ParsedFile(labels=labels, values=values)


def _read_expected_file(path: Path, *, require_values: bool = False) -> _ParsedFile:
    """Dispatch by suffix to the text or table parser."""
    suffix = path.suffix.lower()
    if suffix in _TEXT_SUFFIXES:
        if require_values:
            raise _error(path, 1, "a .txt file has no log2FC value column")
        return _read_text(path)
    delimiter = _TABLE_DELIMITERS.get(suffix)
    if delimiter is None:
        raise _error(
            path,
            1,
            f"unsupported expected-results format {suffix!r}: use .txt, .tsv or .csv",
        )
    return _read_table(path, delimiter, require_values=require_values)


def _resolve(declared: str | None, base_dir: Path) -> Path | None:
    """Resolve a declared path against the manifest directory.

    Absolute paths are used as-is (``Path`` composition keeps them absolute).
    ``None`` means "not declared"; a declared file that does not exist is
    omitted too (the returned mapping simply lacks that key) with a warning,
    so a missing paper artifact degrades the verdict instead of failing the
    whole finalization.
    """
    if declared is None:
        return None
    path = Path(declared)
    if not path.is_absolute():
        path = base_dir / path
    if not path.is_file():
        logger.warning("%s: expected-results file not found — key omitted", path)
        return None
    return path


def load_expected_results(spec: ExpectedResults, base_dir: Path) -> dict[str, Any]:
    """Load declared expected-results files into the ``compute_verdict`` mapping.

    Args:
        spec: Validated ``analysis.expected_results`` entry.
        base_dir: Directory the declared paths are relative to (normally the
            directory of the manifest that declared them).

    Returns:
        ``{"de_genes": set[str], "log2fc": dict[str, float],
        "taxa_genus": set[str], "thresholds": dict[str, float]}``. Keys whose
        file was not declared are omitted; ``thresholds`` is always present
        (possibly empty) and mirrors ``spec.metrics``.

    Raises:
        ValueError: Malformed content; the message includes ``path:line``.

    """
    loaded: dict[str, Any] = {}

    de_genes = _resolve(spec.de_genes, base_dir)
    if de_genes is not None:
        loaded["de_genes"] = set(_read_expected_file(de_genes).labels)

    log2fc = _resolve(spec.log2fc, base_dir)
    if log2fc is not None:
        parsed = _read_expected_file(log2fc, require_values=True)
        if not parsed.values:
            raise _error(log2fc, 1, "no numeric log2FC value column found")
        loaded["log2fc"] = parsed.values

    taxa_genus = _resolve(spec.taxa_genus, base_dir)
    if taxa_genus is not None:
        loaded["taxa_genus"] = set(_read_expected_file(taxa_genus).labels)

    loaded["thresholds"] = {str(name): float(value) for name, value in spec.metrics.items()}
    return loaded
