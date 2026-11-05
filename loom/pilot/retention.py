"""Retention: a dry-run-first manifest, then an explicit sweep.

The first incident that kills trust is a run whose results vanished because a
policy deleted them. This module therefore never deletes while building a
manifest: it lists candidates, their on-disk size and why each one is
protected. Deletion requires confirm=True and skips every protected run.
"""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

from loom.core.config import LoomConfig
from loom.server.store import SessionStore

__all__ = ["build_manifest", "sweep"]


def _now() -> datetime:
    return datetime.now(UTC)


def _session_dir(config: LoomConfig, session_id: str) -> Path:
    root = Path(config.artifact_root).resolve(strict=False)
    candidate = (root / "runs" / session_id).resolve(strict=False)
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"session artifact path escapes the artifact root: {session_id}") from exc
    return candidate


def _dir_size(path: Path) -> int:
    if not path.is_dir():
        return 0
    total = 0
    for item in path.rglob("*"):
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
            size = _dir_size(_session_dir(config, str(row["session_id"])))
        except ValueError:
            # A symlinked run directory that escapes the artifact root is
            # never deleted automatically.
            size = 0
            reasons.append("unsafe_path")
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
        # must not erase the only durable trace that the session existed.
        store.add_audit(
            actor,
            "retention.delete",
            session_id,
            f"size_bytes={item['size_bytes']} older_than_days={manifest['older_than_days']}",
        )
        try:
            path = _session_dir(config, session_id)
            if path.is_dir():
                shutil.rmtree(path)
        except (OSError, ValueError) as exc:
            # The row is gone; leftover bytes are reported and attributed,
            # never a silent pass (the session is not listed again either).
            failed.append(
                {
                    "session_id": session_id,
                    "error": f"session row deleted, artifacts remain: {exc}",
                }
            )
            store.add_audit(
                actor,
                "retention.artifacts_left",
                session_id,
                f"artifacts remain after row deletion: {exc}",
            )
            continue
        deleted.append(session_id)
    manifest["dry_run"] = False
    manifest["deleted"] = deleted
    manifest["failed"] = failed
    manifest["reclaimable_bytes"] = sum(
        int(item["size_bytes"]) for item in manifest["items"] if item["session_id"] in deleted
    )
    return manifest
