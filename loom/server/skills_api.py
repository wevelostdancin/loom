"""Per-session skills surface: which skills this project actually runs with.

Global enable/disable/pin/require lives in `loom.server.api` (/skills). This
router adds the per-session override ("project toggles") and the effective view.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from loom.agent.skills_service import SkillError
from loom.core.config import LoomConfig
from loom.server.skill_models import (
    SessionSkillsResponse,
    SessionSkillToggleRequest,
    SessionSkillView,
)
from loom.server.store import SessionStore

__all__ = ["build_skills_router"]


def build_skills_router(
    config: LoomConfig,
    store: SessionStore,
    service: Any,
    verify: Any,
) -> APIRouter:
    """Per-session skill routes, mounted behind the shared auth dependency."""
    router = APIRouter(tags=["skills"], dependencies=[Depends(verify)])

    def _session_or_404(session_id: str) -> dict:
        session = store.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"unknown session: {session_id}")
        return session

    @router.get("/sessions/{session_id}/skills", response_model=SessionSkillsResponse)
    def session_skills(session_id: str) -> SessionSkillsResponse:
        _session_or_404(session_id)
        items = service.skills_service().list_session_skills(session_id, store)
        return SessionSkillsResponse(
            session_id=session_id, skills=[SessionSkillView(**item) for item in items]
        )

    @router.patch("/sessions/{session_id}/skills/{name}", response_model=SessionSkillView)
    def toggle_session_skill(
        session_id: str, name: str, request: SessionSkillToggleRequest
    ) -> SessionSkillView:
        _session_or_404(session_id)
        try:
            item = service.skills_service().set_session_enabled(
                session_id, store, name, request.enabled
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except SkillError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        store.add_audit(
            config.actor,
            "session.skills",
            session_id,
            f"name={name} enabled={request.enabled}",
        )
        return SessionSkillView(**item)

    return router
