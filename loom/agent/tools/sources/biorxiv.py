"""bioRxiv preprints through the public api.biorxiv.org JSON API (§3.1).

The API has no keyword search: it serves metadata by interval (N most recent
posts, Nd last N days, a YYYY-MM-DD/YYYY-MM-DD range) and by DOI. The HTTP
layer is the session's NetworkTools (transport + cache), never a second client.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from loom.agent.tools.base import ToolResult

if TYPE_CHECKING:
    from loom.agent.tools.network import NetworkTools

__all__ = ["BioRxivSource"]

BIORXIV_DETAILS = "https://api.biorxiv.org/details/biorxiv"
#: A DOI like 10.1101/2020.01.01.12345.
_DOI = re.compile(r"10\.\d{4,9}/\S+")
#: An interval: N most recent posts, Nd last N days, or two calendar dates.
_INTERVAL = re.compile(r"\d+d?|\d{4}-\d{2}-\d{2}/\d{4}-\d{2}-\d{2}")
_QUERY_HELP = (
    "biorxiv search: api.biorxiv.org has no keyword search; query must be a DOI "
    "(10.1101/...), N (the N most recent posts), Nd (the last N days) or a "
    "YYYY-MM-DD/YYYY-MM-DD date range"
)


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
            output=json.dumps(kept, ensure_ascii=False),
            summary=f"biorxiv {action}: {len(kept)} record(s)",
            data={"source": "biorxiv", "action": action, "count": len(kept)},
        )
