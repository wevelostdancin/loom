"""Real-world bio data: GEO/SRA/ENA records and functional interpretation.

The literature tool answers "what was published"; these two tools answer the
next questions a study design asks: where the raw data lives (GEO series, SRA
runs, ENA FASTQ links) and what a gene list means (Enrichr terms, STRING
interactions). Both ride the session's NetworkTools transport, cache and
politeness, so a repeated lookup costs nothing and every URL passes the same
SSRF floor.

A record lookup is read-only. A download writes into the workspace, so it is a
NETWORK effect the operator approves; it is bounded by a per-file cap and by
the session DiskBudget, and every written file carries its sha256. Errors are
ToolResult(ok=False) with a code, never exceptions: the model reads the reason
and tries another form instead of crashing the run.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from loom.agent.policy import DiskBudget
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.agent.tools.network import (
    NCBI_MIN_INTERVAL_S,
    HttpTransport,
    NetworkTools,
    _external,
    _require,
    _validate_public_url,
)

__all__ = ["BioBasesTools", "DataSourcesArgs", "EnrichmentArgs"]

NCBI_EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
ENA_FILEREPORT = "https://www.ebi.ac.uk/ena/portal/api/filereport"
ENRICHR_BASE = "https://maayanlab.cloud/Enrichr"
STRING_NETWORK = "https://string-db.org/api/json/network"
GEO_MATRIX = "https://ftp.ncbi.nlm.nih.gov/geo/series"
GEO_SOFT = "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi"

#: Enrichr libraries this tool exposes: the three a design decision cites.
ENRICHR_LIBRARIES = frozenset({"GO_Biological_Process_2023", "KEGG_2021_Human", "Reactome_2022"})
#: A gene list is a query, not a dataset: both limits keep one call bounded.
MAX_GENES = 2000
MAX_STRING_GENES = 400
#: Rows of one lookup and files of one download.
DEFAULT_ROWS = 25
MAX_ROWS = 500
MAX_DOWNLOAD_FILES = 10

_GEO_ACCESSION = re.compile(r"GSE\d{1,7}")
_SRA_ACCESSION = re.compile(r"(?:SRP|PRJNA|SRR|ERR|DRP|PRJEB|ERP)\d+")
_ENA_ACCESSION = re.compile(r"(?:PRJNA|PRJEB|SRP|ERP|ERR|SRR|DRP|DRR)\d+")
_SAFE_FILENAME = re.compile(r"[^A-Za-z0-9._-]+")


class _Failure(Exception):
    """A readable refusal with the code the model and the journal both read."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class DataSourcesArgs(ToolArgs):
    action: Literal["geo_series", "sra_runs", "ena_fastq", "download"]
    #: GSE/SRP/PRJNA/ERR accession of the record a lookup action works on.
    accession: str = ""
    #: Public http(s) URLs of a download action; the SSRF floor checks each one.
    urls: list[str] = Field(default_factory=list, max_length=MAX_DOWNLOAD_FILES)
    #: Workspace-relative directory a download writes into.
    dest: str = ""
    max_mb: int = Field(default=100, ge=1, le=500)
    #: Rows (runs/files) returned by a lookup; 0 means the default.
    limit: int = Field(default=0, ge=0, le=MAX_ROWS)


class EnrichmentArgs(ToolArgs):
    action: Literal["enrichr", "string_network"]
    genes: list[str] = Field(default_factory=list, max_length=MAX_GENES)
    library: Literal["GO_Biological_Process_2023", "KEGG_2021_Human", "Reactome_2022"] = (
        "GO_Biological_Process_2023"
    )
    #: Number of background genes; 0 means the library default (and a warning).
    background: int = Field(default=0, ge=0, le=100_000)
    species: int = Field(default=9606, ge=1, le=1_000_000)
    limit: int = Field(default=10, ge=1, le=100)


def _limit(args: Mapping[str, Any]) -> int:
    return max(1, min(int(args.get("limit") or DEFAULT_ROWS), MAX_ROWS))


def _text_field(record: Mapping[str, Any], name: str) -> str:
    value = record.get(name)
    return str(value).strip() if value is not None else ""


def _int_field(record: Mapping[str, Any], name: str) -> int:
    try:
        return int(record.get(name) or 0)
    except (TypeError, ValueError):
        return 0


def _json_payload(text: str, what: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise _Failure("invalid_response", f"{what}: upstream did not return JSON ({exc})") from exc


def _mapping(value: Any, what: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _Failure("invalid_response", f"{what}: upstream returned an unexpected payload")
    return value


def _table_rows(text: str, delimiter: str, what: str) -> list[dict[str, str]]:
    """Rows of one CSV/TSV payload with every value stripped to a string."""
    if not text.strip():
        raise _Failure("not_found", f"{what}: upstream returned an empty table")
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames:
        raise _Failure("invalid_response", f"{what}: upstream returned no table header")
    rows: list[dict[str, str]] = []
    for row in reader:
        cleaned = {
            str(key): str(value or "").strip() for key, value in row.items() if key is not None
        }
        if cleaned:
            rows.append(cleaned)
    return rows


def _esummary_record(payload: Any, what: str) -> Mapping[str, Any]:
    """The one record of an NCBI esummary response, whichever UID it carries."""
    result = _mapping(_mapping(payload, what).get("result"), f"{what} result")
    uids = result.get("uids")
    if isinstance(uids, list):
        for uid in uids:
            record = result.get(str(uid))
            if isinstance(record, Mapping):
                return record
    for key, value in result.items():
        if key != "uids" and isinstance(value, Mapping):
            return value
    raise _Failure("not_found", f"{what}: NCBI returned no summary for this record")


def _geo_samples(raw: Any, limit: int) -> list[dict[str, str]]:
    """Sample accessions, titles and groups when the GEO summary carries them."""
    samples: list[dict[str, str]] = []
    if not isinstance(raw, list):
        return samples
    for item in raw[:limit]:
        if isinstance(item, Mapping):
            samples.append(
                {
                    "accession": _text_field(item, "accession")
                    or _text_field(item, "geo_accession"),
                    "title": _text_field(item, "title"),
                    "group": _text_field(item, "source_name") or _text_field(item, "group"),
                }
            )
        elif isinstance(item, str):
            samples.append({"accession": item.strip(), "title": "", "group": ""})
    return samples


def _geo_matrix_url(accession: str) -> str:
    """The series-matrix URL: GEO buckets GSE12nnn for GSE12345."""
    digits = accession[3:]
    bucket = f"GSE{digits[:-3]}nnn" if len(digits) > 3 else "GSEnnn"
    return f"{GEO_MATRIX}/{bucket}/{accession}/matrix/{accession}_series_matrix.txt.gz"


def _sra_run(row: Mapping[str, str]) -> dict[str, str]:
    return {
        "run": row.get("Run", ""),
        "experiment": row.get("Experiment", ""),
        "sample": row.get("Sample", ""),
        "spots": row.get("spots", ""),
        "bases": row.get("bases", ""),
        "organism": row.get("ScientificName", ""),
        "library": row.get("LibraryStrategy", ""),
    }


def _ena_files(row: Mapping[str, str], remaining: int) -> list[dict[str, str]]:
    """One entry per FASTQ file: ENA gives ftp paths, we also offer https."""
    paths = [item.strip() for item in row.get("fastq_ftp", "").split(";") if item.strip()]
    sizes = [item.strip() for item in row.get("fastq_bytes", "").split(";") if item.strip()]
    files: list[dict[str, str]] = []
    for index, path in enumerate(paths[: max(0, remaining)]):
        if path.startswith("ftp://"):
            https = path.replace("ftp://", "https://", 1)
            ftp = path
        elif path.startswith("https://") or path.startswith("http://"):
            https = path
            ftp = path.replace("https://", "ftp://", 1).replace("http://", "ftp://", 1)
        else:
            https = f"https://{path}"
            ftp = f"ftp://{path}"
        files.append(
            {
                "run": row.get("run_accession", ""),
                "https": https,
                "ftp": ftp,
                "bytes": sizes[index] if index < len(sizes) else "",
                "read_count": row.get("read_count", ""),
            }
        )
    return files


def _download_name(url: str, index: int) -> str:
    name = Path(urllib.parse.urlsplit(url).path).name
    safe = _SAFE_FILENAME.sub("_", name).strip("._-") or f"file-{index}"
    return safe[:120]


def _genes(raw: Any) -> list[str]:
    values: list[str] = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            text = str(item).strip()
            if text:
                values.append(text)
    if not values:
        raise _Failure("invalid_arguments", "genes must be a non-empty list of gene symbols")
    if len(values) > MAX_GENES:
        raise _Failure("too_many_genes", f"at most {MAX_GENES} genes per call")
    seen: set[str] = set()
    unique: list[str] = []
    for gene in values:
        key = gene.upper()
        if key not in seen:
            seen.add(key)
            unique.append(gene)
    return unique


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _enrichr_terms(payload: Any, library: str, limit: int) -> list[dict[str, Any]]:
    """Top Enrichr terms with both p-values and the overlapping genes."""
    document = _mapping(payload, "enrichr enrich")
    entries = document.get(library)
    if not isinstance(entries, list):
        entries = next((value for value in document.values() if isinstance(value, list)), None)
    if not isinstance(entries, list):
        raise _Failure("invalid_response", f"enrichr enrich returned no terms for {library}")
    terms: list[dict[str, Any]] = []
    for entry in entries[:limit]:
        if not isinstance(entry, (list, tuple)) or len(entry) < 3:
            continue
        overlap = entry[5] if len(entry) > 5 and isinstance(entry[5], list) else []
        p_value = _as_float(entry[2])
        terms.append(
            {
                "term": str(entry[1]),
                "p_value": p_value,
                "adjusted_p": _as_float(entry[6]) if len(entry) > 6 else p_value,
                "overlap": [str(gene) for gene in overlap],
                "overlap_count": len(overlap),
            }
        )
    if not terms:
        raise _Failure("not_found", f"enrichr enrich: no enriched terms in {library}")
    return terms


def _string_edges(payload: Any) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Edges of one STRING network and the degree of every node on them."""
    if not isinstance(payload, list):
        raise _Failure("invalid_response", "STRING returned an unexpected payload")
    edges: list[dict[str, Any]] = []
    degrees: dict[str, int] = {}
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        first = _text_field(item, "preferredName_A")
        second = _text_field(item, "preferredName_B")
        if not first or not second:
            continue
        edges.append({"a": first, "b": second, "score": _as_float(item.get("score")) or 0.0})
        degrees[first] = degrees.get(first, 0) + 1
        degrees[second] = degrees.get(second, 0) + 1
    return edges, degrees


class BioBasesTools:
    """GEO/SRA/ENA lookups, bounded downloads and gene-list enrichment."""

    def __init__(
        self,
        *,
        network: NetworkTools | None = None,
        transport: HttpTransport | None = None,
        cache_dir: str | Path | None = None,
        workspace: str | Path | None = None,
        timeout_s: float = 20.0,
        disk_budget: DiskBudget | None = None,
        min_interval_s: float = NCBI_MIN_INTERVAL_S,
        ncbi_api_key: str = "",
        ncbi_email: str = "",
    ) -> None:
        # One transport, cache and politeness layer for every bio source: a
        # second HTTP client would double the cache and skip the SSRF floor.
        self._network = network or NetworkTools(
            transport=transport,
            cache_dir=cache_dir,
            workspace=workspace,
            timeout_s=timeout_s,
            disk_budget=disk_budget,
            min_interval_s=min_interval_s,
            ncbi_api_key=ncbi_api_key,
            ncbi_email=ncbi_email,
        )

    def register(self, registry: ToolRegistry) -> None:
        """Add the data_sources and enrichment tools to the session registry."""
        registry.register(
            ToolSpec(
                name="data_sources",
                description=(
                    "Real-world sequencing data: a GEO series (GSE) with sample titles and "
                    "the series-matrix link, SRA runs (SRP/PRJNA) with spots/bases, ENA "
                    "FASTQ https/ftp links (PRJNA/SRP/ERR), or a bounded download of public "
                    "files into the workspace with sha256. Downloads need operator approval."
                ),
                effect=ToolEffect.NETWORK,
                args_model=DataSourcesArgs,
                run=self.data_sources,
            )
        )
        registry.register(
            ToolSpec(
                name="enrichment",
                description=(
                    "Functional interpretation of a gene list: Enrichr over GO/KEGG/Reactome "
                    "(adjusted p-value, overlap) or a STRING protein interaction network with "
                    "node degrees."
                ),
                effect=ToolEffect.NETWORK,
                args_model=EnrichmentArgs,
                run=self.enrichment,
                parallel_safe=True,
            )
        )

    # -- data sources --------------------------------------------------------

    def data_sources(self, args: Mapping[str, Any]) -> ToolResult:
        action = str(args.get("action"))
        try:
            if action == "geo_series":
                return self._geo_series(str(args.get("accession") or ""), _limit(args))
            if action == "sra_runs":
                return self._sra_runs(str(args.get("accession") or ""), _limit(args))
            if action == "ena_fastq":
                return self._ena_fastq(str(args.get("accession") or ""), _limit(args))
            if action == "download":
                return self._download(args)
        except _Failure as exc:
            return ToolResult(ok=False, error_code=exc.code, error=f"data_sources {action}: {exc}")
        except (RuntimeError, ValueError, OSError, csv.Error) as exc:
            return ToolResult(
                ok=False, error_code="upstream", error=f"data_sources {action}: {exc}"
            )
        return ToolResult(
            ok=False,
            error_code="invalid_action",
            error=f"data_sources: unknown action {action!r}",
        )

    def _geo_series(self, accession: str, limit: int) -> ToolResult:
        """One GEO series: metadata, samples and the matrix a model can open."""
        gse = _require(accession, "accession").upper()
        if not _GEO_ACCESSION.fullmatch(gse):
            raise _Failure("invalid_accession", "geo_series needs a GSE accession (GSE12345)")
        search = _json_payload(
            self._network._ncbi(
                "esearch.fcgi",
                {"db": "gds", "term": f"{gse}[Accession]", "retmode": "json", "retmax": "1"},
            ),
            "geo_series esearch",
        )
        esearch = _mapping(
            _mapping(search, "geo_series esearch").get("esearchresult"),
            "geo_series esearchresult",
        )
        ids = esearch.get("idlist")
        if not isinstance(ids, list) or not ids:
            raise _Failure("not_found", f"geo_series: NCBI knows no series {gse}")
        summary = _json_payload(
            self._network._ncbi(
                "esummary.fcgi", {"db": "gds", "id": str(ids[0]), "retmode": "json"}
            ),
            "geo_series esummary",
        )
        record = _esummary_record(summary, "geo_series")
        title = _text_field(record, "title")
        organism = _text_field(record, "taxon") or _text_field(record, "organism")
        platform = (
            _text_field(record, "gpl")
            or _text_field(record, "platform")
            or _text_field(record, "GPL")
        )
        n_samples = _int_field(record, "n_samples")
        samples = _geo_samples(record.get("samples"), limit)
        matrix_url = _geo_matrix_url(gse)
        soft_url = f"{GEO_SOFT}?" + urllib.parse.urlencode(
            {"acc": gse, "targ": "self", "form": "text", "view": "brief"}
        )
        lines = [f"{gse}: {title or 'untitled'}"]
        if organism:
            lines.append(f"organism: {organism}")
        if platform:
            lines.append(f"platform: {platform}")
        lines.append(f"samples: {n_samples or len(samples)}")
        if summary_text := _text_field(record, "summary"):
            lines.append(f"summary: {summary_text}")
        if samples:
            lines.append("sample titles:")
            lines.extend(
                f"  {sample['accession'] or '-'} {sample['title']} {sample['group']}".rstrip()
                for sample in samples
            )
        lines.append(f"series matrix: {matrix_url}")
        lines.append(f"SOFT: {soft_url}")
        return ToolResult(
            ok=True,
            output=_external("geo", gse, "\n".join(lines)),
            summary=f"geo_series {gse}: {n_samples or len(samples)} sample(s)",
            data={
                "source": "geo",
                "action": "geo_series",
                "accession": gse,
                "title": title,
                "summary": _text_field(record, "summary"),
                "organism": organism,
                "platform": platform,
                "n_samples": n_samples,
                "samples": samples,
                "series_matrix_url": matrix_url,
                "soft_url": soft_url,
            },
        )

    def _sra_runs(self, accession: str, limit: int) -> ToolResult:
        """SRA runs of one study: the runinfo table E-utilities serves as CSV."""
        study = _require(accession, "accession").upper()
        if not _SRA_ACCESSION.fullmatch(study):
            raise _Failure("invalid_accession", "sra_runs needs an SRP/PRJNA/SRR/ERR accession")
        search = _json_payload(
            self._network._ncbi(
                "esearch.fcgi",
                {"db": "sra", "term": study, "retmode": "json", "retmax": str(limit)},
            ),
            "sra_runs esearch",
        )
        esearch = _mapping(
            _mapping(search, "sra_runs esearch").get("esearchresult"),
            "sra_runs esearchresult",
        )
        ids = esearch.get("idlist")
        if not isinstance(ids, list) or not ids:
            raise _Failure("not_found", f"sra_runs: NCBI knows no runs for {study}")
        table = self._network._ncbi(
            "efetch.fcgi",
            {
                "db": "sra",
                "id": ",".join(str(item) for item in ids),
                "rettype": "runinfo",
                "retmode": "text",
            },
        )
        rows = _table_rows(table, ",", "sra_runs runinfo")
        if "Run" not in rows[0]:
            raise _Failure("invalid_response", "sra_runs: the runinfo table has no Run column")
        runs = [_sra_run(row) for row in rows[:limit]]
        lines = [f"{study}: {len(runs)} run(s)"]
        for run in runs:
            lines.append(
                f"{run['run']} experiment={run['experiment']} sample={run['sample']} "
                f"spots={run['spots']} bases={run['bases']}"
            )
        return ToolResult(
            ok=True,
            output=_external("sra", study, "\n".join(lines)),
            summary=f"sra_runs {study}: {len(runs)} run(s)",
            data={
                "source": "sra",
                "action": "sra_runs",
                "accession": study,
                "count": len(runs),
                "runs": runs,
            },
        )

    def _ena_fastq(self, accession: str, limit: int) -> ToolResult:
        """Direct FASTQ links of one ENA study, as https and ftp URLs."""
        study = _require(accession, "accession").upper()
        if not _ENA_ACCESSION.fullmatch(study):
            raise _Failure(
                "invalid_accession", "ena_fastq needs a PRJNA/PRJEB/SRP/ERP/ERR accession"
            )
        url = _validate_public_url(
            ENA_FILEREPORT
            + "?"
            + urllib.parse.urlencode(
                {
                    "accession": study,
                    "result": "read_run",
                    "fields": "run_accession,fastq_ftp,fastq_bytes,read_count",
                    "format": "tsv",
                }
            )
        )
        rows = _table_rows(self._network._text(url), "\t", "ena_fastq")
        files: list[dict[str, str]] = []
        for row in rows:
            files.extend(_ena_files(row, limit - len(files)))
            if len(files) >= limit:
                break
        if not files:
            raise _Failure("not_found", f"ena_fastq: ENA has no FASTQ files for {study}")
        lines = [f"{study}: {len(files)} FASTQ file(s)"]
        for item in files:
            lines.append(
                f"{item['run']} {item['https']} ({item['bytes'] or '?'} bytes, "
                f"reads={item['read_count'] or '?'})"
            )
        return ToolResult(
            ok=True,
            output=_external("ena", study, "\n".join(lines)),
            summary=f"ena_fastq {study}: {len(files)} file(s)",
            data={
                "source": "ena",
                "action": "ena_fastq",
                "accession": study,
                "count": len(files),
                "files": files,
            },
        )

    def _download(self, args: Mapping[str, Any]) -> ToolResult:
        """Download public files into the workspace, each with a sha256."""
        raw_urls = args.get("urls")
        urls = (
            [str(item).strip() for item in raw_urls if str(item).strip()]
            if isinstance(raw_urls, (list, tuple))
            else []
        )
        if not urls:
            raise _Failure("invalid_arguments", "download needs at least one url")
        if len(urls) > MAX_DOWNLOAD_FILES:
            raise _Failure(
                "invalid_arguments", f"download accepts at most {MAX_DOWNLOAD_FILES} urls"
            )
        workspace = self._network._workspace
        if workspace is None:
            raise _Failure("no_workspace", "the session workspace is not configured")
        raw_dest = str(args.get("dest") or "").strip() or "downloads"
        dest = Path(raw_dest)
        if dest.is_absolute() or ".." in dest.parts:
            raise _Failure("unsafe_path", "dest must be relative and stay inside the workspace")
        directory = (workspace / dest).resolve()
        if directory != workspace and workspace not in directory.parents:
            raise _Failure("unsafe_path", "dest escapes the workspace")
        limit_bytes = max(1, min(int(args.get("max_mb") or 100), 500)) * 1024 * 1024
        budget = self._network._disk_budget
        files: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        for index, url in enumerate(urls, start=1):
            try:
                safe_url = _validate_public_url(url)
                payload = self._network._fetch(
                    safe_url, transport=self._network._download_transport
                )
                if len(payload) > limit_bytes:
                    raise _Failure(
                        "too_large",
                        f"{safe_url} is larger than {limit_bytes // (1024 * 1024)} MB",
                    )
                refusal = budget.refuse("download", len(payload)) if budget is not None else None
                if refusal is not None:
                    raise _Failure("disk_budget", refusal)
                target = directory / _download_name(safe_url, index)
                if target.exists():
                    target = directory / f"{index}-{target.name}"
                directory.mkdir(parents=True, exist_ok=True)
                temporary = target.with_suffix(target.suffix + ".tmp")
                temporary.write_bytes(payload)
                temporary.replace(target)
                if budget is not None:
                    budget.add_download(len(payload))
                files.append(
                    {
                        "url": safe_url,
                        "path": target.relative_to(workspace).as_posix(),
                        "size": len(payload),
                        "sha256": hashlib.sha256(payload).hexdigest(),
                    }
                )
            except _Failure as exc:
                errors.append({"url": url, "code": exc.code, "error": str(exc)})
            except ValueError as exc:
                # The SSRF floor refuses a scheme, a local host or a private IP.
                errors.append({"url": url, "code": "unsafe_url", "error": str(exc)})
            except (RuntimeError, OSError) as exc:
                errors.append({"url": url, "code": "upstream", "error": str(exc)})
        if not files:
            first = errors[0]
            return ToolResult(
                ok=False,
                error_code=first["code"],
                error=f"download: {first['error']}",
                data={
                    "source": "download",
                    "action": "download",
                    "files": [],
                    "errors": errors,
                },
            )
        lines = [
            f"{item['path']} ({item['size']} bytes, sha256 {item['sha256']})" for item in files
        ]
        if errors:
            lines.append(
                f"{len(errors)} URL(s) failed: "
                + "; ".join(f"{item['url']}: {item['error']}" for item in errors)
            )
        return ToolResult(
            ok=True,
            output=_external("download", raw_dest, "\n".join(lines)),
            summary=f"download: {len(files)} file(s), {sum(item['size'] for item in files)} bytes",
            data={"source": "download", "action": "download", "files": files, "errors": errors},
            artifacts=tuple(item["path"] for item in files),
        )

    # -- enrichment ----------------------------------------------------------

    def enrichment(self, args: Mapping[str, Any]) -> ToolResult:
        action = str(args.get("action"))
        try:
            if action == "enrichr":
                return self._enrichr(args)
            if action == "string_network":
                return self._string_network(args)
        except _Failure as exc:
            return ToolResult(ok=False, error_code=exc.code, error=f"enrichment {action}: {exc}")
        except (RuntimeError, ValueError, OSError) as exc:
            return ToolResult(ok=False, error_code="upstream", error=f"enrichment {action}: {exc}")
        return ToolResult(
            ok=False,
            error_code="invalid_action",
            error=f"enrichment: unknown action {action!r}",
        )

    def _enrichr(self, args: Mapping[str, Any]) -> ToolResult:
        """Enrichr: upload the list, then read the ranked terms of one library."""
        genes = _genes(args.get("genes"))
        library = str(args.get("library") or "GO_Biological_Process_2023")
        if library not in ENRICHR_LIBRARIES:
            raise _Failure("invalid_library", f"library must be one of {sorted(ENRICHR_LIBRARIES)}")
        background = max(0, int(args.get("background") or 0))
        limit = max(1, min(int(args.get("limit") or 10), 100))
        body = urllib.parse.urlencode(
            {"genes": "\n".join(genes), "description": "loom enrichment"}
        ).encode("utf-8")
        added = _json_payload(
            self._network._text(
                _validate_public_url(f"{ENRICHR_BASE}/addList"),
                method="POST",
                body=body,
                content_type="application/x-www-form-urlencoded",
            ),
            "enrichr addList",
        )
        user_list_id = _mapping(added, "enrichr addList").get("userListId")
        if user_list_id is None:
            raise _Failure("invalid_response", "enrichr addList returned no userListId")
        params = {"userListId": str(user_list_id), "backgroundType": library}
        if background:
            params["background"] = str(background)
        enrich_url = _validate_public_url(
            f"{ENRICHR_BASE}/enrich?" + urllib.parse.urlencode(params)
        )
        terms = _enrichr_terms(
            _json_payload(self._network._text(enrich_url), "enrichr enrich"), library, limit
        )
        warning = ""
        if not background:
            warning = (
                "WARNING: no background was supplied; the p-values assume the library's "
                "default background and are indicative only -- pass background=<number of "
                "tested genes> for a defensible interpretation."
            )
        lines = [f"enrichr {library}: {len(genes)} gene(s), top {len(terms)} term(s)"]
        for index, term in enumerate(terms, start=1):
            adjusted = "n/a" if term["adjusted_p"] is None else f"{term['adjusted_p']:.3g}"
            p_value = "n/a" if term["p_value"] is None else f"{term['p_value']:.3g}"
            overlap = ", ".join(term["overlap"][:10])
            lines.append(
                f"{index}. {term['term']} (adjusted p={adjusted}, p={p_value}, "
                f"overlap {term['overlap_count']}: {overlap})"
            )
        if warning:
            lines.append(warning)
        data: dict[str, Any] = {
            "source": "enrichr",
            "action": "enrichr",
            "library": library,
            "gene_count": len(genes),
            "background": background,
            "terms": terms,
        }
        if warning:
            data["warning"] = warning
        return ToolResult(
            ok=True,
            output=_external("enrichr", f"{library} {len(genes)} genes", "\n".join(lines)),
            summary=f"enrichr {library}: {len(terms)} term(s)",
            data=data,
        )

    def _string_network(self, args: Mapping[str, Any]) -> ToolResult:
        """STRING: the interaction edges of a gene list and every node's degree."""
        genes = _genes(args.get("genes"))
        if len(genes) > MAX_STRING_GENES:
            raise _Failure(
                "too_many_genes", f"string_network accepts at most {MAX_STRING_GENES} genes"
            )
        species = int(args.get("species") or 9606)
        if species < 1:
            raise _Failure("invalid_species", "species must be a positive NCBI taxon id")
        url = _validate_public_url(
            STRING_NETWORK
            + "?"
            + urllib.parse.urlencode(
                {
                    "identifiers": "\r".join(genes),
                    "species": str(species),
                    "caller_identity": "loom",
                }
            )
        )
        edges, degrees = _string_edges(_json_payload(self._network._text(url), "string network"))
        lines = [f"STRING network (species {species}): {len(genes)} gene(s), {len(edges)} edge(s)"]
        for edge in edges:
            lines.append(f"{edge['a']} -- {edge['b']} (score {edge['score']:.3f})")
        if degrees:
            ranked = sorted(degrees.items(), key=lambda item: (-item[1], item[0]))
            lines.append("degrees: " + ", ".join(f"{gene}={count}" for gene, count in ranked))
        else:
            lines.append("no interactions above the confidence threshold")
        return ToolResult(
            ok=True,
            output=_external("string", f"{len(genes)} genes species {species}", "\n".join(lines)),
            summary=f"string_network: {len(edges)} edge(s)",
            data={
                "source": "string",
                "action": "string_network",
                "species": species,
                "count": len(edges),
                "edges": edges,
                "degrees": degrees,
            },
        )
