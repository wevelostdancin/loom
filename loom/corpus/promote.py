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

A pipeline proposal that states its full specification — parameters, expected
outputs, thresholds, resources — produces a manifest the registry can launch
(``status: approved``); an incomplete one stays a draft, and the proposal's
``warnings`` say exactly what is missing. The manifest is validated before the
proposal exists and re-validated at approval, so a human is never asked to
approve a file ``loom.registry`` would reject.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from collections.abc import Mapping, Sequence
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
    "list_proposals",
]

#: Where a promoted algorithm can land: a skill, a registry pipeline, a chain step.
PROMOTE_TARGETS = ("skill", "pipeline", "chain_step")

#: Target names are file/directory names: the same shape skills already accept.
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

#: Code files a promoted pipeline may name next to its manifest.
_SCRIPT_SUFFIXES = (".nf", ".py")

#: Upper bound on the promoted code file copied next to the manifest. A pipeline
#: entry is a script, not a data dump: a larger file is a mistake in the corpus
#: payload, and copying it into the registry would ship it to every run.
_MAX_SCRIPT_BYTES = 5 * 1024 * 1024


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
        return {
            "proposal_id": self.id,
            "algorithm_id": self.algorithm_id,
            "session_id": self.session_id,
            "target": self.target,
            "status": self.status,
            "name": self.slug,
            "target_path": str(self.payload.get("target_path") or ""),
            "created_at": self.created_at,
            "approved_at": self.approved_at,
            "approved_by": self.approved_by,
            "payload": self.payload,
        }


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


def list_proposals(
    store: SessionStore,
    *,
    session_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[Promotion]:
    """Proposals of one session (or all), newest first.

    The approval queue reads this: an agent may propose several promotions in a
    research session, and the human decides each one from the session itself.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if session_id:
        clauses.append("session_id = ?")
        params.append(session_id)
    if status:
        clauses.append("status = ?")
        params.append(status)
    query = "SELECT * FROM corpus_promotions"
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(max(1, min(int(limit), 200)))
    with store.locked() as conn:
        rows = conn.execute(query, params).fetchall()
    return [_row(row) for row in rows]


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
    parameters: Sequence[Mapping[str, Any]] | None = None,
    expected_outputs: Sequence[Mapping[str, Any]] | None = None,
    thresholds: Mapping[str, float] | None = None,
    resources: Mapping[str, int] | None = None,
    input_types: Sequence[str] | None = None,
    organism_scope: Sequence[str] | None = None,
    script: str | None = None,
    skills_root: str | Path = "skills",
    registry_root: str | Path = "pipelines",
    artifact_roots: Sequence[str | Path] = (),
) -> dict[str, Any]:
    """Record a pending proposal; nothing is written outside the database.

    A pipeline proposal that states its full specification produces a manifest
    the registry can launch: the parameters, expected outputs, thresholds and
    resources are validated against ``loom.registry`` here, before a human is
    asked to approve them, and the manifest is ``approved`` (runnable) only when
    it declares expected outputs. Everything stays optional so the old call —
    identity only — keeps producing an honest draft with a warning that names
    what is missing.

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
        parameters: Parameter declarations (``name/type/description/required/
            default``) written into the manifest.
        expected_outputs: Artefacts the pipeline produces (``name/path/kind/
            format``); a non-empty list is what makes the manifest runnable.
        thresholds: Metric thresholds of the verdict; keys must be metrics of
            the declared analysis type.
        resources: ``{"cpus": int, "memory_gb": int}`` for the manifest.
        input_types: Input kinds the pipeline consumes (e.g. ``["fastq"]``).
        organism_scope: Organisms the pipeline applies to.
        script: Relative path of the ``.nf``/``.py`` file that carries the promoted
            code inside the future ``pipelines/<name>/`` directory; recorded in
            the proposal and the manifest header, never written by the approval.
        skills_root: Skills directory that would receive the skill.
        registry_root: Pipeline registry that would receive the manifest.
        artifact_roots: Directories the algorithm artifact may be read from (the
            session workspace and the artifact store). A pipeline proposal that
            names a script resolves it here and records the verified path, so
            the approval copies exactly the code the human reviewed.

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
    code_file = _script_file(script)
    source: Path | None = None
    if target == "pipeline" and code_file is not None:
        # Fail before a human is asked: a proposal whose code cannot be read, or
        # no longer matches the digest the corpus recorded, is a promotion
        # nobody can approve -- and approving it would copy unreviewed bytes.
        source = _resolve_artifact(algorithm, artifact_roots)
        _verified_file(algorithm, source)
    identity = (
        _pipeline_identity(analysis_type=analysis_type, nextflow=nextflow, revision=revision)
        if target == "pipeline"
        else None
    )
    summary = _one_line(description or algorithm.description) or slug
    manifest: dict[str, Any] | None = None
    warnings: list[str] = []
    if identity is not None:
        manifest = _pipeline_manifest(
            slug=slug,
            algorithm=algorithm,
            identity=identity,
            description=summary,
            parameters=parameters,
            expected_outputs=expected_outputs,
            thresholds=thresholds,
            resources=resources,
            input_types=input_types,
            organism_scope=organism_scope,
        )
        # Validate the entry before the human is asked to approve it: a proposal
        # must never promise a file loom.registry would reject.
        _validated_pipeline(manifest)
        warnings = _pipeline_warnings(manifest, script=code_file)

    proposal_id = uuid.uuid4().hex
    created_at = _now()
    proposal: dict[str, Any] = {
        "proposal_id": proposal_id,
        "algorithm_id": entity_id,
        "target": target,
        "status": "pending",
        "name": slug,
        "description": summary,
        "target_path": str(path),
        "sha256": algorithm.sha256,
        "artifact_path": algorithm.artifact_path,
        "session_id": session_id or entity_session,
        "created_at": created_at,
        "approval_endpoint": f"/corpus/promote/{proposal_id}/approve",
    }
    if identity is not None and manifest is not None:
        proposal["pipeline"] = identity
        proposal["manifest"] = manifest
        proposal["warnings"] = warnings
        if code_file is not None:
            proposal["script"] = code_file
            proposal["script_source"] = str(source) if source is not None else None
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


def _pipeline_manifest(
    *,
    slug: str,
    algorithm: Algorithm,
    identity: dict[str, str],
    description: str | None = None,
    parameters: Sequence[Mapping[str, Any]] | None = None,
    expected_outputs: Sequence[Mapping[str, Any]] | None = None,
    thresholds: Mapping[str, float] | None = None,
    resources: Mapping[str, int] | None = None,
    input_types: Sequence[str] | None = None,
    organism_scope: Sequence[str] | None = None,
) -> dict[str, Any]:
    """The registry manifest a promoted algorithm becomes.

    The manifest carries the specification the proposer stated — parameters,
    expected outputs, thresholds, resources, inputs and organism scope — and
    nothing invented. ``status`` is ``approved`` (the registry's runnable value)
    only when the manifest declares expected outputs: without them
    ``loom.execution.compiler`` has nothing to verify, so the manifest stays a
    draft until a human fills them in.
    """
    outputs = _mappings(expected_outputs, "expected_outputs")
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "name": slug,
        "version": "0.1.0",
        "description": _one_line(description or algorithm.description) or slug,
        "analysis_type": identity["analysis_type"],
        "organism_scope": _string_list(organism_scope, "organism_scope"),
        "input_types": _string_list(input_types, "input_types"),
        "reference_required": True,
        "tier": "optional",
        "status": "approved" if outputs else "draft",
        "nextflow": {"pipeline": identity["nextflow"], "revision": identity["revision"]},
        "parameters": _mappings(parameters, "parameters"),
        "thresholds": dict(thresholds or {}),
        "expected_outputs": outputs,
    }
    if resources is not None:
        # Omitted rather than null: a manifest that declares no resources keeps
        # the runner's deployment default instead of an explicit empty block.
        manifest["resources"] = dict(resources)
    return manifest


def _mappings(items: Sequence[Mapping[str, Any]] | None, field: str) -> list[dict[str, Any]]:
    """The entries as plain dicts; a non-mapping entry is a promotion error."""
    result: list[dict[str, Any]] = []
    for item in items or ():
        if not isinstance(item, Mapping):
            raise PromoteError(f"{field} entries must be mappings, got {type(item).__name__}")
        result.append(dict(item))
    return result


def _string_list(value: Sequence[str] | None, field: str) -> list[str]:
    """The value as a list of strings.

    A bare string is refused: it would be iterated into single characters and
    the manifest would silently declare one organism per letter.
    """
    if value is None:
        return []
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise PromoteError(f"{field} must be a list of strings")
    return [str(item) for item in value]


def _script_file(script: str | None) -> str | None:
    """The code file the promoted pipeline keeps next to its manifest.

    Only a relative path inside the future pipeline directory is accepted: the
    approval writes ``pipelines/<slug>/``, and a path escaping it (absolute or
    with ``..``) would name a file the promotion never owns.
    """
    if script is None:
        return None
    text = str(script).strip()
    if not text:
        return None
    candidate = Path(text)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise PromoteError(f"script {script!r} must be a relative path inside pipelines/<name>/")
    if candidate.suffix not in _SCRIPT_SUFFIXES:
        raise PromoteError(f"script {script!r} must be a Nextflow (.nf) or Python (.py) file")
    return candidate.as_posix()


def _is_under(path: Path, base: Path) -> bool:
    """Whether a path is the base directory or lives inside it."""
    try:
        path.relative_to(base)
    except ValueError:
        return False
    return True


def _resolve_artifact(algorithm: Algorithm, roots: Sequence[str | Path]) -> Path:
    """The promoted code on disk, located under the caller's allowed roots.

    The corpus stores a *path*, not the bytes: an algorithm attached from a
    notebook names an artifact-store key (runs/<session>/<name>), one the agent
    attached directly names a workspace-relative path. Both resolve against the
    roots the caller supplies -- the session workspace and the deployment
    artifact store -- and nothing outside them: the approval copies the bytes
    into the registry, so an arbitrary host path must never be readable through
    a corpus payload.

    Raises:
        PromoteError: The artifact is not under any root, or it is not a file.
    """
    raw = str(algorithm.artifact_path or "").strip()
    if not raw:
        raise PromoteError("the algorithm carries no artifact_path: nothing to promote")
    bases = [Path(root).expanduser().resolve(strict=False) for root in roots]
    candidate = Path(raw)
    if candidate.is_absolute():
        target = candidate.resolve(strict=False)
        if not any(_is_under(target, base) for base in bases):
            allowed = ", ".join(str(base) for base in bases) or "none given"
            raise PromoteError(
                f"artifact {raw!r} is outside the promotion roots ({allowed}): the"
                " promoted code must live in the session workspace or the artifact store"
            )
        if not target.is_file():
            raise PromoteError(f"artifact {raw!r} does not exist")
        return target
    tried: list[str] = []
    for base in bases:
        path = base / candidate
        tried.append(str(path))
        if path.is_file():
            return path.resolve()
    raise PromoteError(
        f"artifact {raw!r} cannot be located under the promotion roots; tried: "
        + (", ".join(tried) if tried else "no roots were given")
    )


def _verified_file(algorithm: Algorithm, path: Path) -> bytes:
    """The artifact bytes, verified against the digest the corpus declared.

    A human approves the code that was reviewed. The corpus row keeps the
    sha256 of the artifact at the moment it was attached; the file on disk may
    have changed since (a notebook re-run, a reused workspace), and copying the
    new bytes would ship code nobody approved under the old name.

    Raises:
        PromoteError: The artifact is too large, unreadable, or hashes differently.
    """
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise PromoteError(f"artifact {algorithm.artifact_path!r} is unreadable: {exc}") from exc
    if size > _MAX_SCRIPT_BYTES:
        raise PromoteError(
            f"artifact {algorithm.artifact_path!r} is {size} bytes; the promotion"
            f" budget is {_MAX_SCRIPT_BYTES}"
        )
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise PromoteError(f"artifact {algorithm.artifact_path!r} is unreadable: {exc}") from exc
    digest = hashlib.sha256(data).hexdigest()
    declared = str(algorithm.sha256 or "").lower()
    if digest != declared:
        raise PromoteError(
            f"artifact {algorithm.artifact_path!r} hashes to {digest}, not the declared"
            f" {declared}: the code changed after it was attached to the corpus;"
            " re-attach the algorithm and re-propose the promotion"
        )
    return data


def _promotion_source(
    algorithm: Algorithm, recorded: object, roots: Sequence[str | Path]
) -> tuple[Path, bytes]:
    """The code bytes an approval writes: the recorded file first, roots second.

    The proposal records the absolute path it verified, so an approval after a
    restart or from another process reads the same file. A vanished recorded
    path falls back to resolving the corpus path against the roots -- and fails
    closed when neither resolves.
    """
    if isinstance(recorded, str) and recorded.strip():
        candidate = Path(recorded).expanduser()
        if candidate.is_file():
            return candidate.resolve(), _verified_file(algorithm, candidate)
    path = _resolve_artifact(algorithm, roots)
    return path, _verified_file(algorithm, path)


def _atomic_write(target: Path, data: bytes) -> None:
    """Write data to target through a temporary file in its directory.

    An approval interrupted mid-write must leave either the previous file or the
    complete new one: a truncated script next to a manifest is a pipeline that
    fails on the next run for a reason nobody can reproduce.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{target.name}-", dir=str(target.parent))
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _pipeline_warnings(manifest: Mapping[str, Any], *, script: str | None) -> list[str]:
    """What a human must know before approving this manifest."""
    warnings: list[str] = []
    if manifest.get("status") != "approved":
        warnings.append(
            "the manifest is a draft: without expected_outputs the registry refuses to"
            " run it and the compiler has no artefact to verify; re-propose it with"
            " expected_outputs to make it runnable"
        )
    if not manifest.get("thresholds"):
        warnings.append(
            "thresholds are empty: the run yields execution provenance but no"
            " reproducibility verdict"
        )
    if script is not None and Path(script).suffix == ".py":
        warnings.append(
            f"script {script!r} is Python: the registry launches Nextflow only, so a"
            " wrapper .nf has to call it"
        )
    return warnings


def _validated_pipeline(payload: dict[str, Any]) -> PipelineSpec:
    """The manifest as ``loom.registry`` reads it; a rejected one is never written."""
    try:
        return PipelineSpec.model_validate(payload)
    except ValidationError as exc:
        raise PromoteError(
            f"the pipeline manifest does not validate against loom.registry: {exc}"
        ) from exc


def _approved_manifest(
    promotion: Promotion, *, algorithm: Algorithm, identity: dict[str, str]
) -> dict[str, Any]:
    """The manifest the proposal stored, re-validated before it is written.

    The row could have changed after the human saw the proposal, so the identity
    comes from the re-validated ``pipeline`` block and the runnable status is
    recomputed from the declared outputs: a row edited to ``approved`` without
    outputs must not produce a manifest the compiler cannot use. A proposal made
    before the specification existed rebuilds the v0 draft.
    """
    stored = promotion.payload.get("manifest")
    if not isinstance(stored, Mapping):
        return _pipeline_manifest(slug=promotion.slug, algorithm=algorithm, identity=identity)
    manifest = dict(stored)
    manifest["name"] = promotion.slug
    manifest["analysis_type"] = identity["analysis_type"]
    manifest["nextflow"] = {"pipeline": identity["nextflow"], "revision": identity["revision"]}
    manifest["status"] = "approved" if manifest.get("expected_outputs") else "draft"
    return manifest


def _render_pipeline(
    *,
    slug: str,
    algorithm: Algorithm,
    chain: dict[str, Any],
    manifest: dict[str, Any],
    script: str | None = None,
) -> str:
    """The approved pipeline.yaml: the manifest plus the header that explains it."""
    spec = _validated_pipeline(manifest)
    header = [
        f"pipelines/{slug}/pipeline.yaml - "
        f"{'runnable' if spec.runnable else 'draft'} pipeline promoted from corpus"
        f" algorithm {chain['algorithm_id']}.",
        f"Approved by {chain['approved_by']} at {chain['approved_at']};"
        f" artifact {algorithm.artifact_path} sha256 {algorithm.sha256}.",
    ]
    if script is not None:
        header.append(
            f"script: pipelines/{slug}/{script} - the promoted code is copied next to"
            " this manifest from the corpus artifact, verified by its sha256"
        )
    if spec.runnable:
        header.append(
            "status: approved - runnable as is; the manifest declares its outputs,"
            " parameters and thresholds"
        )
    else:
        header.append(
            "status: draft - fill the parameters, thresholds and expected outputs, then"
            f" approve the manifest with POST /pipelines/{slug}/approve"
        )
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
    manifest: dict[str, Any] | None = None,
    script: str | None = None,
) -> str:
    if target == "skill":
        return _render_skill(slug=slug, algorithm=algorithm, chain=chain)
    if target == "pipeline":
        if manifest is None:
            raise PromoteError(
                "a pipeline promotion needs its analysis type, Nextflow project and"
                " pinned revision; re-propose it with those fields"
            )
        return _render_pipeline(
            slug=slug,
            algorithm=algorithm,
            chain=chain,
            manifest=manifest,
            script=script,
        )
    return _render_chain(slug=slug, algorithm=algorithm, chain=chain)


def approve_proposal(
    store: SessionStore,
    proposal_id: str,
    *,
    actor: str = "user",
    skills_root: str | Path = "skills",
    registry_root: str | Path = "pipelines",
    artifact_roots: Sequence[str | Path] = (),
) -> dict[str, Any]:
    """Write the approved target file and the provenance chain; one way only.

    Args:
        store: Durable store owning the corpus and promotion tables.
        proposal_id: Proposal created by :func:`create_proposal`.
        actor: The human who approved it, recorded in the audit trail.
        skills_root: Skills directory the proposal was made against.
        registry_root: Pipeline registry the proposal was made against.
        artifact_roots: Fallback directories for the promoted code when the path
            recorded at proposal time no longer exists. The bytes are always
            verified against the corpus digest before they are copied.

    Returns:
        ``{"proposal_id", "status", "target", "target_path", "provenance"}``,
        plus ``"script_path"`` when a promoted code file was written next to
        the manifest.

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
    manifest: dict[str, Any] | None = None
    script: str | None = None
    script_target: Path | None = None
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
        manifest = _approved_manifest(promotion, algorithm=algorithm, identity=identity)
        raw_script = promotion.payload.get("script")
        script = _script_file(str(raw_script)) if raw_script else None
        if script is not None:
            # The code goes in first: a manifest that names a script nobody
            # wrote is a pipeline that fails on its first run. The bytes are
            # re-verified here, so what lands in the registry is exactly the
            # code whose digest the human approved.
            source_path, source_bytes = _promotion_source(
                algorithm, promotion.payload.get("script_source"), artifact_roots
            )
            chain["script"] = script
            chain["script_source"] = str(source_path)
            chain["script_sha256"] = hashlib.sha256(source_bytes).hexdigest()
            script_target = path.parent / script
            _atomic_write(script_target, source_bytes)
    content = _render(
        promotion.target,
        slug=promotion.slug,
        algorithm=algorithm,
        chain=chain,
        manifest=manifest,
        script=script,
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
    result: dict[str, Any] = {
        "proposal_id": proposal_id,
        "status": "approved",
        "target": promotion.target,
        "target_path": str(path),
        "provenance": chain,
    }
    if script_target is not None:
        result["script_path"] = str(script_target)
    return result
