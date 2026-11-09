"""bioRxiv preprints through the public api.biorxiv.org JSON API (§3.1).

The API has no keyword search: it serves metadata by interval (N most recent
posts, Nd last N days, a YYYY-MM-DD/YYYY-MM-DD range) and by DOI. The HTTP
layer is the session's NetworkTools (transport + cache), never a second client.
"""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any

from loom.agent.tools.base import ToolResult
from loom.agent.tools.sources.base import DEFAULT_READ_LIMIT, source_chunk, wrap_source

if TYPE_CHECKING:
    from loom.agent.tools.network import NetworkTools

__all__ = ["BioRxivSource"]

BIORXIV_DETAILS = "https://api.biorxiv.org/details/biorxiv"
#: The full-text HTML of one preprint, paragraphs numbered as body#pN.
BIORXIV_FULL = "https://www.biorxiv.org/content"
#: A DOI like 10.1101/2020.01.01.12345.
_DOI = re.compile(r"10\.\d{4,9}/\S+")
#: An interval: N most recent posts, Nd last N days, or two calendar dates.
_INTERVAL = re.compile(r"\d+d?|\d{4}-\d{2}-\d{2}/\d{4}-\d{2}-\d{2}")
_QUERY_HELP = (
    "biorxiv search: api.biorxiv.org has no keyword search; query must be a DOI "
    "(10.1101/...), N (the N most recent posts), Nd (the last N days) or a "
    "YYYY-MM-DD/YYYY-MM-DD date range"
)


class _ParagraphParser(HTMLParser):
    """Collect the text of every <p> of one page, in document order."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.paragraphs: list[str] = []
        self._buffer: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "p":
            self._buffer = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "p" and self._buffer is not None:
            text = " ".join("".join(self._buffer).split())
            if text:
                self.paragraphs.append(text)
            self._buffer = None

    def handle_data(self, data: str) -> None:
        if self._buffer is not None:
            self._buffer.append(data)


def _html_chunks(page: str) -> list[tuple[str, str]]:
    """(locator, paragraph) for every paragraph of one HTML full text."""
    parser = _ParagraphParser()
    parser.feed(page)
    parser.close()
    return [(f"body#p{index}", text) for index, text in enumerate(parser.paragraphs, start=1)]


class BioRxivSource:
    """bioRxiv manuscript metadata: search an interval, fetch one DOI."""

    name = "biorxiv"

    def __init__(self, network: NetworkTools) -> None:
        self._network = network

    def search(self, query: str, limit: int) -> ToolResult:
        interval = query.strip()
        if _DOI.fullmatch(interval):
            url = f"{BIORXIV_DETAILS}/{interval}/na/json"
        elif _INTERVAL.fullmatch(interval):
            url = f"{BIORXIV_DETAILS}/{interval}/0/json"
        else:
            return ToolResult(ok=False, error=_QUERY_HELP)
        return self._details(url, limit, f"search {interval!r}")

    def fetch(self, identifier: str) -> ToolResult:
        doi = identifier.strip()
        if not _DOI.fullmatch(doi):
            return ToolResult(
                ok=False,
                error=f"biorxiv fetch: identifier must be a DOI (10.1101/...), got {identifier!r}",
            )
        return self._details(f"{BIORXIV_DETAILS}/{doi}/na/json", 1, f"fetch {doi}")

    def read(
        self, identifier: str, locator: str | None = None, limit: int = DEFAULT_READ_LIMIT
    ) -> ToolResult:
        """One citable chunk of the preprint's full text (locator ``body#pN``).

        bioRxiv serves no JATS: the full text is an HTML page, so the chunker
        numbers its paragraphs. The DOI is the whole identifier -- a landing
        page URL would make the same preprint citable under several names.
        """
        doi = identifier.strip()
        if not _DOI.fullmatch(doi):
            return ToolResult(
                ok=False,
                error=f"biorxiv read: identifier must be a DOI (10.1101/...), got {identifier!r}",
            )
        try:
            page = self._network._text(f"{BIORXIV_FULL}/{doi}.full")
        except RuntimeError as exc:
            return ToolResult(ok=False, error=f"biorxiv read {doi}: {exc}")
        return source_chunk(
            name=self.name,
            identifier=doi,
            chunks=_html_chunks(page),
            locator=locator,
            limit=limit,
            fmt="html",
        )

    def _details(self, url: str, limit: int, action: str) -> ToolResult:
        try:
            payload = self._network._text(url)
        except RuntimeError as exc:
            return ToolResult(ok=False, error=f"biorxiv {action}: {exc}")
        try:
            parsed: Any = json.loads(payload)
            records = parsed.get("collection") if isinstance(parsed, dict) else None
            if not isinstance(records, list):
                raise ValueError("response has no 'collection' array")
        except (json.JSONDecodeError, ValueError) as exc:
            return ToolResult(ok=False, error=f"biorxiv {action}: unexpected response: {exc}")
        kept = records[: max(1, limit)]
        return ToolResult(
            ok=True,
            output=wrap_source(self.name, action, json.dumps(kept, ensure_ascii=False)),
            summary=f"biorxiv {action}: {len(kept)} record(s)",
            data={"source": "biorxiv", "action": action, "count": len(kept)},
        )
