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
from pathlib import Path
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
    "attach_entity",
    "attach_experiment_note",
    "attach_notebook_run",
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


def attach_entity(
    store: SessionStore,
    kind: EntityKind,
    payload: Mapping[str, Any],
    *,
    session_id: str,
    topic_id: str | None = None,
    step_id: str | None = None,
    audit: str = "",
) -> str:
    """Attach a paper, dataset, method or hypothesis (spec §8.1).

    These kinds carry no rule beyond their typed payload: the dataclass of the
    kind is the validator, so a payload that does not fit it never reaches the
    store. The kinds with a provenance rule of their own (claim, algorithm,
    experiment_note) have dedicated helpers above.

    Raises:
        ValidationError: The payload does not match the model of ``kind`` or
            exceeds the corpus budget.

    """
    return _attach(
        store,
        kind,
        canonical_payload(kind, payload),
        session_id=session_id,
        topic_id=topic_id,
        step_id=step_id,
        audit=audit,
    )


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


def attach_notebook_run(
    store: SessionStore,
    *,
    session_id: str,
    notebook: str,
    artifact_path: str,
    sha256: str,
    run_id: str,
    text: str,
    name: str = "",
    topic_id: str | None = None,
    step_id: str | None = None,
) -> tuple[str, str]:
    """Attach the algorithm and the experiment note of one notebook run.

    A notebook is the record of one experiment (spec §7.1): the code that ran
    and the numbers it produced are one fact, so both entities commit in one
    transaction — a reader never sees the algorithm without its observation.
    The note carries the run id and the artifact, so its numbers point at what
    produced them.

    Args:
        store: Durable store owning the corpus tables.
        session_id: Session the run belongs to.
        notebook: Notebook path relative to the workspace (for the description).
        artifact_path: Artifact key of the executed ``.ipynb``.
        sha256: Digest of that artifact's bytes.
        run_id: Identifier of the run that produced the outputs.
        text: What the run observed (already clipped by the caller).
        name: Algorithm name; the notebook stem when empty.
        topic_id: Topic the run contributes to, when one is active.
        step_id: Plan step that ran the notebook, when there is one.

    Returns:
        ``(algorithm_id, experiment_note_id)``.

    Raises:
        ValidationError: The algorithm has no artifact sha256, or the note's
            numbers point at neither a run nor an artifact.

    """
    algorithm = Algorithm(
        name=name or Path(notebook).stem,
        description=f"notebook {notebook}",
        session_id=session_id,
        artifact_path=artifact_path,
        sha256=sha256,
    )
    note = ExperimentNote(text=text, run_id=run_id, artifact_path=artifact_path)
    audit = f"notebook run {run_id}: {notebook}"
    with store.write_transaction():
        algorithm_id = attach_algorithm(
            store, algorithm, session_id=session_id, topic_id=topic_id, step_id=step_id, audit=audit
        )
        note_id = attach_experiment_note(
            store, note, session_id=session_id, topic_id=topic_id, step_id=step_id, audit=audit
        )
    return algorithm_id, note_id
