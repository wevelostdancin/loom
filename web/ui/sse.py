"""SSE parsing for ``GET /sessions/{id}/events`` (WP3, §8).

Part of the pure UI-logic package — no gradio, no I/O, no ``loom.*`` imports.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

# ---------------------------------------------------------------------------
# SSE parsing (WP3, §8)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SseEvent:
    """One decoded SSE event (§8 wire format).

    Attributes:
        seq: The ``id:`` field (monotonic per-session sequence); ``None``
            when absent or non-numeric.
        kind: The ``event:`` field (one of ``loom.server.events.EVENT_KINDS``);
            ``"message"`` per the SSE spec when the line is missing.
        data: Decoded JSON payload; ``{"raw": <text>}`` when the payload is
            not a JSON object.

    """

    seq: int | None
    kind: str
    data: dict[str, Any]


class SseParser:
    """Incremental SSE parser: feed network chunks, get decoded events.

    The parser is stateful across ``feed`` calls (an event block may be split
    between chunks) but performs no I/O — pure text transformation.

    Examples:
        >>> parser = SseParser()
        >>> parser.feed('id: 1\\nevent: stage\\ndata: {"node": "plan"}\\n\\n')
        [SseEvent(seq=1, kind='stage', data={'node': 'plan'})]
        >>> parser.feed(": keep-alive\\n\\n")  # comments are ignored
        []

    """

    def __init__(self) -> None:
        self._buffer: str = ""

    def feed(self, chunk: str) -> list[SseEvent]:
        """Append a chunk and return every complete event it completed.

        Args:
            chunk: Raw text chunk from the SSE stream (may contain partial
                blocks, several blocks, or only comments).

        Returns:
            Events decoded from the buffer, in stream order.

        """
        self._buffer += chunk
        events: list[SseEvent] = []
        while "\n\n" in self._buffer:
            block, self._buffer = self._buffer.split("\n\n", 1)
            event = _parse_sse_block(block)
            if event is not None:
                events.append(event)
        return events


def parse_sse_text(text: str) -> list[SseEvent]:
    """Parse a complete SSE transcript in one call (``SseParser`` shortcut)."""
    parser = SseParser()
    return parser.feed(text)


def _parse_sse_block(block: str) -> SseEvent | None:
    """Decode one SSE block (fields up to the blank line); ``None`` if empty."""
    seq: int | None = None
    kind = "message"
    data_lines: list[str] = []
    for line in block.split("\n"):
        if not line or line.startswith(":"):
            continue  # keep-alive comment (§8) or empty field line
        if line.startswith("id:"):
            try:
                seq = int(line[3:].strip())
            except ValueError:
                seq = None
        elif line.startswith("event:"):
            kind = line[6:].strip() or "message"
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    if not data_lines:
        return None
    data_text = "\n".join(data_lines)
    try:
        decoded: Any = json.loads(data_text)
    except json.JSONDecodeError:
        return SseEvent(seq=seq, kind=kind, data={"raw": data_text})
    if not isinstance(decoded, dict):
        return SseEvent(seq=seq, kind=kind, data={"raw": decoded})
    return SseEvent(seq=seq, kind=kind, data=decoded)
