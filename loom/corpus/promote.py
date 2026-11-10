"""Promotion of a corpus algorithm into a reusable artifact (spec §11).

``promote`` is the single mandatory human decision of the research loop: the
agent only *proposes*, a human approves, and only then does a file appear in
the skills or pipeline registry. The proposal is durable, so a restart between
the proposal and the decision loses nothing; an unapproved algorithm keeps
living in the corpus with its artifact, description and experiment notes.

The approved file carries the provenance chain it came from: the algorithm
entity, the sha256 of its artifact, the experiment notes whose numbers the same
artifact produced, the session/step, and who approved it when. The chain is
also written as one ``promote.approve`` audit event, so the decision is
attributable long after the file is edited.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from loom.corpus.models import Algorithm
from loom.corpus.store import SqliteCorpusStore
from loom.registry.enums import AnalysisType
from loom.registry.loader import PipelineSpec
from loom.registry.on_demand import validate_revision
from loom.server.store import SessionStore

__all__ = [
    "PROMOTE_TARGETS",
    "PromoteError",
    "PromoteNotFound",
    "PromoteStateError",
    "Promotion",
    "approve_proposal",
    "create_proposal",
    "get_proposal",
]

#: Where a promoted algorithm can land: a skill, a registry pipeline, a chain step.
PROMOTE_TARGETS = ("skill", "pipeline", "chain_step")

#: Target names are file/directory names: the same shape skills already accept.
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


class PromoteError(ValueError):
    """A promotion that cannot be proposed or approved (422 by default)."""

    status = 422


class PromoteNotFound(PromoteError):
    """No algorithm or proposal with this id."""

    status = 404


class PromoteStateError(PromoteError):
    """The proposal is not pending, or the target file already exists."""

    status = 409


@dataclass(frozen=True)
class Promotion:
    """One durable proposal row: what would be written, and whether it was."""

    id: str
    algorithm_id: str
    session_id: str | None
    target: str
    status: str
    slug: str
    created_at: str
    approved_at: str | None
    approved_by: str | None
    payload: dict[str, Any]


def _now() -> str:
    """Current time as an ISO-8601 UTC string."""
    return datetime.now(UTC).isoformat()


def _one_line(value: str) -> str:
    return " ".join(str(value).split())


def _slug(value: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    if not _SLUG.fullmatch(text):
        raise PromoteError(
            f"{value!r} is not a valid target name; pass a lowercase name"
            " (letters, digits and hyphens)"
        )
    return text


def _pipeline_identity(
    *, analysis_type: str | None, nextflow: str | None, revision: str | None
) -> dict[str, str]:
    """The registry identity a pipeline manifest cannot be written without.

    ``analysis_type`` is an enum and the Nextflow project/revision is a fact
    about the upstream pipeline: neither can be derived from an ``Algorithm``
    (code + sha256). The proposer names them, the human approves that statement,
    and a missing field is refused *before* a proposal exists — a manifest the
    registry would collect into ``errors()`` is a decision nobody can act on.
    """
    missing = [
        name
        for name, value in (
            ("analysis_type", analysis_type),
            ("nextflow", nextflow),
            ("revision", revision),
        )
        if not (value or "").strip()
    ]
    if missing:
        raise PromoteError(
            "target 'pipeline' writes a loom.registry pipeline.yaml, which needs "
            "its analysis type, Nextflow project and pinned revision; missing: "
            f"{', '.join(missing)}"
        )
    try:
        resolved_type = AnalysisType(str(analysis_type).strip())
    except ValueError as exc:
        raise PromoteError(
            f"unknown analysis_type {analysis_type!r}: expected one of "
            f"{', '.join(item.value for item in AnalysisType)}"
        ) from exc
    try:
        pinned = validate_revision(str(revision))
    except ValueError as exc:
        raise PromoteError(str(exc)) from exc
    return {
        "analysis_type": resolved_type.value,
        "nextflow": str(nextflow).strip(),
        "revision": pinned,
    }


def _algorithm(store: SessionStore, algorithm_id: str) -> tuple[str, str | None, Algorithm]:
    """The stored algorithm entity as a typed payload, or PromoteNotFound."""
    entity = SqliteCorpusStore(store).get(algorithm_id)
    if entity is None or entity.kind != "algorithm":
        raise PromoteNotFound(f"unknown corpus algorithm {algorithm_id!r}")
    try:
        algorithm = Algorithm(**entity.payload)
    except TypeError as exc:  # a corrupted payload must not crash the tool
        raise PromoteError(f"algorithm {algorithm_id!r} has a malformed payload: {exc}") from exc
    return entity.id, entity.session_id, algorithm


def _target_path(
    target: str, slug: str, skills_root: str | Path, registry_root: str | Path
) -> Path:
    skills = Path(skills_root).expanduser().resolve()
    registry = Path(registry_root).expanduser().resolve()
    if target == "skill":
        return skills / slug / "SKILL.md"
    if target == "pipeline":
        return registry / slug / "pipeline.yaml"
    return registry / "chains" / f"{slug}.yaml"


def _row(row: Any) -> Promotion:
    return Promotion(
        id=row["id"],
        algorithm_id=row["algorithm_id"],
        session_id=row["session_id"],
        target=row["target"],
        status=row["status"],
        slug=row["slug"],
        created_at=row["created_at"],
        approved_at=row["approved_at"],
        approved_by=row["approved_by"],
        payload=json.loads(row["payload"]),
    )


def get_proposal(store: SessionStore, proposal_id: str) -> Promotion | None:
    """One proposal by id, or None when it was never created."""
    with store.locked() as conn:
        row = conn.execute(
            "SELECT * FROM corpus_promotions WHERE id = ?", (proposal_id,)
        ).fetchone()
    return None if row is None else _row(row)


def create_proposal(
    store: SessionStore,
    *,
    algorithm_id: str,
    target: str,
    session_id: str | None = None,
    name: str | None = None,
    description: str | None = None,
    analysis_type: str | None = None,
    nextflow: str | None = None,
    revision: str | None = None,
    skills_root: str | Path = "skills",
    registry_root: str | Path = "pipelines",
) -> dict[str, Any]:
    """Record a pending proposal; nothing is written outside the database.

    Args:
        store: Durable store owning the corpus tables.
        algorithm_id: Corpus algorithm the proposal promotes.
        target: ``skill``, ``pipeline`` or ``chain_step``.
        session_id: Session that asked for the promotion (defaults to the
            algorithm's session).
        name: Target name; the algorithm name when omitted.
        description: One-line description; the algorithm's when omitted.
        analysis_type: Registry analysis type; required for ``pipeline``.
        nextflow: Nextflow project or repo-local ``.nf`` script; required for
            ``pipeline``.
        revision: Pinned upstream revision; required for ``pipeline``.
        skills_root: Skills directory that would receive the skill.
        registry_root: Pipeline registry that would receive the manifest.

    Returns:
        The proposal as the tool and the API return it.

    Raises:
        PromoteNotFound: No algorithm with this id.
        PromoteStateError: The target file already exists.
        PromoteError: Unknown target, invalid name, a malformed algorithm, or a
            pipeline identity the registry cannot accept.

    """
    if target not in PROMOTE_TARGETS:
        raise PromoteError(
            f"unknown promotion target {target!r}: expected one of {PROMOTE_TARGETS}"
        )
    entity_id, entity_session, algorithm = _algorithm(store, algorithm_id)
    slug = _slug(name or algorithm.name)
    path = _target_path(target, slug, skills_root, registry_root)
    if path.exists():
        raise PromoteStateError(f"target already exists: {path}")
    identity = (
        _pipeline_identity(analysis_type=analysis_type, nextflow=nextflow, revision=revision)
        if target == "pipeline"
        else None
    )
    if identity is not None:
        # Validate the entry before the human is asked to approve it: a proposal
        # must never promise a file loom.registry would reject.
        _validated_pipeline(_pipeline_payload(slug=slug, algorithm=algorithm, identity=identity))

    proposal_id = uuid.uuid4().hex
    created_at = _now()
    proposal: dict[str, Any] = {
        "proposal_id": proposal_id,
        "algorithm_id": entity_id,
        "target": target,
        "status": "pending",
        "name": slug,
        "description": _one_line(description or algorithm.description) or slug,
        "target_path": str(path),
        "sha256": algorithm.sha256,
        "artifact_path": algorithm.artifact_path,
        "session_id": session_id or entity_session,
        "created_at": created_at,
        "approval_endpoint": f"/corpus/promote/{proposal_id}/approve",
    }
    if identity is not None:
        proposal["pipeline"] = identity
    with store.write_transaction() as conn:
        conn.execute(
            "INSERT INTO corpus_promotions"
            " (id, algorithm_id, session_id, target, status, slug, payload, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                proposal_id,
                entity_id,
                proposal["session_id"],
                target,
                "pending",
                slug,
                json.dumps(proposal, ensure_ascii=False, sort_keys=True),
                created_at,
            ),
        )
    return proposal


def _provenance(
    store: SessionStore,
    *,
    algorithm_id: str,
    algorithm: Algorithm,
    session_id: str | None,
    target: str,
    target_path: Path,
    approved_by: str,
    approved_at: str,
) -> dict[str, Any]:
    """The chain the approval certifies: code → evidence → session/step → human.

    Experiment notes are the corpus records whose numbers the same artifact
    produced; they are the benchmark/fixture evidence of this promotion. Step
    ids come from the corpus rows themselves (the entity model keeps them out
    of the payload), so nothing here is inferred.
    """
    notes: list[str] = []
    steps: list[str] = []
    if session_id:
        with store.locked() as conn:
            rows = conn.execute(
                "SELECT id, kind, step_id, payload FROM corpus_entities"
                " WHERE session_id = ? ORDER BY rowid",
                (session_id,),
            ).fetchall()
        for row in rows:
            if row["id"] == algorithm_id:
                if row["step_id"] and row["step_id"] not in steps:
                    steps.append(row["step_id"])
                continue
            if row["kind"] != "experiment_note":
                continue
            payload = json.loads(row["payload"])
            if payload.get("artifact_path") != algorithm.artifact_path:
                continue
            notes.append(row["id"])
            if row["step_id"] and row["step_id"] not in steps:
                steps.append(row["step_id"])
    return {
        "algorithm_id": algorithm_id,
        "sha256": algorithm.sha256,
        "artifact_path": algorithm.artifact_path,
        "session_id": session_id,
        "experiment_notes": notes,
        "steps": steps,
        "target": target,
        "target_path": str(target_path),
        "approved_by": approved_by,
        "approved_at": approved_at,
    }


def _render_skill(*, slug: str, algorithm: Algorithm, chain: dict[str, Any]) -> str:
    description = _one_line(algorithm.description) or slug
    steps = ", ".join(chain["steps"]) or "нет шага"
    notes = ", ".join(chain["experiment_notes"]) or "нет записей эксперимента"
    body = "\n".join(
        [
            "# Когда применять",
            "",
            description,
            "",
            "# Что запускать",
            "",
            f"Код алгоритма `{slug}` лежит в артефакте `{algorithm.artifact_path}`"
            f" (sha256 `{algorithm.sha256}`). Запускай его так, как записано в артефакте;"
            " входы и параметры — из описания выше.",
            "",
            "# Провенанс",
            "",
            f"- Algorithm: `{chain['algorithm_id']}` (sha256 `{algorithm.sha256}`)",
            f"- Сессия: `{chain['session_id']}`; шаги: {steps}",
            f"- Эксперименты: {notes}",
            f"- Подтверждено: `{chain['approved_by']}` в `{chain['approved_at']}`",
        ]
    )
    return "\n".join(
        [
            "---",
            f"name: {slug}",
            f"description: {description}",
            f"when: Подтверждено из корпуса: алгоритм {chain['algorithm_id']}",
            "pipelines: []",
            "version: 1",
            "---",
            "",
            body,
            "",
        ]
    )


def _pipeline_payload(
    *, slug: str, algorithm: Algorithm, identity: dict[str, str]
) -> dict[str, Any]:
    """The registry manifest a promoted algorithm becomes.

    It carries only what the promotion actually knows: the algorithm's name and
    description, the identity the proposer named, and an empty parameter set.
    Thresholds and expected outputs stay empty rather than invented — the
    manifest is a draft the domain expert fills before the registry approves it.
    """
    return {
        "schema_version": 1,
        "name": slug,
        "version": "0.1.0",
        "description": _one_line(algorithm.description) or slug,
        "analysis_type": identity["analysis_type"],
        "organism_scope": [],
        "input_types": [],
        "reference_required": True,
        "tier": "optional",
        "status": "draft",
        "nextflow": {"pipeline": identity["nextflow"], "revision": identity["revision"]},
        "parameters": [],
        "thresholds": {},
        "expected_outputs": [],
    }


def _validated_pipeline(payload: dict[str, Any]) -> PipelineSpec:
    """The manifest as ``loom.registry`` reads it; a rejected one is never written."""
    try:
        return PipelineSpec.model_validate(payload)
    except ValidationError as exc:
        raise PromoteError(
            f"the pipeline manifest does not validate against loom.registry: {exc}"
        ) from exc


def _render_pipeline(
    *,
    slug: str,
    algorithm: Algorithm,
    chain: dict[str, Any],
    identity: dict[str, str],
) -> str:
    spec = _validated_pipeline(_pipeline_payload(slug=slug, algorithm=algorithm, identity=identity))
    header = [
        f"pipelines/{slug}/pipeline.yaml - draft promoted from corpus algorithm"
        f" {chain['algorithm_id']}.",
        f"Approved by {chain['approved_by']} at {chain['approved_at']};"
        f" artifact {algorithm.artifact_path} sha256 {algorithm.sha256}.",
        "status: draft - fill the parameters, thresholds and expected outputs, then"
        f" approve the manifest with POST /pipelines/{slug}/approve",
    ]
    return (
        "\n".join(f"# {line}" for line in header)
        + "\n"
        + yaml.safe_dump(spec.model_dump(mode="json"), sort_keys=False, allow_unicode=True)
    )


def _render_chain(*, slug: str, algorithm: Algorithm, chain: dict[str, Any]) -> str:
    header = [
        f"pipelines/chains/{slug}.yaml - chain step promoted from corpus algorithm"
        f" {chain['algorithm_id']}.",
        f"Approved by {chain['approved_by']} at {chain['approved_at']};"
        f" artifact {algorithm.artifact_path} sha256 {algorithm.sha256}.",
        f"The step runs the pipeline '{slug}': promote the algorithm to a pipeline"
        " first, or point 'pipeline' at an existing registry pipeline.",
    ]
    payload = {
        "id": slug,
        "data_kind": "unknown",
        "organism_scope": [],
        "steps": [{"id": slug, "pipeline": slug, "params": {}, "inputs": {}}],
    }
    return (
        "\n".join(f"# {line}" for line in header)
        + "\n"
        + yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    )


def _render(
    target: str,
    *,
    slug: str,
    algorithm: Algorithm,
    chain: dict[str, Any],
    identity: dict[str, str] | None = None,
) -> str:
    if target == "skill":
        return _render_skill(slug=slug, algorithm=algorithm, chain=chain)
    if target == "pipeline":
        if identity is None:
            raise PromoteError(
                "a pipeline promotion needs its analysis type, Nextflow project and"
                " pinned revision; re-propose it with those fields"
            )
        return _render_pipeline(slug=slug, algorithm=algorithm, chain=chain, identity=identity)
    return _render_chain(slug=slug, algorithm=algorithm, chain=chain)


def approve_proposal(
    store: SessionStore,
    proposal_id: str,
    *,
    actor: str = "user",
    skills_root: str | Path = "skills",
    registry_root: str | Path = "pipelines",
) -> dict[str, Any]:
    """Write the approved target file and the provenance chain; one way only.

    Args:
        store: Durable store owning the corpus and promotion tables.
        proposal_id: Proposal created by :func:`create_proposal`.
        actor: The human who approved it, recorded in the audit trail.
        skills_root: Skills directory the proposal was made against.
        registry_root: Pipeline registry the proposal was made against.

    Returns:
        ``{"proposal_id", "status", "target", "target_path", "provenance"}``.

    Raises:
        PromoteNotFound: No proposal with this id.
        PromoteStateError: The proposal is already approved.
        PromoteError: The algorithm payload no longer validates.
        OSError: The target directory is not writable (the proposal stays pending).

    """
    promotion = get_proposal(store, proposal_id)
    if promotion is None:
        raise PromoteNotFound(f"unknown promotion proposal {proposal_id!r}")
    if promotion.status != "pending":
        raise PromoteStateError(
            f"proposal {proposal_id!r} is already {promotion.status}; nothing to approve"
        )
    _, entity_session, algorithm = _algorithm(store, promotion.algorithm_id)
    approved_by = _one_line(actor) or "user"
    approved_at = _now()
    # The chain belongs to the session the algorithm came from, not to the one
    # that asked: a topic continuation promotes an earlier session's material.
    session_id = entity_session or promotion.session_id
    # The path recorded at proposal time is what the human approved: a root
    # that no longer resolves to it (a moved registry) refuses the approval
    # instead of writing the file somewhere the proposal never named.
    path = _target_path(promotion.target, promotion.slug, skills_root, registry_root)
    recorded = Path(str(promotion.payload["target_path"]))
    if path != recorded:
        raise PromoteError(
            f"proposal {proposal_id!r} targets {recorded}, the configured root resolves"
            f" to {path}: re-propose the promotion against the current roots"
        )
    chain = _provenance(
        store,
        algorithm_id=promotion.algorithm_id,
        algorithm=algorithm,
        session_id=session_id,
        target=promotion.target,
        target_path=path,
        approved_by=approved_by,
        approved_at=approved_at,
    )
    # Re-read and re-validate the registry identity stored at proposal time: an
    # entry the registry would reject must not be written even if the proposal
    # row was changed after the human saw it.
    identity: dict[str, str] | None = None
    if promotion.target == "pipeline":
        stored = promotion.payload.get("pipeline")
        if not isinstance(stored, dict):
            raise PromoteError(
                f"proposal {proposal_id!r} carries no registry identity;"
                " re-propose the promotion with analysis_type, nextflow and revision"
            )
        identity = _pipeline_identity(
            analysis_type=stored.get("analysis_type"),
            nextflow=stored.get("nextflow"),
            revision=stored.get("revision"),
        )
    content = _render(
        promotion.target,
        slug=promotion.slug,
        algorithm=algorithm,
        chain=chain,
        identity=identity,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    with store.write_transaction() as conn:
        updated = conn.execute(
            "UPDATE corpus_promotions SET status = 'approved', approved_at = ?, approved_by = ?"
            " WHERE id = ? AND status = 'pending'",
            (approved_at, approved_by, proposal_id),
        )
        if updated.rowcount != 1:  # another approver won the race: no audit claim
            raise PromoteStateError(
                f"proposal {proposal_id!r} is no longer pending; nothing to approve"
            )
        store.add_audit(
            approved_by,
            "promote.approve",
            session_id,
            json.dumps(chain, ensure_ascii=False, sort_keys=True),
        )
    return {
        "proposal_id": proposal_id,
        "status": "approved",
        "target": promotion.target,
        "target_path": str(path),
        "provenance": chain,
    }
