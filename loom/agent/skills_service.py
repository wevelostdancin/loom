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
from pathlib import Path
from typing import Any

from loom.agent.skills import Skill, SkillRegistry

__all__ = ["SkillError", "SkillsService"]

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

    def registry(self) -> SkillRegistry:
        """The agent-facing registry: enabled skills only."""
        return SkillRegistry(
            self.bundled_root,
            pipelines=self.pipelines,
            extra_roots=(self.user_root,),
            disabled=self._disabled(),
            # A deployment may carry only a subset of pipelines: a bundled
            # skill that names an absent one is hidden from the agent, not fatal.
            strict=False,
        )

    def list_skills(self) -> list[dict[str, Any]]:
        disabled = self._disabled()
        return [
            self._view(skill, enabled=skill.name not in disabled) for skill in self.registry().all()
        ]

    def detail(self, name: str) -> dict[str, Any]:
        skill = self.registry().get(name, include_disabled=True)
        return {**self._view(skill, enabled=name not in self._disabled()), "body": skill.body}

    def set_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        self.registry().get(name, include_disabled=True)
        disabled = self._disabled()
        if enabled:
            disabled.discard(name)
        else:
            disabled.add(name)
        self._save_disabled(disabled)
        return self.detail(name)

    def create(
        self,
        *,
        name: str,
        description: str,
        when: str = "",
        pipelines: list[str] | None = None,
        version: str = "1",
        body: str,
    ) -> dict[str, Any]:
        name = self._validate_name(name)
        description = _one_line(description, "description")
        if not description:
            raise SkillError("description is required")
        when = _one_line(when, "when")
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
                pipelines=selected,
                version=_one_line(version, "version") if version is not None else skill.version,
                body=body if body is not None else skill.body,
            ),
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

    def _disabled(self) -> set[str]:
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return set()
        values = payload.get("disabled") if isinstance(payload, dict) else None
        return {str(item) for item in values} if isinstance(values, list) else set()

    def _save_disabled(self, disabled: set[str]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"disabled": sorted(disabled)}, ensure_ascii=False, indent=2)
        temporary = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        temporary.write_text(payload + "\n", encoding="utf-8")
        temporary.replace(self.state_path)

    @staticmethod
    def _view(skill: Skill, *, enabled: bool) -> dict[str, Any]:
        return {
            "name": skill.name,
            "description": skill.description,
            "when": skill.when,
            "pipelines": list(skill.pipelines),
            "version": skill.version,
            "source": skill.source,
            "path": str(skill.path),
            "enabled": enabled,
            "unknown_pipelines": list(skill.unknown_pipelines),
        }
