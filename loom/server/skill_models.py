"""Skill models shared by the API routes and the management UI (spec §7).

Kept in a leaf module so the router and `loom.server.api` can both import them
without a cycle.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "SessionSkillToggleRequest",
    "SessionSkillView",
    "SessionSkillsResponse",
    "SkillCreateRequest",
    "SkillDetail",
    "SkillListResponse",
    "SkillToggleRequest",
    "SkillUpdateRequest",
    "SkillView",
]


class SkillView(BaseModel):
    """One skill as the management UI lists it (no body)."""

    name: str
    description: str
    when: str
    category: str = "general"
    pipelines: list[str]
    version: str
    source: str
    path: str
    enabled: bool
    pinned: bool = False
    required: bool = False
    unknown_pipelines: list[str] = Field(default_factory=list)


class SkillDetail(SkillView):
    body: str


class SkillListResponse(BaseModel):
    skills: list[SkillView]
    roots: dict[str, str]


class SkillCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str
    when: str = ""
    category: str = "general"
    pipelines: list[str] = Field(default_factory=list)
    version: str = "1"
    body: str


class SkillUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str | None = None
    when: str | None = None
    category: str | None = None
    pipelines: list[str] | None = None
    version: str | None = None
    body: str | None = None


class SkillToggleRequest(BaseModel):
    """Global policy change: enable/disable, pin or require a skill."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    pinned: bool | None = None
    required: bool | None = None


class SessionSkillView(SkillView):
    """A skill as one session sees it: the global row plus the session override."""

    effective_enabled: bool
    session_override: str | None = None


class SessionSkillsResponse(BaseModel):
    session_id: str
    skills: list[SessionSkillView]


class SessionSkillToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
