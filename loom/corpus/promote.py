"""Promotion of a corpus algorithm into a reusable artifact (spec §11).

The agent writes the file body and hands its exact text to create_proposal;
promote stores those bytes with their digest and writes them only after a human
approves, so what the human reviews is what lands on disk. An approval
re-verifies the digest (the row is a database record, not a trusted file),
writes atomically, and records the provenance chain (algorithm, artifact
sha256, session, who and when) as one ``promote.approve`` audit event.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

# The skill registry's own parser: a proposal must not promise a SKILL.md the
# registry would later refuse to load.
from loom.agent.skills import _split_frontmatter
from loom.corpus.models import Algorithm
from loom.corpus.store import SqliteCorpusStore
from loom.registry.loader import PipelineSpec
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
    "list_proposals",
]

#: Where a promoted algorithm can land: a skill or a registry pipeline.
PROMOTE_TARGETS = ("skill", "pipeline")

#: Target names are file/directory names: the same shape skills already accept.
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

#: An algorithm's provenance is its artifact digest: a row without a real one
#: cannot be audited, so its promotion is refused.
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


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

    def as_dict(self) -> dict[str, Any]:
        """The proposal as the API and the approval queue show it."""
        data = asdict(self)
        data["proposal_id"], data["name"] = data.pop("id"), data.pop("slug")
        data["target_path"] = str(self.payload.get("target_path") or "")
        return data


def _sha256(text: str) -> str:
    """Digest of the exact UTF-8 bytes an approval writes (no newline rewriting)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _algorithm(store: SessionStore, algorithm_id: str) -> tuple[str, str | None, Algorithm]:
    """The stored algorithm, with the artifact digest its provenance needs."""
    entity = SqliteCorpusStore(store).get(algorithm_id)
    if entity is None or entity.kind != "algorithm":
        raise PromoteNotFound(f"unknown corpus algorithm {algorithm_id!r}")
    try:
        algorithm = Algorithm(**entity.payload)
    except TypeError as exc:  # a corrupted payload must not crash the tool
        raise PromoteError(f"algorithm {algorithm_id!r} has a malformed payload: {exc}") from exc
    if not _SHA256.fullmatch(str(algorithm.sha256 or "").strip().lower()):
        raise PromoteError(f"algorithm {algorithm_id!r} has no artifact sha256 to audit")
    return entity.id, entity.session_id, algorithm


def _target_path(target: str, slug: str, skills_root: str | Path, registry: str | Path) -> Path:
    """The file an approval writes; the deployment roots decide where."""
    root = Path(skills_root if target == "skill" else registry).expanduser().resolve()
    return root / slug / ("SKILL.md" if target == "skill" else "pipeline.yaml")


def _validated_content(target: str, content: str) -> None:
    """Refuse content the target format cannot load; no human approves a broken file."""
    if target == "pipeline":
        try:
            PipelineSpec.model_validate(yaml.safe_load(content))
        except (yaml.YAMLError, ValidationError) as exc:
            raise PromoteError(f"the pipeline content is not a valid pipeline.yaml: {exc}") from exc
        return
    try:
        fields, _ = _split_frontmatter(content)
    except ValueError as exc:
        raise PromoteError(str(exc)) from exc
    if not fields.get("name") or not fields.get("description"):
        raise PromoteError("the skill frontmatter needs a name and a description")


def _row(row: Any) -> Promotion:
    values = dict(zip(row.keys(), row, strict=True))
    return Promotion(**{**values, "payload": json.loads(values["payload"])})


def list_proposals(
    store: SessionStore,
    *,
    session_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[Promotion]:
    """Proposals of one session (or all), newest first: the approval queue."""
    columns = {"session_id": session_id, "status": status}
    filters = [(name, value) for name, value in columns.items() if value]
    where = " WHERE " + " AND ".join(f"{name} = ?" for name, _ in filters) if filters else ""
    query = f"SELECT * FROM corpus_promotions{where} ORDER BY created_at DESC LIMIT ?"
    params = [value for _, value in filters] + [max(1, min(limit, 200))]
    with store.locked() as conn:
        return [_row(row) for row in conn.execute(query, params).fetchall()]


def get_proposal(store: SessionStore, proposal_id: str) -> Promotion | None:
    """One proposal by id, or None when it was never created."""
    with store.locked() as conn:
        row = conn.execute(
            "SELECT * FROM corpus_promotions WHERE id = ?", (proposal_id,)
        ).fetchone()
    return None if row is None else _row(row)


def create_proposal(
    store: SessionStore,
    session_id: str,
    algorithm_id: str,
    target: str,
    *,
    content: str,
    name: str,
    actor: str = "agent",
    skills_root: str | Path = "skills",
    registry_root: str | Path = "pipelines",
) -> Promotion:
    """Record a pending proposal; nothing is written outside the database.

    The agent wrote the text; promote only validates it against the target
    format and stores it verbatim, so the approval writes the reviewed bytes.
    """
    if target not in PROMOTE_TARGETS:
        raise PromoteError(f"unknown promotion target {target!r}: expected {PROMOTE_TARGETS}")
    entity_id, entity_session, algorithm = _algorithm(store, algorithm_id)
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    if not _SLUG.fullmatch(slug):
        raise PromoteError(f"{name!r} is not a target name (lowercase letters, digits, hyphens)")
    _validated_content(target, content)
    path = _target_path(target, slug, skills_root, registry_root)
    proposal_id = uuid.uuid4().hex
    session = session_id or entity_session
    payload: dict[str, Any] = {
        "target_path": str(path),
        "content": content,
        "content_sha256": _sha256(content),
        "provenance": {
            "algorithm_id": entity_id,
            "sha256": str(algorithm.sha256 or "").strip().lower(),
            "artifact_path": algorithm.artifact_path,
            "session_id": session,
        },
        "proposed_by": " ".join(actor.split()) or "agent",
        "approval_endpoint": f"/corpus/promote/{proposal_id}/approve",
    }
    created_at = datetime.now(UTC).isoformat()
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    with store.write_transaction() as conn:
        conn.execute(
            "INSERT INTO corpus_promotions"
            " (id, algorithm_id, session_id, target, status, slug, payload, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (proposal_id, entity_id, session, target, "pending", slug, body, created_at),
        )
    return Promotion(
        proposal_id, entity_id, session, target, "pending", slug, created_at, None, None, payload
    )


def _atomic_write(target: Path, content: str) -> None:
    """Write the reviewed text through a temp file, so a crash leaves no half file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{target.name}-", dir=str(target.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def approve_proposal(
    store: SessionStore,
    proposal_id: str,
    *,
    skills_root: str | Path = "skills",
    registry_root: str | Path = "pipelines",
    actor: str = "human",
) -> dict[str, Any]:
    """Write the approved target file and its provenance chain; one way only.

    The row is a database record, not a trusted file: the path and the digest
    are re-verified here, so an edit made after the review cannot write bytes
    nobody approved. An existing target is never overwritten.
    """
    promotion = get_proposal(store, proposal_id)
    if promotion is None:
        raise PromoteNotFound(f"unknown promotion proposal {proposal_id!r}")
    if promotion.status != "pending":
        raise PromoteStateError(f"proposal {proposal_id!r} is already {promotion.status}")
    if promotion.target not in PROMOTE_TARGETS or not _SLUG.fullmatch(promotion.slug):
        raise PromoteError(f"proposal {proposal_id!r} names an unknown target or invalid name")
    path = _target_path(promotion.target, promotion.slug, skills_root, registry_root)
    root = Path(skills_root if promotion.target == "skill" else registry_root)
    root = root.expanduser().resolve()
    recorded = Path(str(promotion.payload.get("target_path") or ""))
    if path != recorded or ".." in recorded.parts or not path.is_relative_to(root):
        raise PromoteError(f"proposal {proposal_id!r} targets {recorded}, not {path}")
    content = promotion.payload.get("content")
    if not isinstance(content, str) or _sha256(content) != promotion.payload.get("content_sha256"):
        raise PromoteError(f"proposal {proposal_id!r} content does not match its recorded digest")
    if path.exists() and path.read_bytes() != content.encode("utf-8"):
        raise PromoteStateError(f"target already exists: {path}")
    approved_by = " ".join(actor.split()) or "human"
    approved_at = datetime.now(UTC).isoformat()
    stored = promotion.payload.get("provenance")
    chain: dict[str, Any] = dict(stored) if isinstance(stored, dict) else {}
    chain.update(
        target=promotion.target,
        target_path=str(path),
        content_sha256=_sha256(content),
        approved_by=approved_by,
        approved_at=approved_at,
    )
    _atomic_write(path, content)
    with store.write_transaction() as conn:
        updated = conn.execute(
            "UPDATE corpus_promotions SET status = 'approved', approved_at = ?, approved_by = ?"
            " WHERE id = ? AND status = 'pending'",
            (approved_at, approved_by, proposal_id),
        )
        if updated.rowcount != 1:  # another approver won the race: no audit claim
            raise PromoteStateError(f"proposal {proposal_id!r} is no longer pending")
        detail = json.dumps(chain, ensure_ascii=False, sort_keys=True)
        store.add_audit(approved_by, "promote.approve", promotion.session_id, detail)
    return dict(
        proposal_id=proposal_id,
        status="approved",
        target=promotion.target,
        target_path=str(path),
        provenance=chain,
    )
