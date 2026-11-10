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
from loom.execution.ledger import RunLedger
from loom.server.store import SessionStore

__all__ = [
    "EVIDENCE_KINDS",
    "HYPOTHESIS_STATUSES",
    "REL_CLAIM_PAPER",
    "REL_HYPOTHESIS_EVIDENCE",
    "attach_algorithm",
    "attach_claim",
    "attach_entity",
    "attach_experiment_note",
    "attach_notebook_run",
    "list_entities",
    "update_hypothesis",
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


#: Relation of a hypothesis to the evidence that decided its status.
REL_HYPOTHESIS_EVIDENCE = "hypothesis_evidence"

#: Statuses a hypothesis can be moved to.
HYPOTHESIS_STATUSES = frozenset({"open", "supported", "refuted"})

#: Corpus kinds that can support or refute a hypothesis.
EVIDENCE_KINDS = frozenset({"experiment_note", "claim", "algorithm"})


def list_entities(
    store: SessionStore,
    *,
    session_id: str | None = None,
    topic_id: str | None = None,
    kind: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """The corpus of one topic or session, newest last.

    The agent needs to read its own research memory (which hypotheses are
    still open, which algorithms it already saved) before proposing another
    experiment; memory_search is a fuzzy lookup, this is the inventory.
    """
    corpus = SqliteCorpusStore(store)
    if topic_id:
        entities = corpus.by_topic(topic_id, kind=kind)
    elif session_id:
        entities = [
            entity
            for entity in corpus.by_session(session_id)
            if kind is None or entity.kind == kind
        ]
    else:
        entities = corpus.search("", kind=kind, limit=limit)
    return [
        {
            "id": entity.id,
            "kind": entity.kind,
            "topic_id": entity.topic_id,
            "session_id": entity.session_id,
            "created_at": entity.created_at,
            "payload": entity.payload,
        }
        for entity in entities[-max(1, int(limit)) :]
    ]


def _resolve_evidence(
    store: SessionStore, evidence_ids: Sequence[str], session_id: str
) -> list[dict[str, str]]:
    """Every evidence id, proven to exist in the corpus or the run ledger.

    A hypothesis that claims support by an id nobody can open is worse than an
    open hypothesis: the status change is refused instead of recorded.

    Raises:
        ValidationError: An id is unknown, or its kind cannot be evidence.
    """
    corpus = SqliteCorpusStore(store)
    ledger = RunLedger(store)
    resolved: list[dict[str, str]] = []
    for raw in evidence_ids:
        value = str(raw).strip()
        if not value:
            continue
        record = ledger.find(run_id=value)
        if record is not None and record.session_id == session_id:
            resolved.append({"id": value, "kind": "run"})
            continue
        entity = corpus.get(value)
        if entity is None:
            raise ValidationError(
                f"evidence {value!r} does not exist in the corpus or the run ledger"
            )
        if entity.kind not in EVIDENCE_KINDS:
            raise ValidationError(
                f"evidence {value!r} is a {entity.kind}: only "
                f"{', '.join(sorted(EVIDENCE_KINDS))} or a run id of this session"
                " can support a hypothesis"
            )
        resolved.append({"id": value, "kind": entity.kind})
    return resolved


def update_hypothesis(
    store: SessionStore,
    hypothesis_id: str,
    *,
    status: str,
    evidence_ids: Sequence[str] = (),
    note: str | None = None,
    session_id: str,
    actor: str = "agent",
) -> dict[str, Any]:
    """Move a hypothesis to a status, with the evidence that justifies it.

    A status other than open requires at least one evidence id: an experiment
    note, a claim read from a paper, an algorithm artifact, or a run of this
    session. The change, its links, the audit entry and the session fact commit
    in one transaction, so a reader never sees a supported hypothesis without
    the evidence behind it.

    Raises:
        ValidationError: Unknown hypothesis, unknown status, no evidence for a
            supported/refuted status, or evidence that does not exist.
    """
    corpus = SqliteCorpusStore(store)
    entity = corpus.get(hypothesis_id)
    if entity is None or entity.kind != "hypothesis":
        raise ValidationError(f"unknown hypothesis {hypothesis_id!r}")
    if status not in HYPOTHESIS_STATUSES:
        raise ValidationError(
            f"unknown hypothesis status {status!r}: expected one of "
            f"{', '.join(sorted(HYPOTHESIS_STATUSES))}"
        )
    evidence = _resolve_evidence(store, evidence_ids, session_id)
    if status != "open" and not evidence:
        raise ValidationError(
            f"a {status} hypothesis needs at least one evidence id (experiment_note,"
            " claim, algorithm or a run of this session)"
        )
    links = list(entity.payload.get("links") or ())
    for item in evidence:
        if item["id"] not in links:
            links.append(item["id"])
    payload = {**entity.payload, "status": status, "links": links}
    if note is not None:
        payload["note"] = note
    with store.write_transaction():
        corpus.update_payload(hypothesis_id, payload)
        for item in evidence:
            if item["kind"] != "run":
                corpus.link(hypothesis_id, item["id"], REL_HYPOTHESIS_EVIDENCE)
        store.add_audit(
            actor,
            "corpus.hypothesis",
            session_id,
            f"{hypothesis_id} -> {status} evidence={len(evidence)}",
        )
        store.set_fact(
            session_id,
            "corpus_hypothesis",
            {"hypothesis_id": hypothesis_id, "status": status, "evidence": evidence},
        )
    return {
        "hypothesis_id": hypothesis_id,
        "status": status,
        "evidence": evidence,
        "links": links,
        "note": note,
    }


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
