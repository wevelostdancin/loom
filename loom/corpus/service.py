"""Provenance-checked corpus attachments (spec §8.1, §8.4).

Nothing enters the corpus without the evidence it came from: a claim carries
the paper and the locator of its quote, an algorithm carries the artifact and
its sha256, an experiment note's numbers carry the run or artifact. The entity,
its link, the audit entry and the session fact commit in one transaction, so
a failure leaves no partial knowledge behind.
"""

from __future__ import annotations

import math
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
    "CLOSING_STATUSES",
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

#: Statuses a hypothesis can be moved to. blocked is not a verdict: the
#: hypothesis waits for a human, so it needs a reason instead of statistics.
HYPOTHESIS_STATUSES = frozenset({"open", "supported", "refuted", "blocked"})

#: Corpus kinds that can support or refute a hypothesis.
EVIDENCE_KINDS = frozenset({"experiment_note", "claim", "algorithm"})

#: Statuses that close a hypothesis: they assert what the data showed, so they
#: must carry the statistics that produced them, not just a pointer to a note.
CLOSING_STATUSES = frozenset({"supported", "refuted"})

#: A notebook-authored note/algorithm carries this prefix; a clean run writes
#: the marker (NotebookTools._note_text), so its absence proves the run was not
#: a Restart & Run All and may have inherited state no cell declares.
_NOTEBOOK_PREFIX = "notebook "
_CLEAN_RUN_MARKER = "clean run (restart & run all)"

#: Fields a closing status requires; named here so the refusal can list exactly
#: what is missing instead of a generic "invalid statistics".
_STATISTICS_FIELDS = (
    "test",
    "n",
    "effect_size",
    "p_value or padj",
    "confounders_checked",
    "negative_control",
)


def _probability(value: object) -> float | None:
    """A p-value or padj in (0, 1], or None when the value is not one.

    Zero and negative values are refused: they are a formatting slip or a
    saturated float, never a probability the test actually reported.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or not 0.0 < number <= 1.0:
        return None
    return number


def _effect_size(value: object) -> float | str | None:
    """A numeric effect size or a non-empty label (log2FC=1.4), else None.

    Some tests report a number (Cohen's d, log2 fold change), others only a
    named direction; both are an effect size, an empty string is not.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _normalize_statistics(statistics: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """The canonical statistics dict and the fields that are missing or invalid.

    The pair is returned instead of raising so the caller can name every
    missing field in one refusal: a model that sends four of six fields learns
    all of them at once, not one per retry.
    """
    missing: list[str] = []
    raw_test = statistics.get("test")
    test = raw_test.strip() if isinstance(raw_test, str) else ""
    if not test:
        missing.append("test")
    raw_n = statistics.get("n")
    n = raw_n if isinstance(raw_n, int) and not isinstance(raw_n, bool) else 0
    if n <= 0:
        missing.append("n")
    effect_size = _effect_size(statistics.get("effect_size"))
    if effect_size is None:
        missing.append("effect_size")
    p_value = _probability(statistics.get("p_value"))
    padj = _probability(statistics.get("padj"))
    if p_value is None and padj is None:
        missing.append("p_value or padj")
    raw_confounders = statistics.get("confounders_checked")
    confounders = (
        [item.strip() for item in raw_confounders if isinstance(item, str) and item.strip()]
        if isinstance(raw_confounders, (list, tuple))
        else []
    )
    if not confounders:
        missing.append("confounders_checked")
    raw_control = statistics.get("negative_control")
    negative_control = raw_control.strip() if isinstance(raw_control, str) else ""
    if not negative_control:
        missing.append("negative_control")
    normalized: dict[str, Any] = {
        "test": test,
        "n": n,
        "effect_size": effect_size,
        "p_value": p_value,
        "padj": padj,
        "confounders_checked": confounders,
        "negative_control": negative_control,
    }
    return normalized, missing


def _statistics_audit(statistics: Mapping[str, Any]) -> str:
    """The one-line statistics trace of an audit entry: test, n, padj/p."""
    padj = statistics.get("padj")
    label = "padj" if padj is not None else "p"
    value = padj if padj is not None else statistics.get("p_value")
    return f"{statistics.get('test')}, n={statistics.get('n')}, {label}={value:g}"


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


def _clean_note_exists(store: SessionStore, session_id: str, artifact_path: str) -> bool:
    """Whether this session holds a clean-run note of the same notebook artifact."""
    if not artifact_path:
        return False
    for entity in SqliteCorpusStore(store).by_session(session_id):
        if entity.kind != "experiment_note":
            continue
        payload = entity.payload or {}
        if str(payload.get("artifact_path") or "") != artifact_path:
            continue
        if _CLEAN_RUN_MARKER in str(payload.get("text") or ""):
            return True
    return False


def _require_clean_notebook(
    store: SessionStore,
    entity: Any,
    session_id: str,
    *,
    status: str,
    value: str,
) -> None:
    """Refuse notebook evidence a clean Restart & Run All never produced.

    A notebook note records a run; only the clean run proves the notebook is
    self-contained. An algorithm is the code half of the same run, so it needs
    the clean-run note of its own artifact in this session.

    Raises:
        ValidationError: The evidence is a notebook run that was not clean.
    """
    payload = entity.payload or {}
    if entity.kind == "experiment_note":
        text = str(payload.get("text") or "")
        if text.startswith(_NOTEBOOK_PREFIX) and _CLEAN_RUN_MARKER not in text:
            raise ValidationError(
                f"evidence {value!r} is a notebook note without a clean run: a "
                f"{status} hypothesis needs the {_CLEAN_RUN_MARKER!r} marker; run "
                "notebook_verify (or notebook_run with fresh=true) and cite the "
                "note it attaches"
            )
        return
    if entity.kind != "algorithm":
        return
    description = str(payload.get("description") or "")
    if not description.startswith(_NOTEBOOK_PREFIX):
        return
    if not _clean_note_exists(store, session_id, str(payload.get("artifact_path") or "")):
        raise ValidationError(
            f"evidence {value!r} is a notebook algorithm with no clean-run note: run "
            "notebook_verify (or notebook_run with fresh=true) and cite the "
            "experiment note it attaches"
        )


def _resolve_evidence(
    store: SessionStore, evidence_ids: Sequence[str], session_id: str, *, status: str
) -> list[dict[str, str]]:
    """Every evidence id, proven to exist in the corpus or the run ledger.

    A hypothesis that claims support by an id nobody can open is worse than an
    open hypothesis: the status change is refused instead of recorded. Closing
    a hypothesis adds one more rule: notebook evidence must come from a clean
    run, because an ad-hoc run may have inherited state no cell declares.

    Raises:
        ValidationError: An id is unknown, its kind cannot be evidence, or the
            notebook run behind it was not a clean Restart & Run All.
    """
    corpus = SqliteCorpusStore(store)
    ledger = RunLedger(store)
    closing = status in CLOSING_STATUSES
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
        if closing:
            _require_clean_notebook(store, entity, session_id, status=status, value=value)
        resolved.append({"id": value, "kind": entity.kind})
    return resolved


def update_hypothesis(
    store: SessionStore,
    hypothesis_id: str,
    *,
    status: str,
    evidence_ids: Sequence[str] = (),
    note: str | None = None,
    statistics: Mapping[str, Any] | None = None,
    blocked_reason: str | None = None,
    session_id: str,
    actor: str = "agent",
) -> dict[str, Any]:
    """Move a hypothesis to a status, with the evidence and statistics behind it.

    A status that closes the hypothesis (supported, refuted) requires at least
    one evidence id — an experiment note, a claim read from a paper, an
    algorithm artifact, or a run of this session — and the statistics that
    decided it: a named test with its n, an effect size, a p-value or an
    adjusted padj, the confounders that were checked and the negative control.
    A conclusion without them is a guess, and a guess is not knowledge — the
    change is refused instead of recorded.

    A blocked hypothesis is the opposite of a conclusion: it waits for a human
    decision, so it requires a blocked_reason and carries no statistics. It is
    not a closing status, so it never touches the critic verdict.

    A closing status also needs notebook evidence from a clean Restart & Run
    All: a notebook note without the clean-run marker, or a notebook algorithm
    with no such note of its artifact, is refused. Closing resets the critic
    verdict, so the next closure must face a fresh review.

    The change, its links, the audit entry and the session fact commit in one
    transaction, so a reader never sees a supported hypothesis without the
    evidence and the numbers behind it.

    Args:
        store: Durable store owning the corpus tables.
        hypothesis_id: Hypothesis entity to move.
        status: One of HYPOTHESIS_STATUSES (open, supported, refuted, blocked).
        evidence_ids: Corpus ids or run ids that justify the status.
        note: One line saying what decided the status.
        statistics: Required to close; validated whenever it is given.
        blocked_reason: Required for blocked; the decision only a human can make.
        session_id: Session whose run ids count as evidence.
        actor: Audit actor (agent, unless a human decided).

    Raises:
        ValidationError: Unknown hypothesis, unknown status, no evidence or
            incomplete statistics for a supported/refuted status, evidence that
            does not exist, notebook evidence that was not a clean run, or
            malformed statistics.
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
    reason = str(blocked_reason or "").strip()
    if status == "blocked":
        if not reason:
            raise ValidationError(
                "a blocked hypothesis needs a blocked_reason: the decision, access or "
                "input only a human can provide"
            )
        if statistics is not None:
            raise ValidationError(
                "a blocked hypothesis carries no statistics: it is a question for a "
                "human, not a verdict"
            )
    statistics_payload: dict[str, Any] | None = None
    if statistics is None:
        if status in CLOSING_STATUSES:
            raise ValidationError(
                f"a {status} hypothesis needs statistics: missing {', '.join(_STATISTICS_FIELDS)}"
            )
    elif not isinstance(statistics, Mapping):
        raise ValidationError(f"statistics must be a mapping with {', '.join(_STATISTICS_FIELDS)}")
    else:
        statistics_payload, missing = _normalize_statistics(statistics)
        if missing:
            raise ValidationError(
                f"statistics for a {status} hypothesis is incomplete: missing or invalid "
                f"{', '.join(missing)}"
            )
    evidence = _resolve_evidence(store, evidence_ids, session_id, status=status)
    if status in CLOSING_STATUSES and not evidence:
        raise ValidationError(
            f"a {status} hypothesis needs at least one evidence id (experiment_note,"
            " claim, algorithm or a run of this session)"
        )
    links = list(entity.payload.get("links") or ())
    for item in evidence:
        if item["id"] not in links:
            links.append(item["id"])
    payload = {
        **entity.payload,
        "status": status,
        "links": links,
        # A reason only describes a blocker: reopening clears the stale one.
        "blocked_reason": reason if status == "blocked" else None,
    }
    if note is not None:
        payload["note"] = note
    if statistics_payload is not None:
        payload["statistics"] = statistics_payload
    audit = f"{hypothesis_id} -> {status} evidence={len(evidence)}"
    if statistics_payload is not None:
        audit += f" stats={_statistics_audit(statistics_payload)}"
    with store.write_transaction():
        corpus.update_payload(hypothesis_id, payload)
        for item in evidence:
            if item["kind"] != "run":
                corpus.link(hypothesis_id, item["id"], REL_HYPOTHESIS_EVIDENCE)
        store.add_audit(actor, "corpus.hypothesis", session_id, audit)
        store.set_fact(
            session_id,
            "corpus_hypothesis",
            {
                "hypothesis_id": hypothesis_id,
                "status": status,
                "evidence": evidence,
                "statistics": statistics_payload,
            },
        )
        if status in CLOSING_STATUSES:
            # A new closure invalidates the critic's verdict: the gate only
            # accepts a review of what is closed NOW, so the old fact is
            # overwritten in the same transaction as the closure.
            store.set_fact(session_id, "critic_review", {"reviewed": False, "verdict": "stale"})
    return {
        "hypothesis_id": hypothesis_id,
        "status": status,
        "evidence": evidence,
        "links": links,
        "note": note,
        "statistics": statistics_payload,
        "blocked_reason": reason if status == "blocked" else None,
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
