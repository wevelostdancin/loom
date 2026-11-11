"""Gene identity: one agreed locus or an explicit conflict, never a guess.

An Explore session asked a simple question -- which locus does OsNAC9 name -- and
the platform answered with four different failures: Ensembl Plants returned HTTP
400 for the symbol, rest.ensembl.org xrefs timed out, the RAP-DB host did not
resolve, UniProt's search came back empty and NCBI Gene returned a NEWENTRY
placeholder as if it were a record. The agent then almost attributed one gene's
numbers to another.

This tool is the single read-only place that answers that question. It asks
every source it has (RAP-DB, UniProt, NCBI Gene, Ensembl Plants), prints one
line per source, and then states one of three things: the sources agree on a
locus; they disagree and the observation opens with an explicit conflict; or
nothing was resolved. A NEWENTRY placeholder is never a fact. A failed source is
reported per source -- a timeout or a DNS failure costs that source, not the
answer -- and no source's silence is filled with a guess.
"""

from __future__ import annotations

import html
import json
import re
import threading
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from loom.agent.tools.base import (
    INVALID_ARGUMENTS,
    ToolArgs,
    ToolEffect,
    ToolRegistry,
    ToolResult,
    ToolSpec,
)
from loom.agent.tools.network import _validate_public_url

__all__ = ["GeneIdentityArgs", "GeneIdentityTools"]

RAPDB_BASE = "https://rapdb.dna.naro.go.jp"
UNIPROT_SEARCH = "https://rest.uniprot.org/uniprotkb/search"
UNIPROT_ENTRY = "https://rest.uniprot.org/uniprotkb"
NCBI_EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
NCBI_GENE = "https://www.ncbi.nlm.nih.gov/gene"
ENSEMBL_REST = "https://rest.ensembl.org"

#: Seconds one source may spend answering; the budget covers all its HTTP calls.
SOURCE_TIMEOUT_S = 10.0
#: Claims one source may contribute before the table stops being useful.
MAX_CLAIMS_PER_SOURCE = 3

#: The RAP-DB / IRGSP locus (Os03g0815100) and the MSU/RGAP locus
#: (LOC_Os03g60080) are different namespaces; only their chromosome can be
#: compared without a cross-reference, so it is used as the consistency check.
RAP_LOCUS = re.compile(r"^Os(\d{2})g(\d{7})$")
MSU_LOCUS = re.compile(r"^LOC_Os(\d{2})g(\d{5})$")
_RAP_IN_TEXT = re.compile(r"\bOs\d{2}g\d{7}\b")
_MSU_IN_TEXT = re.compile(r"\bLOC_Os\d{2}g\d{5}\b")
_SYMBOL = re.compile(r"^[A-Za-z][A-Za-z0-9_.\-/]{0,39}$")
_LOCUS_LINK = re.compile(r"locus/\?name=(Os\d{2}g\d{7})")
_RAPDB_SYMBOLS = re.compile(
    r"Gene\s+Symbol\(s\)\s*:?\s*(.*?)(?:Gene\s+Name\(s\)|Transcript\s+variants|$)",
    re.IGNORECASE,
)

#: The one sentence a placeholder deserves: it is an NCBI bookkeeping record.
NEWENTRY_NOTE = "NCBI вернул заглушку NEWENTRY — это не запись гена"

#: Ensembl Plants is served by rest.ensembl.org under these species names.
_SPECIES = {
    "oryza sativa": "oryza_sativa",
    "arabidopsis thaliana": "arabidopsis_thaliana",
    "zea mays": "zea_mays",
    "glycine max": "glycine_max",
    "hordeum vulgare": "hordeum_vulgare",
    "triticum aestivum": "triticum_aestivum",
    "solanum lycopersicum": "solanum_lycopersicum",
    "sorghum bicolor": "sorghum_bicolor",
    "brassica napus": "brassica_napus",
    "medicago truncatula": "medicago_truncatula",
}


class _SourceError(Exception):
    """One source failed; the failure is reported, never raised to the model."""


class GeneIdentityArgs(ToolArgs):
    """At least one of symbol/locus: the tool refuses an empty query."""

    #: Gene symbol as the paper or the user spells it (OsNAC9, SNAC1).
    symbol: str | None = None
    #: RAP-DB locus (Os03g0815100) or MSU locus (LOC_Os03g60080).
    locus: str | None = None
    organism: str = "Oryza sativa"


@dataclass(frozen=True)
class _Query:
    symbol: str
    locus: str
    organism: str


@dataclass(frozen=True)
class _Claim:
    """One source's statement: these symbols sit at this locus."""

    source: str
    symbols: tuple[str, ...]
    locus: str
    uniprot: str
    url: str
    #: MSU locus when the source names one separately from the RAP locus.
    msu: str = ""

    def has_symbol(self, symbol: str) -> bool:
        key = symbol.casefold()
        return any(item.casefold() == key for item in self.symbols)


@dataclass
class _Answer:
    """What one source said, including why it said nothing."""

    source: str
    url: str
    claims: list[_Claim] = field(default_factory=list)
    note: str = ""
    error: str = ""


def _unique(values: Iterable[str]) -> tuple[str, ...]:
    """Case-insensitive de-duplication that keeps the first spelling."""
    seen: set[str] = set()
    kept: list[str] = []
    for value in values:
        text = value.strip()
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            kept.append(text)
    return tuple(kept)


def _json(text: str, what: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise _SourceError(f"{what}: ответ не JSON ({exc})") from exc


def _html_text(page: str) -> str:
    """Readable text of a page: tags, scripts and entities out of the way."""
    text = re.sub(r"<script\b.*?</script>", " ", page, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<style\b.*?</style>", " ", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _chromosome(locus: str) -> str:
    match = RAP_LOCUS.fullmatch(locus) or MSU_LOCUS.fullmatch(locus)
    return match.group(1) if match else ""


def _species(organism: str) -> str:
    key = " ".join(organism.split()).casefold()
    if key.startswith("oryza sativa"):
        return "oryza_sativa"
    return _SPECIES.get(key, key.replace(" ", "_"))


def _rapdb_locus_url(locus: str) -> str:
    return f"{RAPDB_BASE}/locus/?name={urllib.parse.quote(locus)}"


def _rapdb_search_url(symbol: str) -> str:
    return f"{RAPDB_BASE}/search/?q={urllib.parse.quote(symbol)}"


def _uniprot_url(query: _Query) -> str:
    if query.locus:
        term = f'({query.locus}) AND organism_name:"{query.organism}"'
    else:
        term = (
            f"(gene:{query.symbol} OR gene_exact:{query.symbol}) "
            f'AND organism_name:"{query.organism}"'
        )
    return f"{UNIPROT_SEARCH}?" + urllib.parse.urlencode(
        {"query": term, "format": "json", "size": str(MAX_CLAIMS_PER_SOURCE)}
    )


def _ncbi_term(query: _Query) -> str:
    subject = query.locus or query.symbol
    return f"{subject}[All Fields] AND {query.organism}[Organism]"


def _ncbi_search_url(query: _Query) -> str:
    return f"{NCBI_EUTILS}/esearch.fcgi?" + urllib.parse.urlencode(
        {"db": "gene", "term": _ncbi_term(query), "retmode": "json", "retmax": "5", "tool": "loom"}
    )


def _ensembl_lookup_url(gene_id: str) -> str:
    return f"{ENSEMBL_REST}/lookup/id/{urllib.parse.quote(gene_id)}?content-type=application/json"


def _ensembl_symbol_url(species: str, symbol: str) -> str:
    return (
        f"{ENSEMBL_REST}/xrefs/symbol/{urllib.parse.quote(species)}/"
        f"{urllib.parse.quote(symbol)}?content-type=application/json"
    )


def _ensembl_url(query: _Query) -> str:
    if query.locus:
        return _ensembl_lookup_url(query.locus)
    return _ensembl_symbol_url(_species(query.organism), query.symbol)


def _primary_url(source: str, query: _Query) -> str:
    if source == "rapdb":
        return _rapdb_locus_url(query.locus) if query.locus else _rapdb_search_url(query.symbol)
    if source == "uniprot":
        return _uniprot_url(query)
    if source == "ncbi":
        return _ncbi_search_url(query)
    return _ensembl_url(query)


def _claim_matches(claim: _Claim, query: _Query) -> bool:
    """A claim counts only if it answers what was asked.

    With a locus, the locus is the identity that must match; with a symbol only,
    the source must actually name that symbol (a substring hit is not identity).
    """
    if query.locus:
        wanted = query.locus.casefold()
        return claim.locus.casefold() == wanted or (
            bool(claim.msu) and claim.msu.casefold() == wanted
        )
    return claim.has_symbol(query.symbol)


def _is_newentry(name: str, description: str) -> bool:
    key = name.strip().casefold()
    if key == "newentry" or key.startswith("newentry"):
        return True
    return description.strip().casefold().startswith("record to support submission of generifs")


def _rapdb_locus_claim(page: str, locus: str, url: str) -> _Claim | None:
    """One RAP-DB locus page: its symbol list, or nothing if it is not that page."""
    text = _html_text(page)
    if not re.search(rf"\b{re.escape(locus)}\b", text):
        return None
    match = _RAPDB_SYMBOLS.search(text)
    symbols: list[str] = []
    if match is not None:
        for token in re.split(r"[,;|]", match.group(1)[:400]):
            value = token.strip()
            if _SYMBOL.fullmatch(value) and value.casefold() not in {
                "gene",
                "symbol",
                "name",
                "locus",
                "description",
                "transcript",
                "rap",
                "cgsnl",
                "oryzabase",
            }:
                symbols.append(value)
    msu_match = _MSU_IN_TEXT.search(text)
    return _Claim(
        source="rapdb",
        symbols=_unique(symbols),
        locus=locus,
        uniprot="",
        url=url,
        msu=msu_match.group(0) if msu_match else "",
    )


def _rapdb_search_loci(page: str) -> list[str]:
    """Loci linked from a RAP-DB keyword-search page, in result order."""
    return list(dict.fromkeys(_LOCUS_LINK.findall(page)))


def _collect_locus(value: str, rap: list[str], msu: list[str]) -> None:
    if RAP_LOCUS.fullmatch(value):
        rap.append(value)
    elif MSU_LOCUS.fullmatch(value):
        msu.append(value)


def _uniprot_claim(record: Mapping[str, Any], url: str) -> _Claim | None:
    accession = str(record.get("primaryAccession") or "").strip()
    symbols: list[str] = []
    rap: list[str] = []
    msu: list[str] = []
    for gene in record.get("genes") or []:
        if not isinstance(gene, Mapping):
            continue
        name = gene.get("geneName")
        if isinstance(name, Mapping) and str(name.get("value") or "").strip():
            symbols.append(str(name.get("value") or "").strip())
        for synonym in gene.get("synonyms") or []:
            if isinstance(synonym, Mapping) and str(synonym.get("value") or "").strip():
                symbols.append(str(synonym.get("value") or "").strip())
        for locus_name in gene.get("orderedLocusNames") or []:
            if isinstance(locus_name, Mapping):
                _collect_locus(str(locus_name.get("value") or "").strip(), rap, msu)
    description = record.get("proteinDescription")
    if isinstance(description, Mapping):
        recommended = description.get("recommendedName")
        if isinstance(recommended, Mapping):
            for short in recommended.get("shortNames") or []:
                if isinstance(short, Mapping) and str(short.get("value") or "").strip():
                    symbols.append(str(short.get("value") or "").strip())
    for xref in record.get("uniProtKBCrossReferences") or []:
        if not isinstance(xref, Mapping) or str(xref.get("database") or "") != "EnsemblPlants":
            continue
        for prop in xref.get("properties") or []:
            if isinstance(prop, Mapping) and str(prop.get("key") or "") == "GeneId":
                _collect_locus(str(prop.get("value") or "").strip(), rap, msu)
    locus = rap[0] if rap else (msu[0] if msu else "")
    if not locus:
        return None
    entry_url = f"{UNIPROT_ENTRY}/{urllib.parse.quote(accession)}" if accession else url
    return _Claim(
        source="uniprot",
        symbols=_unique(item for item in symbols if _SYMBOL.fullmatch(item)),
        locus=locus,
        uniprot=accession,
        url=entry_url,
        msu=msu[0] if msu else "",
    )


def _ncbi_claim(record: Mapping[str, Any], uid: str) -> _Claim | None:
    name = str(record.get("name") or "").strip()
    description = str(record.get("description") or "").strip()
    aliases = str(record.get("otheraliases") or "")
    designations = str(record.get("otherdesignations") or "")
    blob = " ".join([name, description, aliases, designations])
    rap = list(dict.fromkeys(_RAP_IN_TEXT.findall(blob)))
    msu = list(dict.fromkeys(_MSU_IN_TEXT.findall(blob)))
    locus = rap[0] if rap else (msu[0] if msu else "")
    if not locus:
        return None
    symbols: list[str] = []
    if name and not re.fullmatch(r"LOC\d+", name):
        symbols.append(name)
    symbols.extend(alias.strip() for alias in aliases.split(","))
    symbols.append(str(record.get("nomenclaturesymbol") or "").strip())
    return _Claim(
        source="ncbi",
        symbols=_unique(item for item in symbols if _SYMBOL.fullmatch(item)),
        locus=locus,
        uniprot="",
        url=f"{NCBI_GENE}/{urllib.parse.quote(uid)}",
        msu=msu[0] if msu else "",
    )


def _ensembl_claim(record: Any, url: str, uniprot: str) -> _Claim | None:
    if not isinstance(record, Mapping):
        return None
    gene_id = str(record.get("id") or "").strip()
    if not gene_id:
        return None
    if not (RAP_LOCUS.fullmatch(gene_id) or MSU_LOCUS.fullmatch(gene_id)):
        return None
    display = str(record.get("display_name") or "").strip()
    return _Claim(
        source="ensembl",
        symbols=_unique([display]) if _SYMBOL.fullmatch(display) else (),
        locus=gene_id,
        uniprot=uniprot,
        url=url,
        msu=gene_id if MSU_LOCUS.fullmatch(gene_id) else "",
    )


def _agreed_locus(claims: list[_Claim]) -> str | None:
    """The one locus every claim supports, or None when the sources disagree.

    RAP and MSU ids cannot be converted into each other without a cross-
    reference, so their chromosomes are the only comparison available: a claim
    that puts the same gene on another chromosome is a disagreement.
    """
    rap: dict[str, str] = {}
    msu: dict[str, str] = {}
    for claim in claims:
        if RAP_LOCUS.fullmatch(claim.locus):
            rap.setdefault(claim.locus.casefold(), claim.locus)
        elif MSU_LOCUS.fullmatch(claim.locus):
            msu.setdefault(claim.locus.casefold(), claim.locus)
        if claim.msu and MSU_LOCUS.fullmatch(claim.msu):
            msu.setdefault(claim.msu.casefold(), claim.msu)
    if len(rap) > 1 or (not rap and len(msu) > 1):
        return None
    if rap:
        locus = next(iter(rap.values()))
        chromosome = _chromosome(locus)
        for claim in claims:
            if claim.msu and _chromosome(claim.msu) != chromosome:
                return None
        return locus
    return next(iter(msu.values())) if msu else None


def _table_rows(answers: list[_Answer]) -> list[str]:
    rows: list[str] = []
    for answer in answers:
        if not answer.claims:
            rows.append(f"{answer.source} | — | — | — | {answer.url}")
            continue
        for claim in answer.claims:
            rows.append(
                " | ".join(
                    [
                        answer.source,
                        ", ".join(claim.symbols) or "—",
                        claim.locus or "—",
                        claim.uniprot or "—",
                        claim.url,
                    ]
                )
            )
    return rows


def _notes(answers: list[_Answer]) -> list[str]:
    notes: list[str] = []
    for answer in answers:
        if answer.error:
            notes.append(f"{answer.source}: ошибка — {answer.error}")
        elif answer.note:
            notes.append(f"{answer.source}: {answer.note}")
    return notes


def _label(query: _Query) -> str:
    parts = []
    if query.symbol:
        parts.append(f"symbol={query.symbol}")
    if query.locus:
        parts.append(f"locus={query.locus}")
    parts.append(f"organism={query.organism}")
    return ", ".join(parts)


def _claim_data(claim: _Claim) -> dict[str, Any]:
    return {
        "source": claim.source,
        "symbols": list(claim.symbols),
        "locus": claim.locus,
        "msu": claim.msu,
        "uniprot": claim.uniprot,
        "url": claim.url,
    }


def _sources_data(answers: list[_Answer]) -> list[dict[str, Any]]:
    return [
        {
            "source": answer.source,
            "url": answer.url,
            "claims": len(answer.claims),
            "note": answer.note,
            "error": answer.error,
        }
        for answer in answers
    ]


def _failure_summary(answers: list[_Answer]) -> str:
    parts = []
    for answer in answers:
        if answer.error:
            parts.append(f"{answer.source} — ошибка: {answer.error}")
        elif answer.claims:
            parts.append(f"{answer.source} — {len(answer.claims)} запись(ей)")
        elif answer.note:
            parts.append(f"{answer.source} — {answer.note}")
        else:
            parts.append(f"{answer.source} — нет записи")
    return "; ".join(parts)


class GeneIdentityTools:
    """gene_identity: resolve a gene across RAP-DB, UniProt, NCBI and Ensembl.

    The fetch callable is the session's one HTTP transport (NetworkTools._text
    in production): it carries the cache, the politeness budget and the SSRF
    floor, and tests inject a fake in its place. Every source is read-only.
    """

    def __init__(self, *, fetch: Callable[[str], str], timeout_s: float = SOURCE_TIMEOUT_S) -> None:
        self._fetch = fetch
        self._timeout_s = timeout_s

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="gene_identity",
                description=(
                    "Resolve one gene across RAP-DB, UniProt, NCBI Gene and Ensembl Plants by "
                    "symbol and/or locus (at least one). Returns a per-source table and one "
                    "of: an agreed locus with provenance, an explicit identity conflict (no "
                    "winner is chosen), or not_found. A NEWENTRY placeholder is never a fact; "
                    "a timed-out source is reported, not guessed. Read-only."
                ),
                effect=ToolEffect.NETWORK,
                args_model=GeneIdentityArgs,
                run=self.run,
                parallel_safe=True,
            )
        )

    def run(self, args: Mapping[str, Any]) -> ToolResult:
        symbol = str(args.get("symbol") or "").strip()
        locus = str(args.get("locus") or "").strip()
        organism = str(args.get("organism") or "Oryza sativa").strip() or "Oryza sativa"
        if not symbol and not locus:
            return ToolResult(
                ok=False,
                error_code=INVALID_ARGUMENTS,
                error="gene_identity: нужен symbol и/или locus",
            )
        query = _Query(symbol=symbol, locus=locus, organism=organism)
        answers = [
            self._source("rapdb", self._rapdb, query),
            self._source("uniprot", self._uniprot, query),
            self._source("ncbi", self._ncbi, query),
            self._source("ensembl", self._ensembl, query),
        ]
        claims = [claim for answer in answers for claim in answer.claims]
        if not claims:
            return self._not_found(query, answers)
        locus_found = _agreed_locus(claims)
        if locus_found is None:
            return self._conflict(query, answers, claims)
        return self._resolved(query, answers, claims, locus_found)

    # -- source runner -------------------------------------------------------

    def _get(self, url: str) -> str:
        # The same SSRF floor every other outbound URL passes; the host is
        # fixed here, while the identifier in the path is model input.
        return self._fetch(_validate_public_url(url))

    def _with_timeout(self, call: Callable[[], _Answer]) -> _Answer:
        """Run one source under its own budget; a stuck source is a reported failure.

        A thread cannot be killed, so it is a daemon: the answer returns at the
        deadline and the leftover request dies with the process instead of
        holding the turn (or the test suite) hostage.
        """
        box: dict[str, Any] = {}

        def target() -> None:
            try:
                box["answer"] = call()
            except Exception as exc:  # every source failure is data, not a crash
                box["error"] = exc

        worker = threading.Thread(target=target, name="gene-identity", daemon=True)
        worker.start()
        worker.join(self._timeout_s)
        if worker.is_alive():
            raise _SourceError(f"источник не ответил за {self._timeout_s:g} с")
        error = box.get("error")
        if error is not None:
            if isinstance(error, _SourceError):
                raise error
            raise _SourceError(f"{type(error).__name__}: {error}")
        answer = box.get("answer")
        if not isinstance(answer, _Answer):
            raise _SourceError("источник вернул неожиданный результат")
        return answer

    def _source(self, name: str, call: Callable[[_Query], _Answer], query: _Query) -> _Answer:
        try:
            answer = self._with_timeout(lambda: call(query))
        except _SourceError as exc:
            return _Answer(source=name, url=_primary_url(name, query), error=str(exc))
        answer.source = name
        return answer

    # -- RAP-DB --------------------------------------------------------------

    def _rapdb(self, query: _Query) -> _Answer:
        if query.locus:
            url = _rapdb_locus_url(query.locus)
            claim = _rapdb_locus_claim(self._get(url), query.locus, url)
            if claim is None:
                return _Answer(source="rapdb", url=url, note=f"RAP-DB не знает локус {query.locus}")
            return _Answer(source="rapdb", url=url, claims=[claim])
        url = _rapdb_search_url(query.symbol)
        candidates = _rapdb_search_loci(self._get(url))
        if not candidates:
            return _Answer(
                source="rapdb", url=url, note=f"RAP-DB: поиск {query.symbol} не дал локуса"
            )
        claims: list[_Claim] = []
        for candidate in candidates[:MAX_CLAIMS_PER_SOURCE]:
            locus_url = _rapdb_locus_url(candidate)
            claim = _rapdb_locus_claim(self._get(locus_url), candidate, locus_url)
            if claim is not None and claim.has_symbol(query.symbol):
                claims.append(claim)
        note = ""
        if not claims:
            note = (
                f"RAP-DB: ни один из {len(candidates)} найденных локусов "
                f"не несёт символ {query.symbol}"
            )
        elif len(candidates) > MAX_CLAIMS_PER_SOURCE:
            note = f"RAP-DB: проверены первые {MAX_CLAIMS_PER_SOURCE} из {len(candidates)} локусов"
        return _Answer(source="rapdb", url=url, claims=claims, note=note)

    # -- UniProt -------------------------------------------------------------

    def _uniprot(self, query: _Query) -> _Answer:
        url = _uniprot_url(query)
        payload = _json(self._get(url), "uniprot")
        records = payload.get("results") if isinstance(payload, Mapping) else None
        if not isinstance(records, list) or not records:
            return _Answer(source="uniprot", url=url, note="UniProt: записей нет")
        claims: list[_Claim] = []
        for record in records[:MAX_CLAIMS_PER_SOURCE]:
            if not isinstance(record, Mapping):
                continue
            claim = _uniprot_claim(record, url)
            if claim is not None and _claim_matches(claim, query):
                claims.append(claim)
        note = "" if claims else "UniProt: ни одна запись не совпала с запросом"
        return _Answer(source="uniprot", url=url, claims=claims, note=note)

    # -- NCBI Gene -----------------------------------------------------------

    def _ncbi(self, query: _Query) -> _Answer:
        search_url = _ncbi_search_url(query)
        search = _json(self._get(search_url), "ncbi esearch")
        result = search.get("esearchresult") if isinstance(search, Mapping) else None
        ids = result.get("idlist") if isinstance(result, Mapping) else None
        if not isinstance(ids, list) or not ids:
            return _Answer(source="ncbi", url=search_url, note="NCBI Gene: записей нет")
        summary_url = f"{NCBI_EUTILS}/esummary.fcgi?" + urllib.parse.urlencode(
            {"db": "gene", "id": ",".join(str(item) for item in ids), "retmode": "json"}
        )
        summary = _json(self._get(summary_url), "ncbi esummary")
        result = summary.get("result") if isinstance(summary, Mapping) else None
        if not isinstance(result, Mapping):
            raise _SourceError("ncbi esummary: неожиданный ответ")
        id_list: list[Any] = ids
        uids_value = result.get("uids")
        uids: list[Any] = uids_value if isinstance(uids_value, list) else id_list
        claims: list[_Claim] = []
        notes: list[str] = []
        for uid in uids:
            record = result.get(str(uid))
            if not isinstance(record, Mapping):
                continue
            name = str(record.get("name") or "").strip()
            description = str(record.get("description") or "").strip()
            if _is_newentry(name, description):
                notes.append(NEWENTRY_NOTE)
                continue
            claim = _ncbi_claim(record, str(uid))
            if claim is not None and _claim_matches(claim, query):
                claims.append(claim)
        note = "; ".join(_unique(notes))
        if not claims:
            note = f"{note}; " if note else ""
            note += "NCBI Gene: совпавших записей нет"
        return _Answer(source="ncbi", url=summary_url, claims=claims, note=note)

    # -- Ensembl Plants ------------------------------------------------------

    def _ensembl(self, query: _Query) -> _Answer:
        species = _species(query.organism)
        if query.locus:
            url = _ensembl_lookup_url(query.locus)
            payload = _json(self._get(url), "ensembl lookup")
            if isinstance(payload, Mapping) and "error" in payload:
                return _Answer(source="ensembl", url=url, note=f"Ensembl: {payload['error']}")
            gene_id = str(payload.get("id") or "") if isinstance(payload, Mapping) else ""
            claim = _ensembl_claim(payload, url, self._ensembl_uniprot(gene_id))
            if claim is None:
                return _Answer(source="ensembl", url=url, note="Ensembl: локус не распознан")
            return _Answer(source="ensembl", url=url, claims=[claim])
        url = _ensembl_symbol_url(species, query.symbol)
        payload = _json(self._get(url), "ensembl xrefs")
        genes = (
            [
                str(item.get("id") or "")
                for item in payload
                if isinstance(item, Mapping) and str(item.get("type") or "") == "gene"
            ]
            if isinstance(payload, list)
            else []
        )
        genes = [gene for gene in genes if gene]
        if not genes:
            return _Answer(source="ensembl", url=url, note="Ensembl: символ не найден")
        claims: list[_Claim] = []
        for gene_id in genes[:MAX_CLAIMS_PER_SOURCE]:
            lookup_url = _ensembl_lookup_url(gene_id)
            claim = _ensembl_claim(
                _json(self._get(lookup_url), "ensembl lookup"),
                lookup_url,
                self._ensembl_uniprot(gene_id),
            )
            if claim is not None and claim.has_symbol(query.symbol):
                claims.append(claim)
        note = "" if claims else f"Ensembl: ни один из {len(genes)} локусов не несёт символ"
        return _Answer(source="ensembl", url=url, claims=claims, note=note)

    def _ensembl_uniprot(self, gene_id: str) -> str:
        """The UniProt accession Ensembl cross-references, best effort."""
        if not gene_id:
            return ""
        url = f"{ENSEMBL_REST}/xrefs/id/{urllib.parse.quote(gene_id)}?content-type=application/json"
        try:
            payload = _json(self._get(url), "ensembl xrefs")
        except Exception:  # an xref failure costs the accession, not the identity
            return ""
        if not isinstance(payload, list):
            return ""
        for item in payload:
            if isinstance(item, Mapping) and str(item.get("dbname") or "").startswith("UniProt"):
                accession = str(item.get("primary_id") or "").strip()
                if accession:
                    return accession
        return ""

    # -- verdicts ------------------------------------------------------------

    def _not_found(self, query: _Query, answers: list[_Answer]) -> ToolResult:
        summary = _failure_summary(answers)
        return ToolResult(
            ok=False,
            error_code="not_found",
            error=f"gene_identity: локус не установлен ({_label(query)}); {summary}",
            summary=f"gene_identity {_label(query)}: not_found",
            data={
                "status": "not_found",
                "query": {
                    "symbol": query.symbol,
                    "locus": query.locus,
                    "organism": query.organism,
                },
                "sources": _sources_data(answers),
            },
        )

    def _conflict(self, query: _Query, answers: list[_Answer], claims: list[_Claim]) -> ToolResult:
        lines = [
            f"⚠ КОНФЛИКТ ИДЕНТИЧНОСТИ: источники указывают разные локусы ({_label(query)})",
            "source | symbol(s) | locus | uniprot | url",
            *_table_rows(answers),
        ]
        notes = _notes(answers)
        if notes:
            lines.append("примечания:")
            lines.extend(f"- {note}" for note in notes)
        by_locus: dict[str, set[str]] = {}
        for claim in claims:
            label = claim.locus
            if claim.msu and claim.msu.casefold() != claim.locus.casefold():
                label += f" / {claim.msu}"
            by_locus.setdefault(label, set()).add(claim.source)
        candidates = "; ".join(
            f"{locus} ({', '.join(sorted(sources))})" for locus, sources in by_locus.items()
        )
        lines.append(f"вердикт: ни один локус не выбран: {candidates}")
        return ToolResult(
            ok=True,
            output="\n".join(lines),
            summary=(f"gene_identity {_label(query)}: conflict, {len(by_locus)} locus claim(s)"),
            data={
                "status": "conflict",
                "claims": [_claim_data(claim) for claim in claims],
                "sources": _sources_data(answers),
                "notes": notes,
            },
        )

    def _resolved(
        self,
        query: _Query,
        answers: list[_Answer],
        claims: list[_Claim],
        locus: str,
    ) -> ToolResult:
        symbols = _unique(symbol for claim in claims for symbol in claim.symbols)
        notes = _notes(answers)
        if query.symbol and not any(claim.has_symbol(query.symbol) for claim in claims):
            notes.append(
                f"символ {query.symbol} не подтверждён ни одним источником для локуса {locus}"
            )
        provenance_sources = sorted({claim.source for claim in claims})
        lines = [
            f"gene_identity: {_label(query)}",
            "source | symbol(s) | locus | uniprot | url",
            *_table_rows(answers),
        ]
        if notes:
            lines.append("примечания:")
            lines.extend(f"- {note}" for note in notes)
        lines.append(f"вердикт: локус {locus} подтверждён: {', '.join(provenance_sources)}")
        return ToolResult(
            ok=True,
            output="\n".join(lines),
            summary=(
                f"gene_identity {_label(query)}: resolved {locus} "
                f"({len(provenance_sources)} source(s))"
            ),
            data={
                "status": "resolved",
                "locus": locus,
                "symbols": list(symbols),
                "provenance": [
                    {"source": claim.source, "url": claim.url, "locus": claim.locus}
                    for claim in claims
                ],
                "sources": _sources_data(answers),
                "notes": notes,
            },
        )
