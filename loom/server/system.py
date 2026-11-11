"""System HTTP surface: modes, data roots, inbox, export, audit, demo.

All routes are additive to the JSON API. The private router is mounted behind
the same bearer/cookie dependency as the rest of the browser API.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from loom.core.config import LoomConfig
from loom.intake.roots import browse, configured_roots
from loom.provenance.artifacts import LocalStore
from loom.provenance.export import write_export_all_file, write_export_file
from loom.registry.paper import load_paper
from loom.server.inbox import inbox_items
from loom.store import SessionStore

__all__ = ["build_system_router"]

#: Session source recorded for the one-click synthetic demo.
DEMO_SOURCE = "demo"


def _actor(config: LoomConfig, request: Request | None = None) -> str:
    """The configured pilot actor (attribution only, never authentication)."""
    return config.actor or "pilot"


def _session_or_404(store: SessionStore, session_id: str) -> dict:
    session = store.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"unknown session: {session_id}")
    return session


def _temp_zip() -> Path:
    """A private temp file for a streamed export (removed after the response)."""
    handle, name = tempfile.mkstemp(prefix="loom-export-", suffix=".zip")
    os.close(handle)
    return Path(name)


def build_system_router(
    config: LoomConfig,
    store: SessionStore,
    artifacts: LocalStore,
    verify: Any,
    service: Any | None = None,
) -> APIRouter:
    """Private pilot routes (mounted behind the shared auth dependency)."""
    router = APIRouter(tags=["system"], dependencies=[Depends(verify)])

    @router.get("/pilot")
    def pilot_status(request: Request) -> dict[str, Any]:
        """Explicit pilot contract: single user, not an admin role."""
        return {
            "mode": "pilot_single_user",
            "actor": _actor(config),
            "api_token_set": config.api_token is not None,
            "data_roots": [entry.as_dict() for entry in configured_roots(config)],
            "explore_requires_pipeline_approval": config.explore_requires_pipeline_approval,
            "sandbox": {
                "enabled": config.sandbox_enabled,
                "allow_shell": config.sandbox_allow_shell,
                "memory_mb": config.sandbox_memory_mb,
            },
            "preflight_qc": config.preflight_qc,
        }

    @router.get("/inbox")
    def inbox(request: Request) -> dict[str, Any]:
        """Runs waiting for a human, oldest first, with their age.

        ``waiting`` counts decisions only: a finished-job notice is a fact, not
        a person blocking the run, and it must not inflate the badge.
        """
        items = inbox_items(store)
        waiting = sum(1 for item in items if item.get("notification_id") is None)
        return {"items": items, "waiting": waiting, "notices": len(items) - waiting}

    @router.post("/inbox/notifications/{notification_id}/dismiss")
    def dismiss_notification(notification_id: int, request: Request) -> dict[str, Any]:
        """Dismiss one Inbox notice (job done, schedule fired).

        Notices used to accumulate forever: the operator could open the session
        but never clear the row. A dismissed notice is gone; the session and its
        journal are untouched.
        """
        if not store.dismiss_notification(notification_id):
            raise HTTPException(status_code=404, detail="unknown notification")
        store.add_audit(_actor(config), "inbox.dismiss", None, f"notification={notification_id}")
        return {"dismissed": 1}

    @router.post("/inbox/clear")
    def clear_notifications(
        request: Request, session_id: str | None = Query(default=None)
    ) -> dict[str, Any]:
        """Dismiss every notice, or the notices of one session."""
        dismissed = store.clear_notifications(session_id)
        store.add_audit(_actor(config), "inbox.clear", session_id, f"dismissed={dismissed}")
        return {"dismissed": dismissed}

    @router.get("/data/roots")
    def data_roots(request: Request) -> dict[str, Any]:
        """Configured mounted directories; empty means the picker is disabled."""
        return {
            "roots": [entry.as_dict() for entry in configured_roots(config)],
            "enabled": bool(config.data_roots),
        }

    @router.get("/data/browse")
    def data_browse(
        request: Request,
        root: str = Query(min_length=1, max_length=4096),
        path: str = Query(default="", max_length=4096),
    ) -> dict[str, Any]:
        """List subdirectories below one configured root."""
        try:
            return browse(config, root, path)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/demo", status_code=201)
    def start_demo(request: Request) -> dict[str, Any]:
        """Create one authoritative synthetic reproduction from the bundled fixture."""
        example = Path(config.demo_path).resolve(strict=False)
        paper_path = example / "paper.yaml"
        if not paper_path.is_file():
            raise HTTPException(
                status_code=503,
                detail=(
                    "synthetic demo fixture is not available at "
                    f"{example}; set LOOM_DEMO_PATH or restore examples/synthetic-rnaseq"
                ),
            )
        try:
            paper = load_paper(paper_path)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"demo manifest is invalid: {exc}") from exc
        analysis_yaml = yaml.safe_dump(
            paper.analysis.model_dump(mode="json", exclude_none=True),
            sort_keys=False,
            allow_unicode=True,
        )
        import uuid

        session_id = uuid.uuid4().hex
        store.create_session(
            session_id,
            source=DEMO_SOURCE,
            task_text="Synthetic RNA-seq demo: reproduce the fixture end to end",
            analysis_yaml=analysis_yaml,
            manifest_dir=str(example),
            mode="reproduce",
            actor=_actor(config),
            pipeline_name=paper.analysis.pipeline,
            # A demo reproduction is an explicit manifest: the deterministic
            # driver runs it, never the agent loop.
            runtime="agent",
        )
        if not store.claim_task_and_enqueue(
            session_id, task_text=None, analysis_yaml=None, priority=0
        ):
            raise HTTPException(status_code=409, detail="could not enqueue the demo session")
        store.add_audit(_actor(config), "demo.create", session_id, "synthetic-rnaseq")
        return {"session_id": session_id, "mode": "reproduce", "fixture": str(example)}

    @router.get("/sessions/{session_id}/export")
    def export_session(session_id: str, request: Request) -> Response:
        """Download a portable zip package (report, verdict, crate, workspace, journal).

        The archive is written to a temp file and streamed: a workspace with a
        multi-gigabyte BAM must not be held in the API process's memory.
        """
        session = _session_or_404(store, session_id)
        target = _temp_zip()
        try:
            write_export_file(store, artifacts, config, session, target)
        except Exception:
            target.unlink(missing_ok=True)
            raise
        store.add_audit(
            _actor(config), "session.export", session_id, f"bytes={target.stat().st_size}"
        )
        return FileResponse(
            target,
            media_type="application/zip",
            filename=f"loom-{session_id}.zip",
            headers={"Cache-Control": "no-store"},
            background=BackgroundTask(target.unlink, missing_ok=True),
        )

    @router.get("/export/all")
    def export_all(request: Request) -> Response:
        """Download one zip with every session's package (the export page).

        Each session package is built in a temp file and copied into the outer
        archive, so neither the per-session zips nor the outer one live in RAM.
        """
        sessions = store.list_sessions()
        target = _temp_zip()
        try:
            write_export_all_file(store, artifacts, config, sessions, target)
        except Exception:
            target.unlink(missing_ok=True)
            raise
        store.add_audit(
            _actor(config),
            "sessions.export_all",
            None,
            f"count={len(sessions)} bytes={target.stat().st_size}",
        )
        return FileResponse(
            target,
            media_type="application/zip",
            filename="loom-all-sessions.zip",
            headers={"Cache-Control": "no-store"},
            background=BackgroundTask(target.unlink, missing_ok=True),
        )

    @router.get("/audit")
    def audit_log(
        request: Request,
        session_id: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=1000),
    ) -> dict:
        """Attributed human actions, newest first."""
        if session_id is not None:
            _session_or_404(store, session_id)
        return {"items": store.list_audit(limit=limit, session_id=session_id)}

    @router.get("/audit/verify")
    def verify_audit(request: Request) -> dict[str, Any]:
        """Verify the HMAC chain of the audit journal (tamper-evident, not proof)."""
        status = store.verify_audit_chain()
        return {
            "ok": status.ok,
            "checked": status.checked,
            "broken_at": status.broken_at,
            "reason": status.reason,
            "key_present": status.key_present,
        }

    return router
