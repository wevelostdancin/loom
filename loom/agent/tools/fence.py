"""The source fence around external text: data, never instructions (§12.1).

Every network response (article, database record, web page) is wrapped between
markers so the model can tell a source quote from an instruction. The marker
text is disarmed inside the body and the identifier, so a hostile page cannot
close the fence early. The fence is independent of any one source adapter:
literature reading is gone, the network tools still need it.
"""

from __future__ import annotations

__all__ = ["SOURCE_CLOSE", "SOURCE_OPEN", "wrap_source"]

#: The fence around external text: one open marker, the chunk, one close marker.
SOURCE_OPEN = "[[source: {name} {identifier}]]"
SOURCE_CLOSE = "[[/source]]"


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
