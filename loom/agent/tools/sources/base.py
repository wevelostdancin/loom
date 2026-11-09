"""The BioSource protocol: what every database or article source provides (§3.1).

One source is one module: a name and three read-only calls. search answers a
question, fetch returns one record by its identifier, and read returns one
chunk of a record's full text next to the stable locator of that chunk
(``section:Methods#p3``) -- the unit a corpus claim cites (§6.1).

Read chunks are external text, so they are fenced between source markers: what
sits between them is data, never an instruction (§12.1).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from loom.agent.tools.base import ToolResult

__all__ = [
    "DEFAULT_READ_LIMIT",
    "SOURCE_CLOSE",
    "SOURCE_OPEN",
    "BioSource",
    "MethodSource",
    "source_chunk",
    "wrap_source",
]

#: The fence around external text: one open marker, the chunk, one close marker.
SOURCE_OPEN = "[[source: {name} {identifier}]]"
SOURCE_CLOSE = "[[/source]]"

#: Characters of one read chunk when the caller does not ask for a size.
DEFAULT_READ_LIMIT = 4000


def _fence_text(text: str) -> str:
    """Disarm fence markers inside external text so it cannot close the fence."""
    return text.replace("[[source:", "[[source\\:").replace("[[/source]]", "[[\\/source]]")


def wrap_source(name: str, identifier: str, text: str) -> str:
    """Fence one chunk of external text as data of a named source.

    The identifier sits inside the open marker, so it is disarmed and flattened
    too: a hostile URL or query cannot close the fence or start a new one.
    """
    label = _fence_text(" ".join(identifier.split()))
    return "\n".join(
        (
            SOURCE_OPEN.format(name=name, identifier=label),
            _fence_text(text),
            SOURCE_CLOSE,
        )
    )


def source_chunk(
    *,
    name: str,
    identifier: str,
    chunks: Sequence[tuple[str, str]],
    locator: str | None,
    limit: int,
    fmt: str,
) -> ToolResult:
    """One read result: the chunk at `locator`, or the window that fits `limit`.

    A locator names an exact paragraph, so a claim can cite it; without one the
    read starts at the first paragraph and fills up to `limit` characters. A
    window covers several paragraphs, so ``data["locators"]`` lists every one of
    them (``data["locator"]`` is the first): each is resolvable on its own and
    its text is inside the window, so a claim cites the paragraph it quotes.
    """
    if not chunks:
        return ToolResult(ok=False, error=f"{name} read {identifier}: no readable text")
    budget = max(1, limit)
    covered: list[str]
    if locator:
        found = next((text for key, text in chunks if key == locator), None)
        if found is None:
            available = ", ".join(key for key, _ in chunks[:8])
            return ToolResult(
                ok=False,
                error=f"{name} read {identifier}: no locator {locator!r}; available: {available}",
            )
        chosen, text = locator, found[:budget]
        covered = [chosen]
    else:
        parts: list[str] = []
        covered = []
        used = 0
        for key, chunk_text in chunks:
            addition = len(chunk_text) + (2 if parts else 0)
            if parts and used + addition > budget:
                break
            parts.append(chunk_text)
            covered.append(key)
            used += addition
        chosen = covered[0]
        text = "\n\n".join(parts)[:budget]
    return ToolResult(
        ok=True,
        output=wrap_source(name, identifier, text),
        summary=f"{name} read {chosen}: {len(text)} characters",
        data={"locator": chosen, "locators": covered, "text": text, "source": name, "format": fmt},
    )


class BioSource(Protocol):
    """One public bio database or article source."""

    name: str

    def search(self, query: str, limit: int) -> ToolResult:
        """Look records up by the source's query form."""
        ...

    def fetch(self, identifier: str) -> ToolResult:
        """Return one record by its identifier (DOI, accession, PDB id...)."""
        ...

    def read(
        self, identifier: str, locator: str | None = None, limit: int = DEFAULT_READ_LIMIT
    ) -> ToolResult:
        """Return one chunk of the record's full text and the locator that cites it."""
        ...


@dataclass
class MethodSource:
    """Thin BioSource adapter over a pair of existing tool methods."""

    name: str
    on_search: Callable[[str, int], ToolResult]
    on_fetch: Callable[[str], ToolResult]
    #: Read is optional: a source whose records have no full text says so.
    on_read: Callable[[str, str | None, int], ToolResult] | None = None

    def search(self, query: str, limit: int) -> ToolResult:
        return self.on_search(query, limit)

    def fetch(self, identifier: str) -> ToolResult:
        return self.on_fetch(identifier)

    def read(
        self, identifier: str, locator: str | None = None, limit: int = DEFAULT_READ_LIMIT
    ) -> ToolResult:
        if self.on_read is None:
            return ToolResult(
                ok=False,
                error=f"{self.name} read: this source has no full text to read",
            )
        return self.on_read(identifier, locator, limit)
