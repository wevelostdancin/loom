"""Typed corpus entities and their provenance (spec §8.1).

The corpus is the research memory of a topic: papers, the claims read out of
them, datasets, methods, algorithms, hypotheses and experiment notes. Each
entity is a small typed JSON payload; anything bulky (notebooks, downloads,
PDFs) is an artifact on disk and only its path + sha256 enters the corpus.

Knowledge rules, enforced here and in :mod:`loom.corpus.service`:

* a claim about the world always names the paper and the locator it came from;
* numbers in an experiment note always point at the run or artifact;
* the payload stays within :data:`MAX_PAYLOAD_BYTES` — the database holds
  metadata, never bulk data (spec §8.2).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any, Literal

__all__ = [
    "ENTITY_MODELS",
    "MAX_PAYLOAD_BYTES",
    "Algorithm",
    "Claim",
    "CorpusEntity",
    "Dataset",
    "EntityKind",
    "ExperimentNote",
    "Hypothesis",
    "Method",
    "Paper",
    "ValidationError",
    "canonical_payload",
    "payload_size",
]

EntityKind = Literal[
    "paper",
    "claim",
    "dataset",
    "method",
    "algorithm",
    "hypothesis",
    "experiment_note",
]

#: Upper bound on the JSON payload of one entity (bytes, UTF-8).
MAX_PAYLOAD_BYTES = 4 * 1024


class ValidationError(ValueError):
    """An entity would lose its provenance or exceed the payload budget."""


@dataclass(frozen=True)
class Paper:
    """A publication, with whatever identifier the source provided."""

    title: str
    authors: tuple[str, ...]
    year: int
    abstract: str
    pmid: str | None = None
    pmcid: str | None = None
    doi: str | None = None
    source: str = ""


@dataclass(frozen=True)
class Claim:
    """One factual sentence read out of a paper at a citable locator."""

    text: str
    paper_id: str
    locator: str
    quote: str


@dataclass(frozen=True)
class Dataset:
    """A dataset referenced by a paper or a public database."""

    description: str
    accession: str
    source: str


@dataclass(frozen=True)
class Method:
    """A method/protocol and the paper or dataset that documents it."""

    description: str
    paper_id: str | None = None
    dataset_id: str | None = None
    locator: str | None = None


@dataclass(frozen=True)
class Algorithm:
    """Code the agent wrote, identified by its artifact and sha256."""

    name: str
    description: str
    session_id: str
    artifact_path: str
    sha256: str


@dataclass(frozen=True)
class Hypothesis:
    """A hypothesis and the status the evidence gave it."""

    text: str
    #: blocked is not a verdict: the hypothesis waits for a human decision, so
    #: it carries a blocked_reason instead of statistics.
    status: Literal["open", "supported", "refuted", "blocked"] = "open"
    links: tuple[str, ...] = ()
    #: One-line note recorded with the status change (what decided it).
    note: str | None = None
    #: Why the hypothesis is blocked (only for status "blocked"): the decision,
    #: access or input only a human can provide.
    blocked_reason: str | None = None
    #: The statistics that decided a supported/refuted status: test, n, effect
    #: size, p-value/padj, the confounders that were checked and the negative
    #: control (loom.corpus.service._normalize_statistics). None while open:
    #: a conclusion without them is a guess, not knowledge.
    statistics: dict[str, Any] | None = None


@dataclass(frozen=True)
class ExperimentNote:
    """A result observed in a run; numbers never come from the model's head."""

    text: str
    run_id: str | None = None
    artifact_path: str | None = None


#: The dataclass that types the payload of each entity kind.
ENTITY_MODELS: dict[str, type[Any]] = {
    "paper": Paper,
    "claim": Claim,
    "dataset": Dataset,
    "method": Method,
    "algorithm": Algorithm,
    "hypothesis": Hypothesis,
    "experiment_note": ExperimentNote,
}


def payload_size(payload: Mapping[str, Any]) -> int:
    """Size of a payload as stored: canonical JSON, UTF-8 bytes."""
    return len(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def canonical_payload(kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate ``payload`` against the model of ``kind`` and return it canonical.

    Raises:
        ValidationError: Unknown kind, a payload that does not match its model,
            or one larger than :data:`MAX_PAYLOAD_BYTES`.

    """
    model = ENTITY_MODELS.get(kind)
    if model is None:
        raise ValidationError(f"unknown corpus entity kind {kind!r}")
    try:
        entity = model(**dict(payload))
    except TypeError as exc:
        raise ValidationError(f"{kind} payload does not match its model: {exc}") from exc
    body: dict[str, Any] = asdict(entity)
    size = payload_size(body)
    if size > MAX_PAYLOAD_BYTES:
        raise ValidationError(
            f"{kind} payload is {size} bytes; the corpus budget is {MAX_PAYLOAD_BYTES}"
            " (bulk data belongs in an artifact)"
        )
    return body


@dataclass(frozen=True)
class CorpusEntity:
    """One stored corpus row: typed payload plus where it came from."""

    id: str
    kind: str
    topic_id: str | None
    session_id: str | None
    created_at: str
    payload: dict[str, Any]

    def __post_init__(self) -> None:
        if self.kind not in ENTITY_MODELS:
            raise ValidationError(f"unknown corpus entity kind {self.kind!r}")
        size = payload_size(self.payload)
        if size > MAX_PAYLOAD_BYTES:
            raise ValidationError(
                f"{self.kind} payload is {size} bytes; the corpus budget is {MAX_PAYLOAD_BYTES}"
            )
