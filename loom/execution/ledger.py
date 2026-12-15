"""Write-ahead run ledger, input manifests and run ownership (spec §4.5).

A RunRecord exists before the side effect. The ledger enforces three rules the
recovery layer depends on:

* one idempotency key never creates a second side effect;
* only the recorded owner_instance_id/boot_id may move a run through
  prelaunch/running or finish it;
* a terminal execution state is final. Verification may still be invalidated
  (outputs disappeared or changed) with an audit event, never rewritten.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator

from loom.execution.models import (
    OPEN_RUN_STATES,
    TERMINAL_RUN_STATES,
    ExecutionPlan,
    PlanStep,
    RunState,
    VerificationState,
    canonical_json,
)
from loom.store import SessionStore

__all__ = [
    "InputEntry",
    "InputManifest",
    "LedgerError",
    "RunConflict",
    "RunLedger",
    "RunNotFound",
    "RunOwnershipError",
    "RunRecord",
    "RunState",
    "RunStateError",
    "VerificationState",
    "build_input_manifest",
    "compute_idempotency_key",
    "new_boot_id",
]


#: A run heartbeat older than this means its owner is stale enough to adopt.
#: A caller may override it explicitly with adopt_stale_runs(stale_before=...).
DEFAULT_STALE_AFTER_SECONDS = 60.0


def _now() -> str:
    """Current time as an ISO-8601 UTC string."""
    return datetime.now(UTC).isoformat()


def new_boot_id() -> str:
    """Generate a fresh per-process boot id.

    Every process start must generate a NEW id: ownership adoption treats a
    different boot_id as a previous process and refuses to mistake a restart
    on the same machine for the same boot. Do not reuse a hostname or pid.
    """
    return uuid.uuid4().hex


def _timezone_aware(value: str | datetime, *, label: str) -> datetime:
    """Parse an ISO-8601 timestamp and require an explicit timezone.

    Lexicographic comparison of RFC 3339 strings with different offsets is
    wrong; every liveness comparison goes through aware datetimes.
    """
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"{label} is not a valid ISO-8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware: {value!r}")
    return parsed.astimezone(UTC)


class LedgerError(RuntimeError):
    """Base class for run-ledger failures."""


class RunNotFound(LedgerError, LookupError):
    """The requested run or plan revision does not exist."""


class RunConflict(LedgerError):
    """A write would duplicate or rewrite a different run record."""


class RunOwnershipError(LedgerError):
    """The caller is not the recorded owner of this open run."""


class RunStateError(LedgerError):
    """The requested transition is not legal from the current state."""


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class InputEntry(_Frozen):
    """One deterministic input file entry (spec §4.5)."""

    path: str = Field(min_length=1)
    size: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class InputManifest(_Frozen):
    """Sorted regular-file inputs; the aggregate is part of the idempotency key."""

    entries: tuple[InputEntry, ...] = ()
    aggregate: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _sealed(self) -> InputManifest:
        if self.aggregate != _manifest_digest(self.entries):
            raise ValueError("input manifest aggregate does not match its entries")
        return self

    @classmethod
    def empty(cls) -> InputManifest:
        """A manifest with no inputs."""
        return cls(entries=(), aggregate=_manifest_digest(()))

    @classmethod
    def combined(cls, *manifests: InputManifest) -> InputManifest:
        """Merge manifests built against different roots into one sorted list.

        The executor hashes literal inputs against the workspace/read roots and
        resolved step artifacts against the attempt base separately, so neither
        group can widen the other's allowed roots.
        """
        entries = tuple(
            sorted(
                (entry for manifest in manifests for entry in manifest.entries),
                key=lambda entry: entry.path,
            )
        )
        if len({entry.path for entry in entries}) != len(entries):
            raise ValueError("input manifest paths collide; use a narrower base directory")
        return cls(entries=entries, aggregate=_manifest_digest(entries))


class RunRecord(_Frozen):
    """One persisted write-ahead run row, decoded and typed."""

    run_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    plan_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    step_id: str = Field(min_length=1)
    attempt: int = Field(ge=1)
    tool_call_id: str | None = None
    idempotency_key: str = Field(min_length=1)
    owner_instance_id: str | None = None
    boot_id: str | None = None
    heartbeat_at: str | None = None
    state: RunState
    verification_state: VerificationState
    request: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    work_dir: str = Field(min_length=1)
    launch_lock: str | None = None
    pid: int | None = None
    exit_code: int | None = None
    inputs_hash: str | None = None
    input_manifest: tuple[InputEntry, ...] = ()
    outputs: dict[str, Any] | None = None
    output_hashes_frozen: bool = False
    started_at: str | None = None
    finished_at: str | None = None
    created_at: str = Field(min_length=1)
    updated_at: str = Field(min_length=1)
    error: str | None = None


def _manifest_digest(entries: Iterable[InputEntry]) -> str:
    body = [entry.model_dump(mode="json") for entry in entries]
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _resolve_roots(roots: Iterable[str | Path]) -> tuple[Path, ...]:
    resolved = tuple(dict.fromkeys(Path(root).resolve() for root in roots))
    if not resolved:
        raise ValueError("build_input_manifest needs at least one root")
    for root in resolved:
        if not root.is_dir():
            raise ValueError(f"input root is not a directory: {root}")
    return resolved


def _inside(path: Path, roots: Sequence[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


def _display_path(path: Path, base: Path | None, roots: Sequence[Path]) -> str:
    if base is not None:
        try:
            return path.relative_to(base).as_posix()
        except ValueError:
            pass
    for root in sorted(roots, key=lambda item: len(item.parts), reverse=True):
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            continue
    raise ValueError(f"cannot express input path {path} relative to the roots")


def _file_entry(path: Path, display: str) -> InputEntry:
    hasher = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            size += len(chunk)
            hasher.update(chunk)
    return InputEntry(path=display, size=size, sha256=hasher.hexdigest())


def _collect(
    collected: dict[Path, InputEntry],
    path: Path,
    base: Path | None,
    roots: Sequence[Path],
) -> None:
    """Add one resolved file, keeping the lexicographically first display path.

    The manifest must not depend on the order of the input list: the same file
    reachable through two spellings/symlinks gets one stable entry.
    """
    display = _display_path(path, base, roots)
    existing = collected.get(path)
    if existing is None or display < existing.path:
        collected[path] = _file_entry(path, display)


def _walk_files(directory: Path) -> Iterable[Path]:
    for current, dirnames, filenames in os.walk(directory, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            yield Path(current) / name


def build_input_manifest(
    paths: Iterable[str | Path],
    *,
    roots: Iterable[str | Path],
    base: str | Path | None = None,
) -> InputManifest:
    """Hash regular-file inputs deterministically (path/size/sha256, sorted).

    Directories are expanded recursively. A path or symlink target outside the
    workspace/read roots is rejected before hashing, so a planted symlink
    cannot pull an arbitrary file into the manifest.

    Args:
        paths: Files or directories to hash.
        roots: Allowed roots (workspace plus read roots).
        base: Directory for relative display paths; defaults to the most
            specific matching root.

    Raises:
        ValueError: A path is missing, escapes the roots, or two inputs map to
            the same relative display path.

    """
    root_paths = _resolve_roots(roots)
    base_path = Path(base).resolve() if base is not None else None
    collected: dict[Path, InputEntry] = {}
    for raw in paths:
        candidate = Path(raw)
        if not candidate.is_absolute():
            if base_path is None:
                raise ValueError(f"relative input path {raw!r} needs a base directory")
            candidate = base_path / candidate
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"cannot resolve input path {raw!r}: {exc}") from exc
        if not _inside(resolved, root_paths):
            raise ValueError(f"input path {raw!r} is outside the workspace and read roots")
        if resolved.is_dir():
            for child in _walk_files(resolved):
                try:
                    child_resolved = child.resolve(strict=True)
                except (OSError, RuntimeError) as exc:
                    raise ValueError(f"cannot resolve input path {child}: {exc}") from exc
                if not _inside(child_resolved, root_paths):
                    raise ValueError(
                        f"input path {raw!r} contains a symlink outside the"
                        " workspace and read roots"
                    )
                _collect(collected, child_resolved, base_path, root_paths)
        elif resolved.is_file():
            _collect(collected, resolved, base_path, root_paths)
        else:
            raise ValueError(f"input is not a regular file or directory: {raw!r}")

    if len({entry.path for entry in collected.values()}) != len(collected):
        raise ValueError("input manifest paths collide; use a narrower base directory")
    entries = tuple(sorted(collected.values(), key=lambda entry: entry.path))
    return InputManifest(entries=entries, aggregate=_manifest_digest(entries))


def compute_idempotency_key(
    plan: ExecutionPlan,
    step: PlanStep,
    attempt: int,
    input_manifest: InputManifest,
    *,
    profile_hash: str | None = None,
    config_hash: str | None = None,
) -> str:
    """Content-addressed key of one side effect (spec §4.5).

    A retry increments attempt and therefore gets a new key; the same attempt
    with changed input bytes gets a different key and a different work dir.
    """
    body = {
        "attempt": attempt,
        "config_hash": config_hash,
        "input_manifest": [entry.model_dump(mode="json") for entry in input_manifest.entries],
        "params": dict(step.params),
        "pipeline_content_hash": step.pipeline_content_hash,
        "plan_id": plan.plan_id,
        "profile_hash": profile_hash,
        "reference_sha256": step.reference_sha256,
        "revision": plan.revision,
        "session_id": plan.session_id,
        "step_id": step.id,
    }
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _dumps(value: Mapping[str, Any] | None) -> str | None:
    return None if value is None else canonical_json(dict(value))


def _loads(text: str | None) -> dict[str, Any] | None:
    if text is None:
        return None
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("stored JSON is not an object")
    return value


def _row_to_record(row: sqlite3.Row) -> RunRecord:
    manifest: tuple[InputEntry, ...] = ()
    if row["input_manifest"] is not None:
        manifest = tuple(
            InputEntry.model_validate(entry) for entry in json.loads(row["input_manifest"])
        )
    return RunRecord(
        run_id=row["run_id"],
        session_id=row["session_id"],
        plan_id=row["plan_id"],
        revision=int(row["revision"]),
        step_id=row["step_id"],
        attempt=int(row["attempt"]),
        tool_call_id=row["tool_call_id"],
        idempotency_key=row["idempotency_key"],
        owner_instance_id=row["owner_instance_id"],
        boot_id=row["boot_id"],
        heartbeat_at=row["heartbeat_at"],
        state=RunState(row["state"]),
        verification_state=VerificationState(row["verification_state"]),
        request=_loads(row["request_json"]),
        result=_loads(row["result_json"]),
        work_dir=row["work_dir"],
        launch_lock=row["launch_lock"],
        pid=None if row["pid"] is None else int(row["pid"]),
        exit_code=None if row["exit_code"] is None else int(row["exit_code"]),
        inputs_hash=row["inputs_hash"],
        input_manifest=manifest,
        outputs=_loads(row["outputs_json"]),
        output_hashes_frozen=bool(row["output_hashes_frozen"]),
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        error=row["error"],
    )


def _resolve_step(plan: ExecutionPlan, step: PlanStep | str) -> PlanStep:
    if isinstance(step, PlanStep):
        matching = next((item for item in plan.steps if item.id == step.id), None)
        if matching is None:
            raise ValueError(f"step {step.id!r} does not belong to plan {plan.plan_id}")
        if matching != step:
            raise RunConflict(f"step {step.id!r} does not match the stored plan {plan.plan_id}")
        return matching
    if isinstance(step, str):
        matching = next((item for item in plan.steps if item.id == step), None)
        if matching is None:
            raise ValueError(f"step {step!r} does not belong to plan {plan.plan_id}")
        return matching
    raise TypeError(f"step must be a PlanStep or a step id, got {type(step).__name__}")


class RunLedger:
    """Persist write-ahead RunRecords and guard their transitions.

    Args:
        store: The durable SessionStore that owns the connection.
        owner_instance_id: Identity of this execution process. Transitions are
            only allowed for rows owned by the pair (owner, boot).
        boot_id: Identity of this process boot; adoption treats a different
            boot_id as a dead owner after the execution lease was claimed.

    """

    def __init__(
        self,
        store: SessionStore,
        *,
        owner_instance_id: str | None = None,
        boot_id: str | None = None,
    ) -> None:
        if (owner_instance_id is None) != (boot_id is None):
            raise ValueError("owner_instance_id and boot_id must be provided together")
        if owner_instance_id is not None and not owner_instance_id:
            raise ValueError("owner_instance_id must not be empty")
        if boot_id is not None and not boot_id:
            raise ValueError("boot_id must not be empty")
        self._store = store
        self._owner_instance_id = owner_instance_id
        self._boot_id = boot_id

    # -- reads ---------------------------------------------------------------

    def get(self, run_id: str) -> RunRecord:
        """Return one run by id.

        Raises:
            RunNotFound: No such run.

        """
        with self._store.locked() as conn:
            row = self._row(conn, run_id)
        return _row_to_record(row)

    def find(
        self,
        idempotency_key: str | None = None,
        *,
        run_id: str | None = None,
        session_id: str | None = None,
        plan_id: str | None = None,
        revision: int | None = None,
        step_id: str | None = None,
        attempt: int | None = None,
        tool_call_id: str | None = None,
        owner_instance_id: str | None = None,
        boot_id: str | None = None,
    ) -> RunRecord | None:
        """Find the first run matching the given filters, or None.

        Raises:
            ValueError: No filter was given.

        """
        filters: dict[str, Any] = {
            "idempotency_key": idempotency_key,
            "run_id": run_id,
            "session_id": session_id,
            "plan_id": plan_id,
            "revision": revision,
            "step_id": step_id,
            "attempt": attempt,
            "tool_call_id": tool_call_id,
            "owner_instance_id": owner_instance_id,
            "boot_id": boot_id,
        }
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in filters.items():
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        if not clauses:
            raise ValueError("find needs at least one filter")
        query = "SELECT * FROM runs WHERE " + " AND ".join(clauses) + " ORDER BY created_at, run_id"
        with self._store.locked() as conn:
            row = conn.execute(query, params).fetchone()
        return None if row is None else _row_to_record(row)

    def open_runs(self, session_id: str) -> list[RunRecord]:
        """Runs of a session that still need reconciliation or ownership adoption."""
        states = sorted(state.value for state in OPEN_RUN_STATES)
        placeholders = ", ".join("?" for _ in states)
        with self._store.locked() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE session_id = ?"
                f" AND state IN ({placeholders}) ORDER BY created_at, run_id",
                (session_id, *states),
            ).fetchall()
        return [_row_to_record(row) for row in rows]

    def runs_for_session(self, session_id: str) -> list[RunRecord]:
        """Every RunRecord of a session, oldest first (lineage projection).

        A repair revision carries only the failed steps, so the outcomes of the
        steps that already succeeded live in the ledger. Reading them back is
        what lets a resumed session project its whole lineage without
        re-executing or recompiling anything.
        """
        with self._store.locked() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE session_id = ? ORDER BY created_at, run_id",
                (session_id,),
            ).fetchall()
        return [_row_to_record(row) for row in rows]

    def frozen_outputs(self, run_id: str) -> dict[str, Any]:
        """The output hashes frozen at completion, exactly as recorded.

        Provenance reads these values; it never re-hashes a work dir, so a file
        mutated after completion keeps its recorded digest (the ledger's
        verification state is what flags the drift, never a new digest).

        Raises:
            RunNotFound: No such run.
            RunStateError: The record has no frozen output hashes.

        """
        record = self.get(run_id)
        if not record.output_hashes_frozen:
            raise RunStateError(f"run {run_id} has no frozen output hashes")
        return dict(record.outputs or {})

    # -- write-ahead ---------------------------------------------------------

    def prepare(
        self,
        plan: ExecutionPlan,
        step: PlanStep | str,
        attempt: int,
        work_dir: str | Path,
        input_manifest: InputManifest | None = None,
        idempotency_key: str | None = None,
        request: Mapping[str, Any] | None = None,
        *,
        tool_call_id: str | None = None,
        profile_hash: str | None = None,
        config_hash: str | None = None,
        allow_superseded: bool = False,
    ) -> RunRecord:
        """Create (or return) the write-ahead record of one side effect.

        The plan revision must already be stored AND active; an old revision is
        refused unless allow_superseded=True marks an explicit replay (recovery
        of an already started side effect, never a fresh launch). The work dir
        is fixed here, before any launch. Repeating the call with the same
        idempotency key returns the existing row and never creates a second
        side effect; a key that belongs to another attempt/step/input shape is
        refused instead of silently returning that other run.

        request is stored verbatim as request_json. Callers must not put
        provider secrets there; redaction of provider payloads is Task 4.

        Raises:
            RunNotFound: The plan revision is not stored.
            RunConflict: The plan body drifted, the revision is superseded, or
                this attempt/key already exists with a different shape.

        """
        record, _created = self._prepare(
            plan,
            step,
            attempt,
            work_dir,
            input_manifest,
            idempotency_key,
            request,
            tool_call_id=tool_call_id,
            profile_hash=profile_hash,
            config_hash=config_hash,
            allow_superseded=allow_superseded,
        )
        return record

    def prepare_for_launch(
        self,
        plan: ExecutionPlan,
        step: PlanStep | str,
        attempt: int,
        work_dir: str | Path,
        input_manifest: InputManifest | None = None,
        idempotency_key: str | None = None,
        request: Mapping[str, Any] | None = None,
        *,
        tool_call_id: str | None = None,
        profile_hash: str | None = None,
        config_hash: str | None = None,
        allow_superseded: bool = False,
    ) -> tuple[RunRecord, bool]:
        """Create the write-ahead record and report whether this call created it.

        The boolean is the launch permission: True only for the caller that
        inserted the row. A caller that receives an existing row must not
        launch a second side effect for the same idempotency key (another
        process or executor already owns that attempt).
        """
        return self._prepare(
            plan,
            step,
            attempt,
            work_dir,
            input_manifest,
            idempotency_key,
            request,
            tool_call_id=tool_call_id,
            profile_hash=profile_hash,
            config_hash=config_hash,
            allow_superseded=allow_superseded,
        )

    def _prepare(
        self,
        plan: ExecutionPlan,
        step: PlanStep | str,
        attempt: int,
        work_dir: str | Path,
        input_manifest: InputManifest | None,
        idempotency_key: str | None,
        request: Mapping[str, Any] | None,
        *,
        tool_call_id: str | None,
        profile_hash: str | None,
        config_hash: str | None,
        allow_superseded: bool,
    ) -> tuple[RunRecord, bool]:
        plan.verify_integrity()
        step_obj = _resolve_step(plan, step)
        if attempt < 1:
            raise ValueError(f"attempt must be >= 1, got {attempt}")
        work = str(work_dir)
        if not work:
            raise ValueError("work_dir must not be empty")
        manifest = InputManifest.empty() if input_manifest is None else input_manifest
        if not isinstance(manifest, InputManifest):
            raise TypeError("input_manifest must be an InputManifest")
        key = idempotency_key or compute_idempotency_key(
            plan,
            step_obj,
            attempt,
            manifest,
            profile_hash=profile_hash,
            config_hash=config_hash,
        )
        body = canonical_json(plan.model_dump(mode="json"))
        manifest_json = canonical_json(
            [entry.model_dump(mode="json") for entry in manifest.entries]
        )

        with self._store.write_transaction() as conn:
            stored = conn.execute(
                "SELECT body_json FROM plans WHERE plan_id = ? AND revision = ?",
                (plan.plan_id, plan.revision),
            ).fetchone()
            if stored is None:
                raise RunNotFound(
                    f"plan {plan.plan_id} revision {plan.revision} is not stored;"
                    " a RunRecord cannot precede the plan"
                )
            if stored["body_json"] != body:
                raise RunConflict(
                    f"plan {plan.plan_id} revision {plan.revision} does not match the stored body"
                )
            session = conn.execute(
                "SELECT active_plan_id, active_plan_revision FROM sessions WHERE session_id = ?",
                (plan.session_id,),
            ).fetchone()
            if session is None:
                raise RunNotFound(f"unknown session: {plan.session_id}")
            if not allow_superseded and (
                session["active_plan_id"] != plan.plan_id
                or session["active_plan_revision"] != plan.revision
            ):
                raise RunConflict(
                    f"plan {plan.plan_id} revision {plan.revision} is not the active"
                    f" revision of session {plan.session_id}; pass allow_superseded"
                    " for an explicit replay of a superseded plan"
                )

            existing = conn.execute(
                "SELECT * FROM runs WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if existing is not None:
                if (
                    existing["session_id"] != plan.session_id
                    or existing["plan_id"] != plan.plan_id
                    or int(existing["revision"]) != plan.revision
                    or existing["step_id"] != step_obj.id
                    or int(existing["attempt"]) != attempt
                    or existing["inputs_hash"] != manifest.aggregate
                ):
                    raise RunConflict(
                        f"idempotency key {key} belongs to a different run shape;"
                        " a key cannot be reused across attempts, steps or inputs"
                    )
                return _row_to_record(existing), False

            collision = conn.execute(
                "SELECT run_id FROM runs WHERE plan_id = ? AND revision = ?"
                " AND step_id = ? AND attempt = ?",
                (plan.plan_id, plan.revision, step_obj.id, attempt),
            ).fetchone()
            if collision is not None:
                raise RunConflict(
                    f"attempt {attempt} of step {step_obj.id!r} already exists"
                    " with a different idempotency key"
                )

            run_id = "run-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
            now = _now()
            conn.execute(
                "INSERT INTO runs (run_id, session_id, plan_id, revision, step_id,"
                " attempt, tool_call_id, idempotency_key, owner_instance_id, boot_id,"
                " heartbeat_at, state, verification_state, request_json, result_json,"
                " work_dir, launch_lock, pid, exit_code, inputs_hash, input_manifest,"
                " outputs_json, output_hashes_frozen, started_at, finished_at,"
                " created_at, updated_at, error)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, NULL, ?, NULL,"
                " NULL, NULL, ?, ?, NULL, 0, NULL, NULL, ?, ?, NULL)",
                (
                    run_id,
                    plan.session_id,
                    plan.plan_id,
                    plan.revision,
                    step_obj.id,
                    attempt,
                    tool_call_id,
                    key,
                    self._owner_instance_id,
                    self._boot_id,
                    RunState.PRELAUNCH.value,
                    VerificationState.UNVERIFIED.value,
                    _dumps(request),
                    work,
                    manifest.aggregate,
                    manifest_json,
                    now,
                    now,
                ),
            )
            row = self._row(conn, run_id)
        return _row_to_record(row), True

    # -- ownership -----------------------------------------------------------

    def claim_owner(self, run_id: str, owner: str, boot_id: str) -> bool:
        """Claim an unowned open run (or refresh the same owner); False if foreign."""
        if not owner or not boot_id:
            raise ValueError("claim_owner needs a non-empty owner and boot id")
        states = sorted(state.value for state in OPEN_RUN_STATES)
        placeholders = ", ".join("?" for _ in states)
        now = _now()
        with self._store.write_transaction() as conn:
            cursor = conn.execute(
                "UPDATE runs SET owner_instance_id = ?, boot_id = ?,"
                " heartbeat_at = ?, updated_at = ?"
                f" WHERE run_id = ? AND state IN ({placeholders})"
                " AND (owner_instance_id IS NULL"
                "      OR (owner_instance_id = ? AND boot_id = ?))",
                (owner, boot_id, now, now, run_id, *states, owner, boot_id),
            )
            return cursor.rowcount > 0

    def heartbeat(self, run_id: str) -> bool:
        """Refresh the liveness timestamp of an owned prelaunch/running run."""
        owner, boot = self._require_owner()
        now = _now()
        with self._store.write_transaction() as conn:
            cursor = conn.execute(
                "UPDATE runs SET heartbeat_at = ?, updated_at = ?"
                " WHERE run_id = ? AND owner_instance_id = ? AND boot_id = ?"
                " AND state IN (?, ?)",
                (
                    now,
                    now,
                    run_id,
                    owner,
                    boot,
                    RunState.PRELAUNCH.value,
                    RunState.RUNNING.value,
                ),
            )
            return cursor.rowcount > 0

    def release_owner(self, run_id: str) -> bool:
        """Drop ownership of an OPEN run, letting another owner claim it.

        Terminal rows keep their owner for provenance: release is a no-op
        (False) there, never a rewrite of execution history.
        """
        owner, boot = self._require_owner()
        states = sorted(state.value for state in OPEN_RUN_STATES)
        placeholders = ", ".join("?" for _ in states)
        with self._store.write_transaction() as conn:
            cursor = conn.execute(
                "UPDATE runs SET owner_instance_id = NULL, boot_id = NULL, updated_at = ?"
                f" WHERE run_id = ? AND owner_instance_id = ? AND boot_id = ?"
                f" AND state IN ({placeholders})",
                (_now(), run_id, owner, boot, *states),
            )
            return cursor.rowcount > 0

    def adopt_stale_runs(
        self,
        session_id: str,
        new_owner: str,
        new_boot_id: str,
        *,
        stale_before: str | datetime | None = None,
    ) -> list[RunRecord]:
        """Transfer genuinely stale open runs to the new owner after lease claim.

        The caller must already hold the LIVE execution lease for the session;
        the ledger verifies owner, boot and expiry. A run is adoptable only when
        its boot_id differs AND its heartbeat is older than stale_before
        (default: now minus DEFAULT_STALE_AFTER_SECONDS). A fresh heartbeat
        means the old owner may still be alive, so adoption is refused instead
        of duplicating the side effect.

        new_boot_id must be a fresh per-process id (see new_boot_id()), so a
        restart on the same machine is recognizably a different boot. Every
        transfer appends a run_adopted event recording the previous owner.
        """
        if not new_owner or not new_boot_id:
            raise ValueError("adoption needs a non-empty owner and boot id")
        states = sorted(state.value for state in OPEN_RUN_STATES)
        placeholders = ", ".join("?" for _ in states)
        adopted: list[RunRecord] = []
        now_dt = datetime.now(UTC)
        now = now_dt.isoformat()
        cutoff = (
            _timezone_aware(stale_before, label="stale_before")
            if stale_before is not None
            else now_dt - timedelta(seconds=DEFAULT_STALE_AFTER_SECONDS)
        )
        with self._store.write_transaction() as conn:
            lease = conn.execute(
                "SELECT owner_instance_id, boot_id, expires_at FROM execution_leases"
                " WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if (
                lease is None
                or lease["owner_instance_id"] != new_owner
                or lease["boot_id"] != new_boot_id
                or _timezone_aware(lease["expires_at"], label="lease expires_at") <= now_dt
            ):
                raise RunOwnershipError(
                    f"adoption of session {session_id} requires the live execution"
                    f" lease held by {new_owner}/{new_boot_id}"
                )
            rows = conn.execute(
                "SELECT * FROM runs WHERE session_id = ?"
                f" AND state IN ({placeholders})"
                " AND (boot_id IS NULL OR boot_id != ?)"
                " ORDER BY created_at, run_id",
                (session_id, *states, new_boot_id),
            ).fetchall()
            for row in rows:
                heartbeat = (
                    None
                    if row["heartbeat_at"] is None
                    else _timezone_aware(row["heartbeat_at"], label="heartbeat_at")
                )
                if heartbeat is not None and heartbeat > cutoff:
                    raise RunOwnershipError(
                        f"run {row['run_id']} still has a fresh heartbeat"
                        f" ({row['heartbeat_at']}); refusing to adopt a possibly"
                        " live owner"
                    )
            for row in rows:
                conn.execute(
                    "UPDATE runs SET owner_instance_id = ?, boot_id = ?,"
                    " heartbeat_at = ?, updated_at = ? WHERE run_id = ?",
                    (new_owner, new_boot_id, now, now, row["run_id"]),
                )
                self._store.append_event(
                    session_id,
                    "run_adopted",
                    canonical_json(
                        {
                            "run_id": row["run_id"],
                            "plan_id": row["plan_id"],
                            "revision": int(row["revision"]),
                            "step_id": row["step_id"],
                            "attempt": int(row["attempt"]),
                            "previous_owner": row["owner_instance_id"],
                            "previous_boot_id": row["boot_id"],
                            "new_owner": new_owner,
                            "new_boot_id": new_boot_id,
                        }
                    ),
                )
                updated = self._row(conn, row["run_id"])
                adopted.append(_row_to_record(updated))
        return adopted

    # -- execution transitions ----------------------------------------------

    def mark_launch_lock(self, run_id: str, lock_path: str) -> RunRecord:
        """Record the O_EXCL launch lock path before Popen (owner only)."""
        if not lock_path:
            raise ValueError("launch lock path must not be empty")
        owner, boot = self._require_owner()
        with self._store.write_transaction() as conn:
            row = self._owned_row(conn, run_id, owner, boot)
            self._assert_not_terminal(row, run_id)
            state = RunState(row["state"])
            if state is not RunState.PRELAUNCH:
                raise RunStateError(
                    f"run {run_id} is already {state.value}; the launch lock is prelaunch-only"
                )
            if row["launch_lock"] not in (None, lock_path):
                raise RunStateError(f"run {run_id} already has a different launch lock")
            now = _now()
            conn.execute(
                "UPDATE runs SET launch_lock = ?, heartbeat_at = ?, updated_at = ?"
                " WHERE run_id = ?",
                (lock_path, now, now, run_id),
            )
            return _row_to_record(self._row(conn, run_id))

    def mark_running(self, run_id: str, pid: int) -> RunRecord:
        """Move a prelaunch run to running and record the process pid (owner only)."""
        if pid <= 0:
            raise ValueError(f"pid must be positive, got {pid}")
        owner, boot = self._require_owner()
        with self._store.write_transaction() as conn:
            row = self._owned_row(conn, run_id, owner, boot)
            self._assert_not_terminal(row, run_id)
            state = RunState(row["state"])
            if state is not RunState.PRELAUNCH:
                raise RunStateError(f"run {run_id} is already {state.value}")
            now = _now()
            conn.execute(
                "UPDATE runs SET state = ?, pid = ?, started_at = COALESCE(started_at, ?),"
                " heartbeat_at = ?, updated_at = ? WHERE run_id = ?",
                (RunState.RUNNING.value, pid, now, now, now, run_id),
            )
            return _row_to_record(self._row(conn, run_id))

    def freeze_outputs(self, run_id: str, hashes: Mapping[str, Any]) -> RunRecord:
        """Freeze the verified output hashes once; readers never re-hash (owner only)."""
        if not isinstance(hashes, Mapping):
            raise TypeError("output hashes must be a mapping")
        payload = canonical_json(dict(hashes))
        owner, boot = self._require_owner()
        with self._store.write_transaction() as conn:
            row = self._owned_row(conn, run_id, owner, boot)
            self._assert_not_terminal(row, run_id)
            if row["output_hashes_frozen"]:
                raise RunStateError(f"output hashes of run {run_id} are already frozen")
            state = RunState(row["state"])
            if state is not RunState.RUNNING:
                raise RunStateError(
                    f"output hashes can only be frozen while running, not {state.value}"
                )
            now = _now()
            conn.execute(
                "UPDATE runs SET outputs_json = ?, output_hashes_frozen = 1,"
                " heartbeat_at = ?, updated_at = ? WHERE run_id = ?",
                (payload, now, now, run_id),
            )
            return _row_to_record(self._row(conn, run_id))

    def mark_verification(
        self,
        run_id: str,
        state: VerificationState | str,
        *,
        actor: str | None = None,
    ) -> RunRecord:
        """Set verification; invalidating a terminal run is allowed and audited.

        Verified -> invalid is the fail-closed path when outputs disappeared or
        changed; it requires an actor, who is written to both the audit trail
        and the session event. Invalid is final and can never be resurrected.
        Verified may not be set on an interrupted run: that outcome needs human
        reconciliation first.

        INVALID is the operator/recovery path: it deliberately has no owner
        check, because a run whose outputs vanished must be invalidated no
        matter which live owner wrote it. The actor is attribution for the
        audit trail, not an authentication check.
        """
        target = VerificationState(state)
        if target is VerificationState.INVALID and (not actor or not actor.strip()):
            raise ValueError("mark_verification(invalid) needs a non-empty actor")
        with self._store.write_transaction() as conn:
            row = self._row(conn, run_id)
            current = VerificationState(row["verification_state"])
            if target is VerificationState.UNVERIFIED:
                raise RunStateError(f"run {run_id} cannot return to unverified")
            if target is VerificationState.INVALID:
                if current is VerificationState.INVALID:
                    return _row_to_record(row)
                now = _now()
                conn.execute(
                    "UPDATE runs SET verification_state = ?, updated_at = ? WHERE run_id = ?",
                    (VerificationState.INVALID.value, now, run_id),
                )
                detail = canonical_json(
                    {
                        "run_id": run_id,
                        "plan_id": row["plan_id"],
                        "revision": int(row["revision"]),
                        "step_id": row["step_id"],
                        "attempt": int(row["attempt"]),
                        "previous_verification": current.value,
                        "actor": actor,
                    }
                )
                # Through the store, so the row joins the HMAC chain of the
                # audit journal (a raw insert would leave it unsealed). The
                # guard above already refused an empty actor for this path.
                self._store.add_audit(
                    cast(str, actor), "verification_invalidated", row["session_id"], detail
                )
                self._store.append_event(row["session_id"], "run_verification_invalidated", detail)
                return _row_to_record(self._row(conn, run_id))

            if current is VerificationState.INVALID:
                raise RunStateError(f"invalid verification of run {run_id} cannot be resurrected")
            run_state = RunState(row["state"])
            if run_state is RunState.INTERRUPTED:
                raise RunStateError(
                    f"interrupted run {run_id} cannot be marked verified;"
                    " reconcile the interrupted outcome first"
                )
            owner, boot = self._require_owner()
            if (row["owner_instance_id"], row["boot_id"]) != (owner, boot):
                raise RunOwnershipError(
                    f"run {run_id} is owned by"
                    f" {row['owner_instance_id']}/{row['boot_id']}, not {owner}/{boot}"
                )
            if current is VerificationState.VERIFIED:
                return _row_to_record(row)
            run_state = RunState(row["state"])
            if run_state in TERMINAL_RUN_STATES:
                raise RunStateError(
                    f"run {run_id} is terminal ({run_state.value}) and cannot be verified now"
                )
            now = _now()
            conn.execute(
                "UPDATE runs SET verification_state = ?, updated_at = ? WHERE run_id = ?",
                (VerificationState.VERIFIED.value, now, run_id),
            )
            return _row_to_record(self._row(conn, run_id))

    def finish(
        self,
        run_id: str,
        state: RunState | str,
        result: Mapping[str, Any] | None = None,
        exit_code: int | None = None,
    ) -> RunRecord:
        """Write a terminal execution state (owner only); terminal states are final.

        Succeeded requires frozen, verified outputs and exit code 0. An unknown
        exit code may only become verified_without_exit_code and then needs an
        explicit human accept_without_exit_code.
        """
        target = RunState(state)
        if target in (RunState.PRELAUNCH, RunState.RUNNING):
            raise RunStateError(f"run {run_id} cannot be finished as {target.value}")
        if target is RunState.ACCEPTED_WITHOUT_EXIT_CODE:
            raise RunStateError(
                f"run {run_id}: accepted_without_exit_code is reached only through"
                " accept_without_exit_code(actor) after verified_without_exit_code"
            )
        owner, boot = self._require_owner()
        with self._store.write_transaction() as conn:
            row = self._owned_row(conn, run_id, owner, boot)
            self._assert_not_terminal(row, run_id)
            if target is RunState.SUCCEEDED:
                if row["verification_state"] != VerificationState.VERIFIED.value:
                    raise RunStateError(
                        f"run {run_id} cannot succeed: its outputs were not verified"
                    )
                if not row["output_hashes_frozen"]:
                    raise RunStateError(
                        f"run {run_id} cannot succeed: output hashes are not frozen"
                    )
                if exit_code != 0:
                    raise RunStateError(f"run {run_id} cannot succeed without exit_code 0")
            if target is RunState.VERIFIED_WITHOUT_EXIT_CODE:
                if row["verification_state"] != VerificationState.VERIFIED.value:
                    raise RunStateError(
                        f"run {run_id} cannot be verified without an exit code:"
                        " its outputs were not verified"
                    )
                if not row["output_hashes_frozen"]:
                    raise RunStateError(
                        f"run {run_id} cannot be verified without an exit code:"
                        " output hashes are not frozen"
                    )
                if exit_code is not None:
                    raise RunStateError(f"run {run_id} has a known exit code; use succeeded/failed")
            now = _now()
            conn.execute(
                "UPDATE runs SET state = ?, result_json = ?, exit_code = ?,"
                " finished_at = ?, heartbeat_at = ?, updated_at = ? WHERE run_id = ?",
                (target.value, _dumps(result), exit_code, now, now, now, run_id),
            )
            return _row_to_record(self._row(conn, run_id))

    def accept_without_exit_code(self, run_id: str, actor: str) -> RunRecord:
        """Accept a verified_without_exit_code run as terminal, with an actor.

        This is the only terminal transition for an unknown exit code. The
        execution history (result, exit code NULL) is preserved; the acceptance
        is written to both the audit trail and the session events.
        """
        if not actor or not actor.strip():
            raise ValueError("accept_without_exit_code needs a non-empty actor")
        with self._store.write_transaction() as conn:
            row = self._row(conn, run_id)
            self._assert_not_terminal(row, run_id)
            state = RunState(row["state"])
            if state is not RunState.VERIFIED_WITHOUT_EXIT_CODE:
                raise RunStateError(
                    f"run {run_id} is {state.value}; accept_without_exit_code requires"
                    " verified_without_exit_code"
                )
            if row["verification_state"] != VerificationState.VERIFIED.value:
                raise RunStateError(
                    f"run {run_id} outputs are not verified; they cannot be accepted"
                )
            now = _now()
            conn.execute(
                "UPDATE runs SET state = ?, finished_at = ?, updated_at = ? WHERE run_id = ?",
                (RunState.ACCEPTED_WITHOUT_EXIT_CODE.value, now, now, run_id),
            )
            detail = canonical_json(
                {
                    "run_id": run_id,
                    "plan_id": row["plan_id"],
                    "revision": int(row["revision"]),
                    "step_id": row["step_id"],
                    "attempt": int(row["attempt"]),
                    "actor": actor,
                    "exit_code": None,
                }
            )
            # Through the store, so the row joins the HMAC chain of the audit
            # journal (a raw insert would leave it unsealed).
            self._store.add_audit(actor, "accept_without_exit_code", row["session_id"], detail)
            self._store.append_event(row["session_id"], "run_accepted_without_exit_code", detail)
            return _row_to_record(self._row(conn, run_id))

    def cancel(self, run_id: str, actor: str) -> RunRecord:
        """Explicit operator cancel of ANY open run, including a foreign live one.

        This is the second intentional exception to the owner-only rule (the
        first is accept_without_exit_code): an operator must be able to stop a
        process started before a restart. Only the durable record is written
        here; killing the process group and clearing the launch lock stays in
        the Task 8 cancellation path. The actor is recorded in the audit trail
        and in a run_cancelled session event. Terminal runs cannot be cancelled.
        """
        if not actor or not actor.strip():
            raise ValueError("cancel needs a non-empty actor")
        with self._store.write_transaction() as conn:
            row = self._row(conn, run_id)
            self._assert_not_terminal(row, run_id)
            previous = RunState(row["state"])
            now = _now()
            conn.execute(
                "UPDATE runs SET state = ?, finished_at = ?, updated_at = ? WHERE run_id = ?",
                (RunState.CANCELLED.value, now, now, run_id),
            )
            detail = canonical_json(
                {
                    "run_id": run_id,
                    "plan_id": row["plan_id"],
                    "revision": int(row["revision"]),
                    "step_id": row["step_id"],
                    "attempt": int(row["attempt"]),
                    "previous_state": previous.value,
                    "actor": actor,
                }
            )
            # Through the store, so the row joins the HMAC chain of the audit
            # journal (a raw insert would leave it unsealed).
            self._store.add_audit(actor, "cancel_run", row["session_id"], detail)
            self._store.append_event(row["session_id"], "run_cancelled", detail)
            return _row_to_record(self._row(conn, run_id))

    # -- internals -----------------------------------------------------------

    def _require_owner(self) -> tuple[str, str]:
        if self._owner_instance_id is None or self._boot_id is None:
            raise RunOwnershipError(
                "this RunLedger has no owner identity; claim the run before transitioning"
            )
        return self._owner_instance_id, self._boot_id

    @staticmethod
    def _row(conn: sqlite3.Connection, run_id: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise RunNotFound(f"unknown run: {run_id}")
        return row

    def _owned_row(
        self, conn: sqlite3.Connection, run_id: str, owner: str, boot: str
    ) -> sqlite3.Row:
        row = self._row(conn, run_id)
        if (row["owner_instance_id"], row["boot_id"]) != (owner, boot):
            raise RunOwnershipError(
                f"run {run_id} is owned by"
                f" {row['owner_instance_id']}/{row['boot_id']}, not {owner}/{boot}"
            )
        return row

    @staticmethod
    def _assert_not_terminal(row: sqlite3.Row, run_id: str) -> None:
        state = RunState(row["state"])
        if state in TERMINAL_RUN_STATES:
            raise RunStateError(
                f"run {run_id} is terminal ({state.value}); execution history is immutable"
            )
