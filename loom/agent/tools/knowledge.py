"""The skill tool: load one skill body into the agent's context on demand.

The catalog (name + description + when) is cheap and always present; the body
is loaded only when the model asks for it, exactly like docs/agent-auto.md §7.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from loom.agent.skills import SkillRegistry
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec

__all__ = ["SkillArgs", "SkillTools"]


class SkillArgs(ToolArgs):
    name: str


class SkillTools:
    """The knowledge tool bound to one enabled-skill registry."""

    def __init__(self, skills: SkillRegistry) -> None:
        self._skills = skills

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="skill",
                description=(
                    "Load one skill by name: when to use it, which pipelines to run, "
                    "parameters, pitfalls. Call it before acting on a matching task."
                ),
                effect=ToolEffect.READ,
                args_model=SkillArgs,
                run=self.load,
            )
        )

    def load(self, args: Mapping[str, Any]) -> ToolResult:
        name = str(args.get("name") or "").strip()
        try:
            skill = self._skills.get(name)
        except KeyError as exc:
            return ToolResult(ok=False, error=str(exc))
        pipelines = ", ".join(skill.pipelines) if skill.pipelines else "none"
        text = (
            f"# {skill.name}\n\n"
            f"description: {skill.description}\n"
            f"when: {skill.when or 'n/a'}\n"
            f"pipelines: {pipelines}\n"
            f"version: {skill.version or 'n/a'}\n\n"
            f"{skill.body}"
        )
        return ToolResult(
            ok=True,
            output=text,
            summary=f"skill {skill.name} loaded ({len(text)} characters)",
            data={"skill": skill.name, "pipelines": list(skill.pipelines)},
        )
