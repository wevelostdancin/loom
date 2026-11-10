"""Skill management: bundled + user roots, enable/disable, create/update/delete.

The agent only sees enabled skills. The management surface (the webapp's
Skills view) sees every loaded skill, its source and whether it is enabled, so
an operator can turn a skill off without deleting the file or edit a user skill
without touching the repository.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from loom.agent.skills import Skill, SkillRegistry, _split_frontmatter
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolResult, ToolSpec

__all__ = ["SkillError", "SkillsService", "make_skill_write_tool", "overrides_from_store"]


def overrides_from_store(store: Any, session_id: str) -> dict[str, list[str]]:
    """This session's per-project skill overrides, from the durable fact store.

    A store failure costs the overrides, never the drive: the session then runs
    with the deployment defaults.
    """
    try:
        fact = store.get_fact(session_id, "skills_policy") or {}
    except Exception:
        return {"on": [], "off": []}

    def names(key: str) -> list[str]:
        value = fact.get(key) if isinstance(fact, dict) else None
        return [str(item) for item in value] if isinstance(value, list) else []

    return {"on": names("on"), "off": names("off")}


_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_MAX_FIELD = 300


class SkillError(ValueError):
    """A management error with the HTTP status the API should return."""

    def __init__(self, message: str, *, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def _one_line(value: str, field: str) -> str:
    text = value.strip()
    if "\n" in text or "\r" in text:
        raise SkillError(f"{field} must be one line")
    if len(text) > _MAX_FIELD:
        raise SkillError(f"{field} is longer than {_MAX_FIELD} characters")
    return text


def _render(
    *,
    name: str,
    description: str,
    when: str,
    category: str,
    pipelines: list[str],
    version: str,
    body: str,
) -> str:
    """Write the frontmatter the loader reads (same shape as the bundled files)."""
    return "\n".join(
        [
            "---",
            f"name: {name}",
            f"description: {description}",
            f"when: {when}",
            f"category: {category}",
            f"pipelines: [{', '.join(pipelines)}]",
            f"version: {version}",
            "---",
            "",
            body.strip(),
            "",
        ]
    )


class SkillsService:
    """One deployment's skills: where they live and which ones are enabled."""

    def __init__(
        self,
        *,
        bundled_root: str | Path,
        user_root: str | Path,
        state_path: str | Path,
        pipelines: set[str] | frozenset[str],
    ) -> None:
        self.bundled_root = Path(bundled_root).expanduser()
        self.user_root = Path(user_root).expanduser()
        self.state_path = Path(state_path).expanduser()
        self.pipelines = frozenset(pipelines)

    @property
    def roots(self) -> dict[str, str]:
        return {"bundled": str(self.bundled_root), "user": str(self.user_root)}

    def registry(self, *, overrides: Mapping[str, Sequence[str]] | None = None) -> SkillRegistry:
        """The agent-facing registry: the effective set for one session.

        `overrides` is the per-session {"on": [...], "off": [...]} from the
        `skills_policy` fact; required skills are always on.
        """
        policy = self._policy()
        return SkillRegistry(
            self.bundled_root,
            pipelines=self.pipelines,
            extra_roots=(self.user_root,),
            disabled=policy["disabled"],
            required=policy["required"],
            overrides=overrides,
        )

    def list_skills(self) -> list[dict[str, Any]]:
        policy = self._policy()
        return [self._view(skill, policy=policy) for skill in self.registry().all()]

    def detail(self, name: str) -> dict[str, Any]:
        policy = self._policy()
        skill = self.registry().get(name, include_disabled=True)
        return {**self._view(skill, policy=policy), "body": skill.body}

    def set_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        """Backward-compatible single-flag policy change."""
        return self.set_policy(name, enabled=enabled)[0]

    def set_policy(
        self,
        name: str,
        *,
        enabled: bool | None = None,
        pinned: bool | None = None,
        required: bool | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Change the global policy of one skill; returns (detail, audit action).

        Required is the strong flag: it implies enabled+pinned and cannot be
        disabled or unpinned without clearing it first.
        """
        policy = self._policy()
        self.registry().get(name, include_disabled=True)
        if enabled is None and pinned is None and required is None:
            raise SkillError("one of enabled/pinned/required is required")
        action = "skill.policy"
        if required is True:
            policy["required"].add(name)
            policy["pinned"].add(name)
            policy["disabled"].discard(name)
            action = "skill.require"
        elif required is False:
            policy["required"].discard(name)
            action = "skill.unrequire"
        if pinned is True:
            policy["pinned"].add(name)
            policy["disabled"].discard(name)
            action = "skill.pin"
        elif pinned is False:
            if name in policy["required"]:
                raise SkillError(f"skill {name!r} is required and stays pinned", status=409)
            policy["pinned"].discard(name)
            action = "skill.unpin"
        if enabled is True:
            policy["disabled"].discard(name)
            action = "skill.enable"
        elif enabled is False:
            if name in policy["required"]:
                raise SkillError(f"skill {name!r} is required and cannot be disabled", status=409)
            policy["disabled"].add(name)
            policy["pinned"].discard(name)
            action = "skill.disable"
        self._save_policy(policy)
        return self.detail(name), action

    def list_session_skills(self, session_id: str, store: Any) -> list[dict[str, Any]]:
        """Every skill with the effective state for one session (project toggles)."""
        policy = self._policy()
        overrides = overrides_from_store(store, session_id)
        registry = self.registry(overrides=overrides)
        rows: list[dict[str, Any]] = []
        for skill in registry.all():
            if skill.name in overrides["on"]:
                override: str | None = "on"
            elif skill.name in overrides["off"]:
                override = "off"
            else:
                override = None
            rows.append(
                {
                    **self._view(skill, policy=policy),
                    "effective_enabled": registry.effective_enabled(skill.name),
                    "session_override": override,
                }
            )
        return rows

    def set_session_enabled(
        self, session_id: str, store: Any, name: str, enabled: bool
    ) -> dict[str, Any]:
        """Turn one skill on/off inside one session (the project toggle)."""
        policy = self._policy()
        self.registry().get(name, include_disabled=True)
        if not enabled and name in policy["required"]:
            raise SkillError(
                f"skill {name!r} is required and cannot be disabled in a session", status=409
            )
        overrides = overrides_from_store(store, session_id)
        on = set(overrides["on"])
        off = set(overrides["off"])
        if enabled:
            off.discard(name)
            if name in policy["disabled"]:
                on.add(name)
            else:
                on.discard(name)
        else:
            on.discard(name)
            off.add(name)
        store.set_fact(session_id, "skills_policy", {"on": sorted(on), "off": sorted(off)})
        return next(
            row for row in self.list_session_skills(session_id, store) if row["name"] == name
        )

    def create(
        self,
        *,
        name: str,
        description: str,
        when: str = "",
        category: str = "general",
        pipelines: list[str] | None = None,
        version: str = "1",
        body: str,
    ) -> dict[str, Any]:
        name = self._validate_name(name)
        description = _one_line(description, "description")
        if not description:
            raise SkillError("description is required")
        when = _one_line(when, "when")
        category = _one_line(category or "general", "category") or "general"
        version = _one_line(version or "1", "version")
        body = body.strip()
        if not body:
            raise SkillError("body is required")
        selected = self._validate_pipelines(pipelines or [])
        # A user skill with a bundled name is an override, not a conflict: the
        # registry loads the user root second and wins by name.
        target = self.user_root / name / "SKILL.md"
        if target.exists():
            raise SkillError(f"skill {name!r} already exists", status=409)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            _render(
                name=name,
                description=description,
                when=when,
                category=category,
                pipelines=selected,
                version=version,
                body=body,
            ),
            encoding="utf-8",
        )
        return self.detail(name)

    def update(
        self,
        name: str,
        *,
        description: str | None = None,
        when: str | None = None,
        category: str | None = None,
        pipelines: list[str] | None = None,
        version: str | None = None,
        body: str | None = None,
    ) -> dict[str, Any]:
        skill = self._writable(name)
        selected = self._validate_pipelines(
            pipelines if pipelines is not None else list(skill.pipelines)
        )
        target = skill.path
        target.write_text(
            _render(
                name=skill.name,
                description=(
                    _one_line(description, "description")
                    if description is not None
                    else skill.description
                ),
                when=_one_line(when, "when") if when is not None else skill.when,
                category=(
                    _one_line(category or "general", "category")
                    if category is not None
                    else skill.category
                ),
                pipelines=selected,
                version=_one_line(version, "version") if version is not None else skill.version,
                body=body if body is not None else skill.body,
            ),
            encoding="utf-8",
        )
        return self.detail(name)

    def skill_write(self, *, name: str, description: str, body: str) -> dict[str, Any]:
        """The agent's write: create or update one user skill (skill_write tool).

        Every frontmatter field the tool does not name (when, pipelines,
        version, ...) is preserved as-is: only name/description and the body
        change, so an existing frontmatter round-trips unbroken.
        """
        name = self._validate_name(name)
        description = _one_line(description, "description")
        if not description:
            raise SkillError("description is required")
        body = body.strip()
        if not body:
            raise SkillError("body is required")
        target = self.user_root / name / "SKILL.md"
        fields: dict[str, str] = {}
        if target.exists():
            fields, _ = _split_frontmatter(target.read_text(encoding="utf-8"))
        fields["name"] = name
        fields["description"] = description
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "---\n"
            + "\n".join(f"{key}: {value}" for key, value in fields.items())
            + f"\n---\n\n{body}\n",
            encoding="utf-8",
        )
        return self.detail(name)

    def delete(self, name: str) -> dict[str, str]:
        skill = self._writable(name)
        trash = self.user_root / ".trash" / f"{skill.name}-{int(time.time())}"
        trash.parent.mkdir(parents=True, exist_ok=True)
        skill.path.parent.rename(trash)
        return {"deleted": skill.name, "trash": str(trash)}

    # -- internals -----------------------------------------------------------

    def _writable(self, name: str) -> Skill:
        skill = self.registry().get(name, include_disabled=True)
        if skill.source != "user":
            raise SkillError(
                "bundled skills are read-only; create a user skill to override it",
                status=409,
            )
        return skill

    def _validate_name(self, name: str) -> str:
        text = name.strip()
        if not _NAME.fullmatch(text):
            raise SkillError(
                "name must be lowercase letters, digits and hyphens, starting with a letter/digit"
            )
        return text

    def _validate_pipelines(self, pipelines: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in pipelines:
            text = str(item).strip()
            if not text:
                continue
            if text not in self.pipelines:
                raise SkillError(
                    f"unknown pipeline {text!r}; known: {', '.join(sorted(self.pipelines))}"
                )
            if text not in cleaned:
                cleaned.append(text)
        return cleaned

    def _policy(self) -> dict[str, set[str]]:
        """The deployment policy: disabled, pinned and required skill names.

        `required` is normalised to imply `pinned` and to beat `disabled`, so a
        hand-edited state file cannot produce a required-but-off skill.
        """
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {}

        def names(key: str) -> set[str]:
            values = payload.get(key) if isinstance(payload, dict) else None
            return {str(item) for item in values} if isinstance(values, list) else set()

        required = names("required")
        return {
            "disabled": names("disabled") - required,
            "pinned": names("pinned") | required,
            "required": required,
        }

    def _save_policy(self, policy: Mapping[str, set[str]]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {key: sorted(policy[key]) for key in ("disabled", "pinned", "required")},
            ensure_ascii=False,
            indent=2,
        )
        temporary = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        temporary.write_text(payload + "\n", encoding="utf-8")
        temporary.replace(self.state_path)

    @staticmethod
    def _view(skill: Skill, *, policy: Mapping[str, set[str]]) -> dict[str, Any]:
        required = skill.name in policy["required"]
        return {
            "name": skill.name,
            "description": skill.description,
            "when": skill.when,
            "category": skill.category,
            "pipelines": list(skill.pipelines),
            "version": skill.version,
            "source": skill.source,
            "path": str(skill.path),
            "enabled": required or skill.name not in policy["disabled"],
            "pinned": required or skill.name in policy["pinned"],
            "required": required,
            "unknown_pipelines": list(skill.unknown_pipelines),
        }


class SkillWriteArgs(ToolArgs):
    """skill_write arguments: which skill and what to save."""

    name: str
    description: str
    body: str


def make_skill_write_tool(service: SkillsService) -> ToolSpec:
    """The agent-facing skill_write tool (spec 3.4: the agent saves experience).

    Register it where the runner registers the other tools:
    `registry.register(make_skill_write_tool(service))`, next to SkillTools.
    """

    def run(args: Mapping[str, Any]) -> ToolResult:
        try:
            skill = service.skill_write(
                name=str(args.get("name") or ""),
                description=str(args.get("description") or ""),
                body=str(args.get("body") or ""),
            )
        except ValueError as exc:
            return ToolResult(ok=False, error=str(exc))
        return ToolResult(
            ok=True,
            output=f"skill {skill['name']} saved",
            summary=f"skill {skill['name']} written to {skill['path']}",
            data={"skill": skill["name"], "path": skill["path"]},
        )

    return ToolSpec(
        name="skill_write",
        description=(
            "Save a skill (name, description, body) as SKILL.md knowledge for later "
            "sessions: create it, or update the existing skill keeping its frontmatter."
        ),
        effect=ToolEffect.WRITE,
        args_model=SkillWriteArgs,
        run=run,
    )
