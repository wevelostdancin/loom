"""Pilot HTTP surface: modes, data roots, inbox, export, retention.

All routes are additive to the JSON API. The private router is mounted behind
the same bearer/cookie dependency as the rest of the browser API.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from loom.core.config import LoomConfig
from loom.pilot import (
    browse,
    build_export,
    build_manifest,
    configured_roots,
    estimate_pipeline,
    inbox_items,
    sweep,
)
from loom.provenance.artifacts import LocalStore
from loom.registry.index import RegistryIndex
from loom.registry.paper import load_paper
from loom.server.store import SessionStore

__all__ = ["build_pilot_router"]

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


class RetentionRequest(BaseModel):
    """Body of POST /retention/sweep."""

    older_than_days: int = Field(default=0, ge=0, le=3650)
    dry_run: bool = True
    confirm: bool = False


class HoldRequest(BaseModel):
    """Body of POST /sessions/{id}/hold."""

    held: bool


def build_pilot_router(
    config: LoomConfig,
    store: SessionStore,
    artifacts: LocalStore,
    verify: Any,
    service: Any | None = None,
) -> APIRouter:
    """Private pilot routes (mounted behind the shared auth dependency)."""
    router = APIRouter(tags=["pilot"], dependencies=[Depends(verify)])

    @router.get("/pilot")
    def pilot_status(request: Request) -> dict[str, Any]:
        """Explicit pilot contract: single user, not an admin role."""
        return {
            "mode": "pilot_single_user",
            "actor": _actor(config),
            "api_token_set": config.api_token is not None,
            "data_roots": [entry.as_dict() for entry in configured_roots(config)],
            "retention_days": config.retention_days,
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
        """Runs waiting for a human, oldest first, with their age."""
        items = inbox_items(store)
        return {"items": items, "waiting": len(items)}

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

    @router.get("/pipelines/{name}/estimate")
    def pipeline_estimate(name: str, request: Request) -> dict[str, Any]:
        """Historical runtime range for a pipeline, or an explicit 'unavailable'."""
        registry = RegistryIndex(config.registry_path)
        try:
            spec = registry.get(name)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"unknown pipeline: {name}") from exc
        result = estimate_pipeline(store, name)
        result["version"] = spec.version
        result["resources"] = (
            {"cpus": spec.resources.cpus, "memory_gb": spec.resources.memory_gb}
            if spec.resources is not None
            else None
        )
        return result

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
        """Download a portable zip package (report, verdict, crate, audit, manifest)."""
        session = _session_or_404(store, session_id)
        data = build_export(store, artifacts, config, session)
        store.add_audit(_actor(config), "session.export", session_id, f"bytes={len(data)}")
        return Response(
            content=data,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="loom-{session_id}.zip"',
                "Cache-Control": "no-store",
            },
        )

    @router.post("/sessions/{session_id}/hold")
    def set_hold(session_id: str, payload: HoldRequest, request: Request) -> dict:
        """Pin or unpin a run against retention deletion."""
        _session_or_404(store, session_id)
        store.set_legal_hold(session_id, payload.held)
        store.add_audit(
            _actor(config),
            "session.hold",
            session_id,
            "held=true" if payload.held else "held=false",
        )
        return {"session_id": session_id, "legal_hold": payload.held}

    @router.get("/retention")
    def retention_manifest(
        request: Request,
        older_than_days: int = Query(default=0, ge=0, le=3650),
    ) -> dict:
        """Dry-run manifest: what would be deleted, and what is protected."""
        days = older_than_days or config.retention_days
        try:
            return build_manifest(store, config, older_than_days=days)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/retention/sweep")
    def retention_sweep(payload: RetentionRequest, request: Request) -> dict:
        """Apply the policy only with confirm=true and dry_run=false."""
        days = payload.older_than_days or config.retention_days
        try:
            result = sweep(
                store,
                config,
                actor=_actor(config),
                older_than_days=days,
                confirm=payload.confirm,
                dry_run=payload.dry_run,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store.add_audit(
            _actor(config),
            "retention.sweep",
            None,
            f"deleted={len(result.get('deleted', []))}"
            f" failed={len(result.get('failed', []))} dry_run={result.get('dry_run')}",
        )
        return result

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

    return router
