# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
"""Reclaim the intermediate files a finished run no longer needs.

A completed Nextflow run leaves its work directory behind, and that is where a
deployment disk goes: the evidence a session keeps -- the frozen output hashes,
the report, the RO-Crate, the corpus, the notebooks and the transcript -- lives
elsewhere and is never touched here.

Pruning is durable and honest. Every pruned run is recorded in the session
workdir_pruned fact, and the lineage projection reports a pruned run as its
recorded outcome instead of invalidating a success whose bytes were archived on
purpose. A run that is still open, a session that is not terminal, a path
outside the Nextflow work root and a symlinked directory are never pruned.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from loom.core.config import LoomConfig
from loom.execution.ledger import RunLedger
from loom.execution.models import OPEN_RUN_STATES
from loom.execution.service import WORKDIR_PRUNED_FACT
from loom.store import SessionStore

__all__ = [
    "DEFAULT_DAYS",
    "ENVS_DIRNAME",
    "EnvGcItem",
    "GcItem",
    "apply",
    "apply_envs",
    "build_env_plan",
    "build_plan",
    "env_root",
    "pruned_run_ids",
]

logger = logging.getLogger(__name__)

#: Runs younger than this are left alone: a session resumed tomorrow may still
#: need its intermediates, and a week is long enough for that.
DEFAULT_DAYS = 7

#: Session statuses whose runs are finished for good.
TERMINAL_STATUSES = ("done", "failed", "cancelled", "refused")

#: Sub-directory of the artifact root that holds the agent's dynamic environments.
ENVS_DIRNAME = "envs"


def pruned_run_ids(store: SessionStore, session_id: str) -> frozenset[str]:
    """Runs of one session already archived by an earlier sweep."""
    stored = store.get_fact(session_id, WORKDIR_PRUNED_FACT) or {}
    run_ids = stored.get("run_ids") if isinstance(stored, dict) else None
    if not isinstance(run_ids, list):
        return frozenset()
    return frozenset(str(item) for item in run_ids if item)


@dataclass(frozen=True)
class GcItem:
    """One finished run work directory, and whether it may be reclaimed."""

    session_id: str
    status: str
    run_id: str
    work_dir: str
    size_bytes: int
    protected: bool
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "status": self.status,
            "run_id": self.run_id,
            "work_dir": self.work_dir,
            "size_bytes": self.size_bytes,
            "protected": self.protected,
            "reason": self.reason,
        }


def _now() -> datetime:
    return datetime.now(UTC)


def _parse(value: object) -> datetime | None:
    """One stored ISO timestamp as an aware datetime, or None when unusable."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def _is_under(root: Path, path: Path) -> bool:
    """Whether path is root or lives inside it."""
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _has_symlink_component(root: Path, path: Path) -> bool:
    """Whether any component between root and path is a symlink.

    A symlinked directory below the work root can point anywhere; rmtree would
    then delete its target (another session, or the shared runs directory).
    """
    relative = path.relative_to(root)
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _dir_size(path: Path) -> int:
    """Bytes of the real files under path; symlinks are not this run bytes."""
    total = 0
    for item in path.rglob("*"):
        if item.is_symlink():
            continue
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                continue
    return total


def _item(session_id: str, status: str, record: Any, root: Path) -> GcItem | None:
    """One RunRecord as a candidate, or None when there is nothing to reclaim."""
    raw = str(getattr(record, "work_dir", "") or "")
    run_id = str(getattr(record, "run_id", "") or "")
    if not raw or not run_id:
        return None
    base = {
        "session_id": session_id,
        "status": status,
        "run_id": run_id,
        "work_dir": raw,
    }
    if getattr(record, "state", None) in OPEN_RUN_STATES:
        return GcItem(**base, size_bytes=0, protected=True, reason="open_run")
    # Lexical first: resolving a symlink before checking it would hide the
    # symlink behind whatever it points at, and a link out of the root must be
    # reported as such, never followed.
    lexical = Path(os.path.normpath(str(Path(raw).expanduser().absolute())))
    if lexical == root or not _is_under(root, lexical):
        return GcItem(**base, size_bytes=0, protected=True, reason="outside_work_root")
    if _has_symlink_component(root, lexical):
        return GcItem(**base, size_bytes=0, protected=True, reason="symlink")
    if not lexical.is_dir():
        return None
    if not _is_under(root, lexical.resolve(strict=False)):
        return GcItem(**base, size_bytes=0, protected=True, reason="symlink")
    return GcItem(**base, size_bytes=_dir_size(lexical), protected=False)


def build_plan(
    store: SessionStore,
    config: LoomConfig,
    *,
    older_than_days: int = DEFAULT_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Describe what a sweep would delete now; nothing is deleted.

    Args:
        store: Durable session store.
        config: Application config (Nextflow work dir root).
        older_than_days: Only finished sessions older than this are candidates.
        now: Evaluation moment; defaults to the current UTC time (tests pin it).

    Returns:
        The manifest: per-run items, protected reasons, reclaimable and
        protected byte totals. A session whose timestamp cannot be read is
        skipped (it is not proven old enough).
    """
    if older_than_days < 1:
        raise ValueError("the sweep window must be at least one day")
    moment = now or _now()
    cutoff = moment - timedelta(days=older_than_days)
    root = Path(config.nextflow.work_dir).expanduser().resolve(strict=False)
    ledger = RunLedger(store)
    items: list[GcItem] = []
    seen: set[str] = set()
    for status in TERMINAL_STATUSES:
        for session in store.list_sessions(status=status):
            session_id = str(session["session_id"])
            if session_id in seen:
                continue
            seen.add(session_id)
            updated = _parse(session.get("updated_at"))
            if updated is None or updated > cutoff:
                continue
            for record in ledger.runs_for_session(session_id):
                item = _item(session_id, status, record, root)
                if item is not None:
                    items.append(item)
    reclaimable = sum(item.size_bytes for item in items if not item.protected)
    protected_bytes = sum(item.size_bytes for item in items if item.protected)
    return {
        "dry_run": True,
        "older_than_days": older_than_days,
        "cutoff": cutoff.isoformat(),
        "work_dir_root": str(root),
        "items": [item.as_dict() for item in items],
        "total": len(items),
        "protected": sum(1 for item in items if item.protected),
        "reclaimable_bytes": reclaimable,
        "protected_bytes": protected_bytes,
    }


def apply(
    store: SessionStore,
    config: LoomConfig,
    *,
    older_than_days: int = DEFAULT_DAYS,
    confirm: bool = False,
    actor: str = "loom-gc",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Delete the work dirs of the plan, or return it when not confirmed.

    Args:
        store: Durable session store.
        config: Application config.
        older_than_days: Sweep window.
        confirm: Must be true for an actual deletion.
        actor: Who applied the sweep (audit attribution).
        now: Evaluation moment (tests pin it).

    Returns:
        The manifest plus deleted run ids and failed items. A failed deletion
        is reported and does not abort the remaining sweep.
    """
    plan = build_plan(store, config, older_than_days=older_than_days, now=now)
    if not confirm:
        plan["deleted"] = []
        plan["failed"] = []
        return plan
    deleted: list[str] = []
    failed: list[dict[str, str]] = []
    pruned: dict[str, list[str]] = {}
    for item in plan["items"]:
        if item["protected"]:
            continue
        try:
            shutil.rmtree(item["work_dir"])
        except OSError as exc:
            failed.append({"run_id": item["run_id"], "error": str(exc)})
            continue
        deleted.append(item["run_id"])
        pruned.setdefault(item["session_id"], []).append(item["run_id"])
    for session_id, run_ids in pruned.items():
        merged = sorted(pruned_run_ids(store, session_id) | set(run_ids))
        store.set_fact(session_id, WORKDIR_PRUNED_FACT, {"run_ids": merged})
        store.add_audit(actor, "gc.prune", session_id, f"runs={len(run_ids)}")
    plan["dry_run"] = False
    plan["deleted"] = deleted
    plan["failed"] = failed
    return plan


# ---------------------------------------------------------------------------
# Dynamic environments: <artifact_root>/envs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EnvGcItem:
    """One environment directory and whether a sweep may remove it."""

    name: str
    path: str
    size_bytes: int
    protected: bool
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "size_bytes": self.size_bytes,
            "protected": self.protected,
            "reason": self.reason,
        }


def env_root(config: LoomConfig) -> Path:
    """The directory the agent's dynamic environments live in."""
    return Path(config.artifact_root).expanduser() / ENVS_DIRNAME


def _environment_references(store: SessionStore) -> tuple[set[str], set[Path]]:
    """Names and resolved paths of every environment a session fact names.

    The fact is one flat str->str mapping per session; each environment is one
    JSON value under the key "env:<name>". The recorded path is read as well,
    so an environment renamed on disk is still protected.
    """
    names: set[str] = set()
    paths: set[Path] = set()
    for session in store.list_sessions():
        stored = store.get_fact(str(session["session_id"]), "environment")
        if not isinstance(stored, Mapping):
            continue
        for key, value in stored.items():
            text = str(key)
            if text.startswith("env:"):
                names.add(text[len("env:") :])
            if not isinstance(value, str):
                continue
            try:
                payload = json.loads(value)
            except json.JSONDecodeError:
                continue
            raw = payload.get("path") if isinstance(payload, Mapping) else None
            if isinstance(raw, str) and raw.strip():
                paths.add(Path(raw).expanduser().resolve(strict=False))
    return names, paths


def _env_item(
    entry: Path,
    *,
    names: set[str],
    paths: set[Path],
    cutoff: datetime,
) -> EnvGcItem | None:
    """One directory under the environment root, or None when it is not one.

    A symlink is reported as protected and never followed: removing the link's
    target would delete a directory outside the root. An environment that is
    referenced by any session, or younger than the cutoff, is protected too.
    """
    base = {"name": entry.name, "path": str(entry)}
    if entry.is_symlink():
        return EnvGcItem(**base, size_bytes=0, protected=True, reason="symlink")
    if not entry.is_dir():
        return None
    try:
        resolved = entry.resolve(strict=False)
    except (OSError, RuntimeError):
        return EnvGcItem(**base, size_bytes=0, protected=True, reason="unresolvable")
    if entry.name in names or resolved in paths:
        return EnvGcItem(**base, size_bytes=0, protected=True, reason="referenced")
    try:
        modified = datetime.fromtimestamp(entry.stat().st_mtime, UTC)
    except OSError:
        return None
    if modified > cutoff:
        return EnvGcItem(**base, size_bytes=0, protected=True, reason="recent")
    return EnvGcItem(**base, size_bytes=_dir_size(entry), protected=False)


def build_env_plan(
    store: SessionStore,
    config: LoomConfig,
    *,
    older_than_days: int = DEFAULT_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Describe the unused dynamic environments a sweep would delete.

    An environment is a candidate only when no session fact names it and its
    directory was not modified for the sweep window. Nothing is deleted here.

    Args:
        store: Durable session store (the environment facts live there).
        config: Application config (artifact root).
        older_than_days: Only environments older than this are candidates.
        now: Evaluation moment; defaults to the current UTC time (tests pin it).

    Returns:
        The manifest: per-environment items, protected reasons, reclaimable and
        protected byte totals.
    """
    if older_than_days < 1:
        raise ValueError("the sweep window must be at least one day")
    moment = now or _now()
    cutoff = moment - timedelta(days=older_than_days)
    root = env_root(config)
    names, paths = _environment_references(store)
    items: list[EnvGcItem] = []
    if root.is_dir():
        for entry in sorted(root.iterdir()):
            if entry.name.startswith("."):
                continue
            item = _env_item(entry, names=names, paths=paths, cutoff=cutoff)
            if item is not None:
                items.append(item)
    reclaimable = sum(item.size_bytes for item in items if not item.protected)
    protected_bytes = sum(item.size_bytes for item in items if item.protected)
    return {
        "dry_run": True,
        "older_than_days": older_than_days,
        "cutoff": cutoff.isoformat(),
        "env_root": str(root),
        "items": [item.as_dict() for item in items],
        "total": len(items),
        "protected": sum(1 for item in items if item.protected),
        "reclaimable_bytes": reclaimable,
        "protected_bytes": protected_bytes,
    }


def apply_envs(
    store: SessionStore,
    config: LoomConfig,
    *,
    older_than_days: int = DEFAULT_DAYS,
    confirm: bool = False,
    actor: str = "loom-gc",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Delete the unused environments of the plan, or return it when not confirmed.

    Args:
        store: Durable session store.
        config: Application config.
        older_than_days: Sweep window.
        confirm: Must be true for an actual deletion.
        actor: Who applied the sweep (audit attribution).
        now: Evaluation moment (tests pin it).

    Returns:
        The manifest plus deleted environment names and failed items. A failed
        deletion is reported and does not abort the remaining sweep.
    """
    plan = build_env_plan(store, config, older_than_days=older_than_days, now=now)
    if not confirm:
        plan["deleted"] = []
        plan["failed"] = []
        return plan
    root = env_root(config).resolve(strict=False)
    deleted: list[str] = []
    failed: list[dict[str, str]] = []
    for item in plan["items"]:
        if item["protected"]:
            continue
        entry = Path(item["path"])
        # The plan refused a symlink; a directory swapped for a link since is
        # refused again here. rmtree never follows the link itself.
        if entry.is_symlink():
            failed.append({"name": item["name"], "error": "the entry is now a symlink"})
            continue
        try:
            if not _is_under(root, entry.resolve(strict=False)):
                raise ValueError("the environment is outside the environment root")
            shutil.rmtree(entry)
        except (OSError, RuntimeError, ValueError) as exc:
            failed.append({"name": item["name"], "error": str(exc)})
            continue
        deleted.append(item["name"])
    if deleted:
        store.add_audit(actor, "gc.envs", "cli", f"deleted={len(deleted)}")
    plan["dry_run"] = False
    plan["deleted"] = deleted
    plan["failed"] = failed
    return plan
