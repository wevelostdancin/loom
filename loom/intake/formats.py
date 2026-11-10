"""Deterministic format detection and cheap, capped summaries of dataset files.

Universal intake must answer "what is in this folder?" without an LLM, the
network or a full pass over the data. Every reader here is capped by a byte
budget and a record budget, so a multi-gigabyte file costs about the same as a
tiny one; "truncated" in the metrics says when the caps were hit.

Heavy readers (pysam, duckdb) are imported lazily: a folder of FASTA files
must not pay for the alignment stack, and a missing optional dependency is a
summary with an error, never an exception.
"""

from __future__ import annotations

import csv
import gzip
import io
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

from loom.intake.quality import measure_reads

__all__ = ["FormatSummary", "detect_format", "summarize_file"]

_GZIP_MAGIC = b"\x1f\x8b"
#: HDF5 container of AnnData (h5ad); a matrix, not a text format.
_HDF5_MAGIC = b"\x89HDF\r\n\x1a\n"
_BOM = b"\xef\xbb\xbf"
#: Bytes read from one file before the summary stops: a genome is not read whole.
_MAX_BYTES = 64 * 1024 * 1024
#: One line longer than this is not a line of a text format: never buffer it.
_MAX_LINE = 1_000_000
_SNIFF_BYTES = 4096
_MAX_SEQUENCES = 10_000
_MAX_VARIANTS = 10_000
_MAX_FEATURES = 100_000
_MAX_TABLE_ROWS = 10_000
_MAX_IDS = 5
_MAX_COLUMNS = 20
_MAX_CONTIGS = 20
_MAX_SEQIDS = 20

_EXTENSION_FORMATS: dict[str, str] = {
    ".fasta": "fasta",
    ".fa": "fasta",
    ".fna": "fasta",
    ".faa": "fasta",
    ".fnn": "fasta",
    ".ffn": "fasta",
    ".frn": "fasta",
    ".mpfa": "fasta",
    ".fastq": "fastq",
    ".fq": "fastq",
    ".bam": "bam",
    ".cram": "cram",
    ".vcf": "vcf",
    ".bcf": "bcf",
    ".gff": "gff",
    ".gff3": "gff",
    ".gtf": "gtf",
    ".csv": "csv",
    ".tsv": "tsv",
    ".parquet": "parquet",
    ".h5ad": "h5ad",
}

_DNA = frozenset("ACGTN")
_RNA = frozenset("ACGUN")
#: IUPAC ambiguity codes still mean DNA/RNA, not protein: a genome full of R/Y
#: must not be reported as a protein file.
_IUPAC_DNA = frozenset("ACGTNRYKMSWBDHV")
_IUPAC_RNA = frozenset("ACGUNRYKMSWBDHV")


@dataclass(frozen=True)
class FormatSummary:
    """What a cheap pass over one file found.

    ok=False plus error describes an unusable file ("empty", "unreadable",
    "malformed") or an unavailable reader ("pysam unavailable", "duckdb
    unavailable"). fmt="unknown" with ok=True is a file the platform simply
    does not interpret, which is not an error.
    """

    path: Path
    fmt: str
    ok: bool = False
    error: str | None = None
    metrics: dict[str, Any] = field(default_factory=dict)


def _plain_suffix(name: str) -> str:
    """Lowercased suffix of a name, with one trailing gzip suffix removed."""
    lower = name.lower()
    if lower.endswith(".gz"):
        lower = lower[:-3]
    return Path(lower).suffix


def _decode(head: bytes) -> str | None:
    """Decode a byte prefix as text, or None when it looks binary."""
    if not head or b"\x00" in head:
        return None
    try:
        return head.decode("utf-8")
    except UnicodeDecodeError:
        return head.decode("latin-1")


def _peek(path: Path, limit: int = _SNIFF_BYTES) -> bytes:
    """First bytes of a file, decompressed once when the container is gzip.

    BAM and BCF are BGZF (gzip) containers, so their magic lives inside the
    compressed stream; decompressing a bounded prefix is what lets the same
    sniff recognise both plain and compressed files.
    """
    try:
        with path.open("rb") as handle:
            head = handle.read(limit)
    except OSError:
        return b""
    if head[:2] != _GZIP_MAGIC:
        return head
    try:
        with gzip.open(path, "rb") as handle:
            return handle.read(limit)
    except (OSError, EOFError, zlib.error):
        return b""


def _sniff(head: bytes) -> str | None:
    """Strong format marker at the start of the content, if any."""
    if head.startswith(b"BAM\x01"):
        return "bam"
    if head.startswith(b"CRAM"):
        return "cram"
    if head.startswith(b"BCF\x02"):
        return "bcf"
    if head.startswith(b"PAR1"):
        return "parquet"
    if head.startswith(_HDF5_MAGIC):
        return "h5ad"
    text = head.removeprefix(_BOM)
    if text.startswith(b"##fileformat=VCF"):
        return "vcf"
    if text.startswith(b"##gff-version"):
        return "gff"
    if text.startswith(b">"):
        return "fasta"
    if text.startswith(b"@"):
        return "fastq"
    return None


def _first_line(head: bytes) -> str:
    text = _decode(head)
    if not text:
        return ""
    return text.splitlines()[0] if text.splitlines() else ""


def _is_delimited_text(head: bytes) -> bool:
    """A text prefix whose first line carries a column delimiter."""
    text = _decode(head)
    if not text:
        return False
    printable = sum(1 for char in text[:512] if char.isprintable() or char in "\t\r\n")
    if printable < 0.9 * min(len(text), 512):
        return False
    first = _first_line(head)
    return any(delimiter in first for delimiter in ("\t", ",", ";"))


def detect_format(path: str | Path) -> str:
    """Best-effort format of one file; never raises.

    The content wins over the extension when it carries a strong marker (a
    FASTA saved as .txt is still FASTA, a BGZF BAM is recognised inside the
    gzip container). Without a marker the extension decides, then a delimited
    text file is a generic table and everything else is unknown.
    """
    target = Path(path)
    head = _peek(target)
    sniffed = _sniff(head)
    if sniffed is not None:
        return sniffed
    by_name = _EXTENSION_FORMATS.get(_plain_suffix(target.name))
    if by_name is not None:
        return by_name
    if _is_delimited_text(head):
        return "table"
    return "unknown"


@contextmanager
def _open_text(path: Path) -> Iterator[TextIO]:
    """Text lines of a plain or gzip file; replacement chars, never a decode error."""
    with path.open("rb") as raw:
        magic = raw.read(2)
        raw.seek(0)
        if magic == _GZIP_MAGIC:
            with (
                gzip.GzipFile(fileobj=raw) as compressed,
                io.TextIOWrapper(
                    compressed, encoding="utf-8", errors="replace", newline=""
                ) as text,
            ):
                yield text
        else:
            with io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="") as text:
                yield text


class _BoundedText:
    """Line reader that stops at the byte budget and reports whether it did."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.consumed = 0
        self.truncated = False

    def lines(self) -> Iterator[str]:
        """Yield lines until EOF or the byte budget is exhausted."""
        with _open_text(self._path) as handle:
            while True:
                line = handle.readline(_MAX_LINE)
                if not line:
                    return
                self.consumed += len(line)
                if self.consumed > _MAX_BYTES:
                    self.truncated = True
                    return
                yield line


def _n50(lengths: list[int], total: int) -> int | None:
    """Length at which the cumulative length reaches half the total."""
    if not lengths:
        return None
    threshold = total / 2
    running = 0
    for length in sorted(lengths, reverse=True):
        running += length
        if running >= threshold:
            return length
    return None


def _alphabet(letters: set[str]) -> str:
    """DNA/RNA/protein from the letters actually seen in the sequences."""
    if not letters:
        return "unknown"
    if letters <= _DNA or letters <= _IUPAC_DNA:
        return "DNA"
    if letters <= _RNA or letters <= _IUPAC_RNA:
        return "RNA"
    return "protein"


def _summarize_fasta(path: Path) -> FormatSummary:
    ids: list[str] = []
    lengths: list[int] = []
    letters: set[str] = set()
    current = 0
    reader = _BoundedText(path)
    try:
        for line in reader.lines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith(">"):
                if ids:
                    lengths.append(current)
                if len(ids) >= _MAX_SEQUENCES:
                    reader.truncated = True
                    break
                ids.append(stripped[1:].split(maxsplit=1)[0])
                current = 0
            else:
                sequence = stripped.upper()
                current += len(sequence)
                letters.update(sequence)
    except (OSError, EOFError, zlib.error):
        return FormatSummary(path=path, fmt="fasta", error="unreadable")
    if not ids:
        error = "empty" if reader.consumed == 0 else "malformed"
        return FormatSummary(path=path, fmt="fasta", error=error)
    lengths.append(current)
    total = sum(lengths)
    metrics: dict[str, Any] = {
        "n_sequences": len(lengths),
        "total_length": total,
        "n50": _n50(lengths, total),
        "alphabet": _alphabet(letters),
        "min_length": min(lengths),
        "max_length": max(lengths),
        "first_ids": ids[:_MAX_IDS],
        # Contig names for the cross-file naming check: the display list above
        # is five names, which is too short to compare two naming schemes.
        "first_contigs": ids[:_MAX_CONTIGS],
        "truncated": reader.truncated,
    }
    return FormatSummary(path=path, fmt="fasta", ok=True, metrics=metrics)


def _summarize_fastq(path: Path) -> FormatSummary:
    measured = measure_reads(path)
    metrics: dict[str, Any] = {
        "n_reads_sampled": measured.n_reads_sampled,
        "read_length": measured.read_length,
        "mean_quality": measured.mean_quality,
        "q30_fraction": measured.q30_fraction,
        "gc_fraction": measured.gc_fraction,
        "adapter_hit": measured.adapter_hit,
    }
    return FormatSummary(
        path=path, fmt="fastq", ok=measured.valid, error=measured.error, metrics=metrics
    )


def _summarize_alignment(path: Path, fmt: str) -> FormatSummary:
    try:
        import pysam
    except ImportError:
        return FormatSummary(path=path, fmt=fmt, error="pysam unavailable")

    mode = "rc" if fmt == "cram" else "rb"
    try:
        with pysam.AlignmentFile(str(path), mode) as handle:
            references = [str(name) for name in (handle.references or ())]
            indexed = bool(handle.has_index())
    except PermissionError:
        return FormatSummary(path=path, fmt=fmt, error="unreadable")
    except (OSError, ValueError, TypeError):
        return FormatSummary(path=path, fmt=fmt, error="malformed")

    mapped: int | None = None
    unmapped: int | None = None
    if indexed:
        try:
            mapped = 0
            unmapped = 0
            stats = pysam.idxstats(str(path))
            rows = stats.splitlines() if isinstance(stats, str) else stats
            for row in rows:
                columns = row.split("\t")
                if len(columns) < 4:
                    continue
                mapped += int(columns[2])
                unmapped += int(columns[3])
        except (OSError, ValueError, TypeError):
            # The file opens but the index is stale: counts are unavailable,
            # the file itself is still summarised.
            mapped = None
            unmapped = None

    metrics: dict[str, Any] = {
        "n_references": len(references),
        "first_contigs": references[:_MAX_CONTIGS],
        "mapped": mapped,
        "unmapped": unmapped,
        # Only an indexed file knows its read count without a full pass.
        "n_reads": None if mapped is None or unmapped is None else mapped + unmapped,
        "indexed": indexed,
    }
    return FormatSummary(path=path, fmt=fmt, ok=True, metrics=metrics)


def _vcf_contig_id(line: str) -> str | None:
    """ID of a ##contig=<ID=chr1,length=...> meta line, if it has one."""
    body = line.partition("<")[2].rstrip(">\r\n")
    for part in body.split(","):
        key, _, value = part.partition("=")
        if key.strip() == "ID":
            return value.strip() or None
    return None


def _summarize_vcf(path: Path) -> FormatSummary:
    samples: list[str] = []
    contigs: list[str] = []
    n_variants = 0
    reader = _BoundedText(path)
    try:
        for line in reader.lines():
            if line.startswith("##"):
                # The header declares the contigs a VCF was called against;
                # reading it is cheaper and more complete than waiting for a
                # variant on every chromosome.
                if line.startswith("##contig="):
                    identifier = _vcf_contig_id(line)
                    if (
                        identifier is not None
                        and identifier not in contigs
                        and len(contigs) < _MAX_CONTIGS
                    ):
                        contigs.append(identifier)
                continue
            if line.startswith("#CHROM"):
                samples = line.rstrip("\r\n").split("\t")[9:]
                continue
            if line.startswith("#") or not line.strip():
                continue
            chrom = line.split("\t", 1)[0]
            if chrom not in contigs and len(contigs) < _MAX_CONTIGS:
                contigs.append(chrom)
            n_variants += 1
            if n_variants >= _MAX_VARIANTS:
                reader.truncated = True
                break
    except (OSError, EOFError, zlib.error):
        return FormatSummary(path=path, fmt="vcf", error="unreadable")
    metrics: dict[str, Any] = {
        "n_variants": n_variants,
        "samples": samples,
        "contigs": contigs,
        "truncated": reader.truncated,
    }
    return FormatSummary(path=path, fmt="vcf", ok=True, metrics=metrics)


def _summarize_bcf(path: Path) -> FormatSummary:
    try:
        import pysam
    except ImportError:
        return FormatSummary(path=path, fmt="bcf", error="pysam unavailable")
    try:
        with pysam.VariantFile(str(path)) as handle:
            samples = [str(sample) for sample in handle.header.samples]
            contigs = [str(name) for name in handle.header.contigs][:_MAX_CONTIGS]
            n_variants = 0
            truncated = False
            for _ in handle:
                n_variants += 1
                if n_variants >= _MAX_VARIANTS:
                    truncated = True
                    break
    except PermissionError:
        return FormatSummary(path=path, fmt="bcf", error="unreadable")
    except (OSError, ValueError, TypeError):
        return FormatSummary(path=path, fmt="bcf", error="malformed")
    metrics: dict[str, Any] = {
        "n_variants": n_variants,
        "samples": samples,
        "contigs": contigs,
        "truncated": truncated,
    }
    return FormatSummary(path=path, fmt="bcf", ok=True, metrics=metrics)


def _summarize_h5ad(path: Path) -> FormatSummary:
    """Matrix shape and obs columns of an AnnData file; h5py reads headers only."""
    try:
        import h5py
    except ImportError:
        return FormatSummary(path=path, fmt="h5ad", error="h5py unavailable")
    try:
        with h5py.File(str(path), "r") as handle:
            obs = handle.get("obs")
            var = handle.get("var")
            n_obs = len(obs) if obs is not None else None
            n_vars = len(var) if var is not None else None
            columns = [str(name) for name in list(obs.keys())[:_MAX_COLUMNS]] if obs else []
            shape = _h5ad_shape(handle.get("X"))
    except PermissionError:
        return FormatSummary(path=path, fmt="h5ad", error="unreadable")
    except (OSError, KeyError, ValueError, TypeError):
        return FormatSummary(path=path, fmt="h5ad", error="malformed")
    metrics: dict[str, Any] = {
        "n_obs": n_obs,
        "n_vars": n_vars,
        "shape": shape,
        "obs_columns": columns,
    }
    return FormatSummary(path=path, fmt="h5ad", ok=True, metrics=metrics)


def _h5ad_shape(matrix: Any) -> list[int] | None:
    """(n_obs, n_vars) of X: a dataset, or a sparse group carrying attrs["shape"]."""
    if matrix is None:
        return None
    raw = getattr(matrix, "shape", None)
    if raw is None:
        raw = matrix.attrs.get("shape")
    if raw is None:
        return None
    try:
        return [int(value) for value in raw]
    except (TypeError, ValueError):
        return None


def _summarize_gff(path: Path, fmt: str) -> FormatSummary:
    seqids: list[str] = []
    feature_counts: dict[str, int] = {}
    n_features = 0
    reader = _BoundedText(path)
    try:
        for line in reader.lines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            columns = stripped.split("\t")
            if len(columns) < 9:
                # A malformed row is skipped: one bad line must not hide the rest.
                continue
            seqid, feature = columns[0], columns[2]
            if seqid not in seqids and len(seqids) < _MAX_SEQIDS:
                seqids.append(seqid)
            feature_counts[feature] = feature_counts.get(feature, 0) + 1
            n_features += 1
            if n_features >= _MAX_FEATURES:
                reader.truncated = True
                break
    except (OSError, EOFError, zlib.error):
        return FormatSummary(path=path, fmt=fmt, error="unreadable")
    metrics: dict[str, Any] = {
        "seqids": seqids,
        "feature_counts": feature_counts,
        "n_genes": feature_counts.get("gene", 0),
        "n_cds": feature_counts.get("CDS", 0),
        "n_features": n_features,
        "truncated": reader.truncated,
    }
    return FormatSummary(path=path, fmt=fmt, ok=True, metrics=metrics)


def _table_delimiter(fmt: str, path: Path) -> str:
    """Delimiter of a table: the extension when known, the first line otherwise."""
    if fmt == "tsv":
        return "\t"
    if fmt == "csv":
        return ","
    first = _first_line(_peek(path))
    if first.count("\t") >= first.count(",") and "\t" in first:
        return "\t"
    return ","


def _summarize_table(path: Path, fmt: str) -> FormatSummary:
    delimiter = _table_delimiter(fmt, path)
    reader = _BoundedText(path)
    try:
        rows = csv.reader(reader.lines(), delimiter=delimiter)
        header = next(rows, None)
        if header is None:
            return FormatSummary(path=path, fmt=fmt, error="empty")
        n_rows = 0
        for row in rows:
            if not row:
                continue
            n_rows += 1
            if n_rows >= _MAX_TABLE_ROWS:
                reader.truncated = True
                break
    except (OSError, EOFError, zlib.error):
        return FormatSummary(path=path, fmt=fmt, error="unreadable")
    except csv.Error:
        return FormatSummary(path=path, fmt=fmt, error="malformed")
    metrics: dict[str, Any] = {
        "n_rows": n_rows,
        "n_columns": len(header),
        "columns": [name.strip() for name in header[:_MAX_COLUMNS]],
        "truncated": reader.truncated,
    }
    return FormatSummary(path=path, fmt=fmt, ok=True, metrics=metrics)


def _summarize_parquet(path: Path) -> FormatSummary:
    try:
        import duckdb
    except ImportError:
        return FormatSummary(path=path, fmt="parquet", error="duckdb unavailable")
    connection = duckdb.connect()
    try:
        description = connection.execute(
            "SELECT * FROM read_parquet(?) LIMIT 0", [str(path)]
        ).description
        columns = [str(column[0]) for column in description]
        row = connection.execute("SELECT count(*) FROM read_parquet(?)", [str(path)]).fetchone()
        n_rows = int(row[0]) if row is not None else 0
    except Exception:
        # duckdb raises its own Error hierarchy (and OSError for missing files):
        # a broken parquet is a summary with an error, not a crash.
        return FormatSummary(path=path, fmt="parquet", error="malformed")
    finally:
        connection.close()
    metrics: dict[str, Any] = {
        "n_rows": n_rows,
        "n_columns": len(columns),
        "columns": columns[:_MAX_COLUMNS],
    }
    return FormatSummary(path=path, fmt="parquet", ok=True, metrics=metrics)


def summarize_file(path: str | Path) -> FormatSummary:
    """Summarize one file; a missing/empty/broken file is reported, never raised.

    Blocking decisions belong to the caller: this function only says whether
    the file could be read and what it contains.
    """
    target = Path(path)
    fmt = detect_format(target)
    try:
        if not target.is_file():
            return FormatSummary(path=target, fmt=fmt, error="unreadable")
        if target.stat().st_size == 0:
            return FormatSummary(path=target, fmt=fmt, error="empty")
    except OSError:
        return FormatSummary(path=target, fmt=fmt, error="unreadable")
    try:
        if fmt == "fasta":
            return _summarize_fasta(target)
        if fmt == "fastq":
            return _summarize_fastq(target)
        if fmt in ("bam", "cram"):
            return _summarize_alignment(target, fmt)
        if fmt == "vcf":
            return _summarize_vcf(target)
        if fmt == "bcf":
            return _summarize_bcf(target)
        if fmt in ("gff", "gtf"):
            return _summarize_gff(target, fmt)
        if fmt == "h5ad":
            return _summarize_h5ad(target)
        if fmt == "parquet":
            return _summarize_parquet(target)
        if fmt in ("csv", "tsv", "table"):
            return _summarize_table(target, fmt)
    except Exception:
        # The contract is "never raise": one malformed file must not abort a
        # folder-wide profile.
        return FormatSummary(path=target, fmt=fmt, error="malformed")
    return FormatSummary(path=target, fmt=fmt, ok=True, metrics={})
