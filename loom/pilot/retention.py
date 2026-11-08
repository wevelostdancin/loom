"""Retention: a dry-run-first manifest, then an explicit sweep.

The first incident that kills trust is a run whose results vanished because a
policy deleted them. This module therefore never deletes while building a
manifest: it lists candidates, their on-disk size and why each one is
protected. Deletion requires confirm=True and skips every protected run.
"""

from __future__ import annotations

import logging
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

from loom.core.config import LoomConfig
from loom.server.store import SessionStore

logger = logging.getLogger(__name__)

__all__ = ["build_manifest", "sweep"]


def _now() -> datetime:
    return datetime.now(UTC)


def _inside(root: Path, *parts: str) -> Path:
    """A path under the artifact root, or ValueError when it escapes it.

    A symlinked directory that points outside the root must never be
    followed by a recursive delete.
    """
    candidate = root.joinpath(*parts)
    resolved = candidate.resolve(strict=False)
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"path escapes the artifact root: {'/'.join(parts)}") from exc
    # A symlink below the root passes the escape check when it points INSIDE
    # the root, and rmtree would then delete its target (another session, or
    # the shared runs/ directory). Refuse any symlinked component: a deletion
    # only ever touches real directories of this session.
    for index in range(1, len(parts) + 1):
        if root.joinpath(*parts[:index]).is_symlink():
            raise ValueError(f"path component is a symlink: {'/'.join(parts[:index])}")
    return candidate


def _session_dirs(config: LoomConfig, session_id: str) -> tuple[Path, ...]:
    """Every directory one session owns, not just its run artifacts.

    The sweep used to reclaim artifact_root/runs/<session> only, while the
    agent workspace (artifact_root/<session>/workspace with plots and spilled
    tool output) and the sandbox workspace (artifact_root/sandbox/<session>)
    kept growing for the life of the installation.
    """
    # The id names one directory under the root. A reserved or dotted id
    # ("runs", "sandbox", ".", "" or anything with a separator) would point at
    # a shared directory or at the root itself.
    if (
        not session_id
        or session_id in {".", "..", "runs", "sandbox", "cache"}
        or "/" in session_id
        or "\\" in session_id
    ):
        raise ValueError(f"unsafe session id for retention: {session_id!r}")
    root = Path(config.artifact_root).resolve(strict=False)
    return (
        _inside(root, "runs", session_id),
        _inside(root, session_id),
        _inside(root, "sandbox", session_id),
    )


def _dir_size(path: Path) -> int:
    if not path.is_dir():
        return 0
    total = 0
    for item in path.rglob("*"):
        # A symlinked file is not this session's byte: counting it would report
        # another directory's size as reclaimable.
        if item.is_symlink():
            continue
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                continue
    return total


def _cutoff(days: int) -> str:
    return (_now() - timedelta(days=days)).isoformat()


def build_manifest(
    store: SessionStore, config: LoomConfig, *, older_than_days: int | None = None
) -> dict:
    """Describe what retention would delete now.

    Args:
        store: Durable session store.
        config: Application config (artifact root, default retention window).
        older_than_days: Override for the policy window.

    Returns:
        A manifest with the cutoff, per-run items, protected reasons and the
        reclaimable byte total. Nothing is deleted.
    """
    days = int(older_than_days if older_than_days is not None else config.retention_days)
    if days < 1:
        raise ValueError("retention window must be at least one day")
    rows = store.list_retention_candidates(before_iso=_cutoff(days), now_iso=_now().isoformat())
    items: list[dict] = []
    reclaimable = 0
    protected_bytes = 0
    for row in rows:
        reasons: list[str] = []
        if int(row.get("legal_hold") or 0):
            reasons.append("legal_hold")
        if int(row.get("active_shares") or 0) > 0:
            reasons.append("active_share_link")
        # A session the store would refuse to delete is not reclaimable: say so
        # in the dry run instead of discovering it mid-purge.
        reasons.extend(store.deletion_blockers(str(row["session_id"])))
        try:
            directories = _session_dirs(config, str(row["session_id"]))
        except ValueError:
            # A symlinked directory that escapes the artifact root is never
            # deleted automatically.
            size = 0
            reasons.append("unsafe_path")
        else:
            size = sum(_dir_size(directory) for directory in directories)
        protected = bool(reasons)
        if protected:
            protected_bytes += size
        else:
            reclaimable += size
        items.append(
            {
                "session_id": row["session_id"],
                "status": row["status"],
                "mode": row.get("mode"),
                "updated_at": row.get("updated_at"),
                "size_bytes": size,
                "protected": protected,
                "reasons": reasons,
            }
        )
    return {
        "dry_run": True,
        "older_than_days": days,
        "cutoff": _cutoff(days),
        "items": items,
        "total": len(items),
        "protected": sum(1 for item in items if item["protected"]),
        "reclaimable_bytes": reclaimable,
        "protected_bytes": protected_bytes,
    }


def sweep(
    store: SessionStore,
    config: LoomConfig,
    *,
    actor: str,
    older_than_days: int | None = None,
    confirm: bool = False,
    dry_run: bool = True,
) -> dict:
    """Delete unprotected candidates, or return the manifest when not confirmed.

    Args:
        store: Durable session store.
        config: Application config.
        actor: Who is applying the policy (audit attribution).
        older_than_days: Override for the policy window.
        confirm: Must be true for an actual deletion.
        dry_run: True (default) only builds the manifest.

    Returns:
        The manifest plus deleted / failed session ids. A session the store
        refuses to delete (open RunRecord or a live execution lease) is
        recorded under failed before any artifact is removed, and does not
        abort the remaining purge.
    """
    manifest = build_manifest(store, config, older_than_days=older_than_days)
    if dry_run or not confirm:
        manifest["dry_run"] = True
        manifest["deleted"] = []
        manifest["failed"] = []
        return manifest

    deleted: list[str] = []
    failed: list[dict] = []
    for item in manifest["items"]:
        if item["protected"]:
            continue
        session_id = str(item["session_id"])
        try:
            # The store decides before any byte is removed: a refusal (open run
            # or live lease) must never cost the results it refused to delete.
            store.delete_session(session_id)
        except ValueError as exc:
            failed.append({"session_id": session_id, "error": str(exc)})
            continue
        # The row is gone: record it before touching disk. A later rmtree failure
        # must not erase the only durable trace that the session existed, and an
        # audit that cannot be written must not abort the remaining purge.
        try:
            store.add_audit(
                actor,
                "retention.delete",
                session_id,
                f"size_bytes={item['size_bytes']} older_than_days={manifest['older_than_days']}",
            )
        except Exception:
            logger.exception("retention: audit record failed for %s", session_id)
        leftovers: list[str] = []
        try:
            directories = _session_dirs(config, session_id)
        except ValueError as exc:
            directories = ()
            leftovers.append(str(exc))
        # Each directory is attempted on its own: one failure must not leave the
        # other two behind silently.
        for path in directories:
            if not path.is_dir():
                continue
            try:
                shutil.rmtree(path)
            except OSError as exc:
                leftovers.append(f"{path}: {exc}")
        if leftovers:
            # The row is gone; leftover bytes are reported and attributed,
            # never a silent pass (the session is not listed again either).
            failed.append(
                {
                    "session_id": session_id,
                    "error": "session row deleted, artifacts remain: " + "; ".join(leftovers),
                }
            )
            try:
                store.add_audit(
                    actor,
                    "retention.artifacts_left",
                    session_id,
                    f"artifacts remain after row deletion: {'; '.join(leftovers)}",
                )
            except Exception:
                logger.exception("retention: audit record failed for %s", session_id)
            continue
        deleted.append(session_id)
    manifest["dry_run"] = False
    manifest["deleted"] = deleted
    manifest["failed"] = failed
    manifest["reclaimable_bytes"] = sum(
        int(item["size_bytes"]) for item in manifest["items"] if item["session_id"] in deleted
    )
    return manifest
