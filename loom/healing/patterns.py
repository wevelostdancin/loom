"""Semantic failure search: a failed run is remembered, and recalled next time.

A deterministic healing strategy recognises one class of failure from the log
tail. When no strategy matches, the agent has to rediscover the cause from
scratch, and the same incompatibility is rediscovered on every dataset.

This module closes that loop with the memory the platform already has: a
failed plan attempt is stored as a ``failure_pattern`` memory (a compact,
structured record, never the raw log), and the next failure is answered with
the closest patterns seen before, including which strategies were tried.

Two properties keep the feature honest:

* paths, numbers and hex ids are redacted before anything is stored or hashed,
  so two runs of one failure share a signature and no dataset path leaks into
  the shared memory;
* the signature does not include the pipeline name, deliberately: the same
  incompatibility (a missing tool, a heap exhaustion) is the same lesson in
  every pipeline, and the recall is what tells them apart.

Everything here is best-effort: a memory store that is unavailable or a
malformed row never breaks the run it observes.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "FAILURE_KIND",
    "MAX_STORED_PATTERNS",
    "failure_facts",
    "failure_signature",
    "recall_failures",
    "record_failure",
]

#: Memory kind of one remembered failure (store.MEMORY_KINDS).
FAILURE_KIND = "failure_pattern"

#: Newest patterns kept; older ones are pruned after a write.
MAX_STORED_PATTERNS = 200

#: Characters of the model-facing error text kept in a pattern.
_ERROR_CHARS = 400
#: Characters of the log line kept in a pattern.
_LINE_CHARS = 300
#: How many past patterns a recall returns.
DEFAULT_RECALL_LIMIT = 3

#: Absolute path-like tokens: two leading segments are enough to be a path.
_PATH_RE = re.compile(r"(?:[A-Za-z]:)?(?:/[A-Za-z0-9_.@+-]+){2,}/?")
#: Long hex ids (run ids, hashes, pids rendered in hex).
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{8,}\b")
#: Numbers: timings, sizes, pids, exit codes inside a message.
_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")


def _redact(text: str) -> str:
    """Replace absolute paths with a placeholder before the text is kept.

    A log line names the dataset it failed on. Storing that verbatim would
    copy one researcher's paths into every other session's memory, and would
    give the same failure a different signature per dataset.
    """
    return _PATH_RE.sub("<path>", text)


def _normalize(text: str) -> str:
    """Strip what varies between two runs of the same failure.

    Paths, numbers and hex ids differ on every attempt while the cause stays
    the same; hashing the raw line made every retry a new pattern.
    """
    text = _redact(text)
    text = _HEX_RE.sub("<hex>", text)
    return _NUMBER_RE.sub("<n>", text)


def _first_meaningful_line(log_tail: str) -> str:
    """The log line that names the failure, or the last non-empty one.

    Nextflow buries the cause in a tail of progress lines; an ERROR line is
    the one worth remembering, and it is what a human greps for first.
    """
    lines = [line.strip() for line in log_tail.splitlines() if line.strip()]
    for line in reversed(lines):
        if "error" in line.lower() or "exception" in line.lower():
            return line[:_LINE_CHARS]
    return (lines[-1] if lines else "")[:_LINE_CHARS]


def failure_facts(
    *,
    pipeline: str | None,
    error_class: str,
    exit_code: int | None,
    error: str | None = None,
    log_tail: str = "",
) -> dict[str, Any]:
    """The compact record of one failure (no raw log, only its signature line)."""
    return {
        "pipeline": pipeline,
        "error_class": error_class,
        "exit_code": exit_code,
        "error": _redact((error or "")[:_ERROR_CHARS]),
        "log_line": _redact(_first_meaningful_line(log_tail)),
    }


def failure_signature(facts: Mapping[str, Any]) -> str:
    """A stable short key of a failure, used to recognise a repeat.

    The exit code alone is too coarse (every OOM is exit 137) and the raw log
    line is too precise (timings, paths, pids), so the key is the error class
    plus the normalised line that names the cause.
    """
    payload = "|".join(
        [
            str(facts.get("error_class") or ""),
            str(facts.get("exit_code")),
            _normalize(str(facts.get("log_line") or "")),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _parse(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """One stored pattern, or None when the row is not a pattern record."""
    try:
        parsed = json.loads(str(row.get("text") or ""))
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _already_stored(store: Any, signature: str) -> bool:
    """Whether this exact failure was remembered before (dedupe by signature)."""
    rows = store.search_memories(signature, limit=5, kind=FAILURE_KIND)
    return any((parsed := _parse(row)) and parsed.get("signature") == signature for row in rows)


def record_failure(
    store: Any,
    facts: Mapping[str, Any],
    *,
    session_id: str | None = None,
    run_id: str | None = None,
    interventions: Sequence[Mapping[str, Any]] = (),
    keep: int = MAX_STORED_PATTERNS,
) -> int | None:
    """Store one failure pattern; returns the memory id, or None.

    A repeat of an already-known signature is not stored twice: a retried
    lineage would otherwise write the same lesson on every attempt. The fix
    is what makes a pattern useful, so the strategies that ran on this
    failure are remembered next to it.
    """
    signature = failure_signature(facts)
    # The callback carries the strategies of this attempt in the same dict;
    # they are not part of the fact set and must not be stored twice.
    stored = {key: value for key, value in facts.items() if key != "interventions"}
    record = {
        **stored,
        "signature": signature,
        "fix": [str(item.get("strategy")) for item in interventions if item.get("strategy")],
    }
    try:
        if _already_stored(store, signature):
            return None
        memory_id = int(
            store.add_memory(
                json.dumps(record, ensure_ascii=False),
                FAILURE_KIND,
                session_id=session_id,
                run_id=run_id,
            )
        )
        store.prune_memories(FAILURE_KIND, keep)
        return memory_id
    except Exception:  # a memory that cannot be written never fails the run
        logger.debug("failure pattern was not stored", exc_info=True)
        return None


def recall_failures(
    store: Any, facts: Mapping[str, Any], *, limit: int = DEFAULT_RECALL_LIMIT
) -> list[dict[str, Any]]:
    """Past failure patterns close to this one, best match first.

    A pattern with the same signature is dropped: repeating the current
    failure back at the model is noise, and the current one is already in the
    payload.
    """
    query = " ".join(
        str(facts.get(key) or "") for key in ("error_class", "pipeline", "log_line")
    ).strip()
    if not query:
        return []
    current = failure_signature(facts)
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        rows = store.search_memories(query, limit=max(limit * 4, 12), kind=FAILURE_KIND)
    except Exception:
        logger.debug("failure patterns were not recalled", exc_info=True)
        return []
    for row in rows:
        parsed = _parse(row)
        if parsed is None:
            continue
        signature = str(parsed.get("signature") or "")
        if not signature or signature == current or signature in seen:
            continue
        seen.add(signature)
        found.append(parsed)
        if len(found) >= limit:
            break
    return found
