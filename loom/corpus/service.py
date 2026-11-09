"""Provenance-checked corpus attachments (spec §8.1, §8.4).

Nothing enters the corpus without the evidence it came from: a claim carries
the paper and the locator of its quote, an algorithm carries the artifact and
its sha256, an experiment note's numbers carry the run or artifact. The entity,
its link, the audit entry and the session fact commit in one transaction, so
a failure leaves no partial knowledge behind.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import Any

from loom.corpus.models import (
    Algorithm,
    Claim,
    EntityKind,
    ExperimentNote,
    ValidationError,
    canonical_payload,
)
from loom.corpus.store import SqliteCorpusStore
from loom.server.store import SessionStore

__all__ = [
    "REL_CLAIM_PAPER",
    "attach_algorithm",
    "attach_claim",
    "attach_experiment_note",
]

#: Link relation of a claim to the paper it was read from.
REL_CLAIM_PAPER = "claim_of"


def _has_numbers(text: str) -> bool:
    return any(char.isdigit() for char in text)


def _attach(
    store: SessionStore,
    kind: EntityKind,
    payload: Mapping[str, Any],
    *,
    session_id: str,
    topic_id: str | None,
    step_id: str | None,
    audit: str,
    links: Sequence[tuple[str, str]] = (),
) -> str:
    """Write entity + links + audit entry + session fact in one transaction."""
    corpus = SqliteCorpusStore(store)
    with store.write_transaction():
        entity_id = corpus.add_entity(
            kind, payload, topic_id=topic_id, session_id=session_id, step_id=step_id
        )
        for dst_id, rel in links:
            corpus.link(entity_id, dst_id, rel)
        store.add_audit(
            "agent",
            "corpus.attach",
            session_id,
            audit or f"{kind} {entity_id} attached",
        )
        store.set_fact(
            session_id,
            "corpus_attach",
            {
                "entity_id": entity_id,
                "kind": kind,
                "topic_id": topic_id,
                "step_id": step_id,
            },
        )
    return entity_id


def attach_claim(
    store: SessionStore,
    claim: Claim,
    *,
    session_id: str,
    topic_id: str | None = None,
    step_id: str | None = None,
    audit: str = "",
) -> str:
    """Attach a claim and its claim→paper link; return the claim entity id.

    Raises:
        ValidationError: The claim has no paper or no locator, or its payload
            exceeds the corpus budget.

    """
    if not claim.paper_id:
        raise ValidationError("a claim needs the paper it came from (paper_id)")
    if not claim.locator:
        raise ValidationError("a claim needs the locator of its quote")
    payload = canonical_payload("claim", asdict(claim))
    return _attach(
        store,
        "claim",
        payload,
        session_id=session_id,
        topic_id=topic_id,
        step_id=step_id,
        audit=audit,
        links=((claim.paper_id, REL_CLAIM_PAPER),),
    )


def attach_algorithm(
    store: SessionStore,
    algorithm: Algorithm,
    *,
    session_id: str,
    topic_id: str | None = None,
    step_id: str | None = None,
    audit: str = "",
) -> str:
    """Attach an algorithm; the sha256 of its artifact is mandatory.

    Raises:
        ValidationError: The algorithm has no artifact sha256, or its payload
            exceeds the corpus budget.

    """
    if not algorithm.sha256:
        raise ValidationError("an algorithm attachment needs the sha256 of its artifact")
    payload = canonical_payload("algorithm", asdict(algorithm))
    return _attach(
        store,
        "algorithm",
        payload,
        session_id=session_id,
        topic_id=topic_id,
        step_id=step_id,
        audit=audit,
    )


def attach_experiment_note(
    store: SessionStore,
    note: ExperimentNote,
    *,
    session_id: str,
    topic_id: str | None = None,
    step_id: str | None = None,
    audit: str = "",
) -> str:
    """Attach an experiment note; numbers must point at a run or artifact.

    Raises:
        ValidationError: The note carries numbers without a run_id or
            artifact_path, or its payload exceeds the corpus budget.

    """
    if _has_numbers(note.text) and not (note.run_id or note.artifact_path):
        raise ValidationError("an experiment note with numbers needs a run_id or artifact_path")
    payload = canonical_payload("experiment_note", asdict(note))
    return _attach(
        store,
        "experiment_note",
        payload,
        session_id=session_id,
        topic_id=topic_id,
        step_id=step_id,
        audit=audit,
    )
