"""Pilot HTTP surface: modes, data roots, inbox, sharing, export, retention.

All routes are additive to the JSON API. The private router is mounted behind
the same bearer/cookie dependency as the rest of the browser API; the share
router is intentionally public but scoped to one rendered report and an
unguessable, expiring token.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from loom.core.config import LoomConfig
from loom.pilot import (
    browse,
    build_export,
    build_manifest,
    configured_roots,
    estimate_pipeline,
    expiry_iso,
    hash_token,
    inbox_items,
    new_token,
    render_share_page,
    sweep,
)
from loom.provenance.artifacts import LocalStore
from loom.registry.index import RegistryIndex
from loom.registry.paper import load_paper
from loom.server.store import SessionStore

__all__ = ["build_pilot_public_router", "build_pilot_router"]

#: Session source recorded for the one-click synthetic demo.
DEMO_SOURCE = "demo"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _actor(config: LoomConfig, request: Request | None = None) -> str:
    """The configured pilot actor (attribution only, never authentication)."""
    return config.actor or "pilot"


def _session_or_404(store: SessionStore, session_id: str) -> dict:
    session = store.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"unknown session: {session_id}")
    return session


def _report_bytes(store: SessionStore, artifacts: LocalStore, session_id: str) -> bytes | None:
    for row in store.get_artifacts(session_id):
        if row["kind"] != "report":
            continue
        try:
            return artifacts.read_bytes(str(row["minio_key"]))
        except (FileNotFoundError, ValueError, OSError):
            return None
    return None


class ShareRequest(BaseModel):
    """Body of POST /sessions/{id}/share."""

    ttl_days: int = Field(default=0, ge=0, le=30)


class RetentionRequest(BaseModel):
    """Body of POST /retention/sweep."""

    older_than_days: int = Field(default=0, ge=0, le=3650)
    dry_run: bool = True
    confirm: bool = False


class HoldRequest(BaseModel):
    """Body of POST /sessions/{id}/hold."""

    held: bool


def build_pilot_public_router(store: SessionStore, artifacts: LocalStore) -> APIRouter:
    """Public read-only share pages (one report per unguessable token)."""
    router = APIRouter(tags=["share"])

    def _resolve(token: str) -> tuple[dict, dict]:
        link = store.find_share_link(hash_token(token), now_iso=_now_iso())
        if link is None:
            raise HTTPException(status_code=404, detail="share link is unknown or expired")
        session = store.get_session(str(link["session_id"]))
        if session is None:
            raise HTTPException(status_code=404, detail="shared run no longer exists")
        return link, session

    @router.get("/share/{token}", response_class=HTMLResponse, include_in_schema=False)
    def share_page(token: str) -> HTMLResponse:
        """Rendered report for colleagues; no API access, no token echo."""
        link, session = _resolve(token)
        report = _report_bytes(store, artifacts, str(session["session_id"]))
        verdict = store.get_latest_verdict(str(session["session_id"]))
        page = render_share_page(
            session,
            report.decode("utf-8", errors="replace") if report else None,
            verdict,
            expires_at=str(link["expires_at"]),
        )
        return HTMLResponse(
            page,
            headers={
                "Cache-Control": "no-store",
                "X-Robots-Tag": "noindex, nofollow",
                "Referrer-Policy": "no-referrer",
            },
        )

    @router.get("/share/{token}/report.md", include_in_schema=False)
    def share_report(token: str) -> Response:
        """Markdown report for the same link."""
        _link, session = _resolve(token)
        report = _report_bytes(store, artifacts, str(session["session_id"]))
        if report is None:
            raise HTTPException(status_code=404, detail="report is not generated yet")
        return Response(
            content=report,
            media_type="text/markdown; charset=utf-8",
            headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"},
        )

    return router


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
            "share_ttl_days": config.share_ttl_days,
            "hitl_reminder_hours": config.hitl_reminder_hours,
            "hitl_timeout_hours": config.hitl_timeout_hours,
            "hitl_auto_cancel_hours": config.hitl_auto_cancel_hours,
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
        """Runs waiting for a human, with age and escalation state."""
        items = inbox_items(store, config)
        return {
            "items": items,
            "waiting": len(items),
            "overdue": sum(1 for item in items if item["escalation"] == "overdue"),
            "reminder_after_hours": config.hitl_reminder_hours,
            "timeout_after_hours": config.hitl_timeout_hours,
        }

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

    @router.post("/sessions/{session_id}/share", status_code=201)
    def create_share(
        session_id: str, request: Request, payload: ShareRequest | None = None
    ) -> dict:
        """Create a read-only, expiring link; the token is returned exactly once."""
        _session_or_404(store, session_id)
        ttl = payload.ttl_days if payload and payload.ttl_days else config.share_ttl_days
        ttl = max(1, min(int(ttl), 30))
        token = new_token()
        expires_at = expiry_iso(ttl)
        store.create_share_link(session_id, hash_token(token), expires_at, _actor(config))
        store.add_audit(_actor(config), "share.create", session_id, f"expires_at={expires_at}")
        return {
            "token": token,
            "url_path": f"/share/{token}",
            "expires_at": expires_at,
            "ttl_days": ttl,
        }

    @router.get("/sessions/{session_id}/shares")
    def list_shares(session_id: str, request: Request) -> dict:
        """Active share links of a run (never the raw tokens)."""
        _session_or_404(store, session_id)
        links = store.list_share_links(session_id)
        now = _now_iso()
        return {
            "items": [
                {
                    "created_at": link["created_at"],
                    "expires_at": link["expires_at"],
                    "actor": link["actor"],
                    "active": str(link["expires_at"]) > now,
                }
                for link in links
            ]
        }

    @router.delete("/sessions/{session_id}/shares")
    def revoke_shares(session_id: str, request: Request) -> dict:
        """Revoke every share link of a run."""
        _session_or_404(store, session_id)
        deleted = store.revoke_share_links(session_id)
        store.add_audit(_actor(config), "share.revoke", session_id, f"count={deleted}")
        return {"revoked": deleted}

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
