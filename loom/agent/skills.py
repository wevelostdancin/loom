"""Skills are markdown knowledge files, not code (docs/agent-auto.md §7).

A skill says when to use which pipeline and with which parameters; the agent
loads the body only when it is relevant, so the catalog stays cheap in context.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

__all__ = ["Skill", "SkillRegistry"]


@dataclass(frozen=True)
class Skill:
    """One loaded skill: prompt-facing fields and the knowledge body."""

    name: str
    description: str
    when: str
    pipelines: tuple[str, ...]
    version: str
    body: str
    path: Path


def _split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("SKILL.md must start with a --- frontmatter block")
    closed = next((index for index in range(1, len(lines)) if lines[index].strip() == "---"), None)
    if closed is None:
        raise ValueError("SKILL.md frontmatter is not closed with ---")
    fields: dict[str, str] = {}
    for line in lines[1:closed]:
        key, separator, value = line.partition(":")
        if separator:
            fields[key.strip()] = value.strip()
    body = "\n".join(lines[closed + 1 :]).lstrip("\n")
    return fields, body


def _parse_list(raw: str) -> tuple[str, ...]:
    raw = raw.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    items = [item.strip().strip("\"'") for item in raw.split(",")]
    return tuple(item for item in items if item)


class SkillRegistry:
    """Every SKILL.md under one root, with pipeline bindings validated."""

    def __init__(self, root: str | Path, *, pipelines: set[str] | frozenset[str]) -> None:
        self.root = Path(root)
        self.pipelines = frozenset(pipelines)
        self._skills: dict[str, Skill] = {}
        if not self.root.is_dir():
            return
        for path in sorted(self.root.glob("*/SKILL.md")):
            skill = self._load(path)
            if skill.name in self._skills:
                raise ValueError(f"{path}: duplicate skill name {skill.name!r}")
            self._skills[skill.name] = skill

    def _load(self, path: Path) -> Skill:
        fields, body = _split_frontmatter(path.read_text(encoding="utf-8"))
        name = fields.get("name", "").strip()
        if not name:
            raise ValueError(f"{path}: frontmatter has no name")
        pipelines = _parse_list(fields.get("pipelines", ""))
        unknown = sorted(item for item in pipelines if item not in self.pipelines)
        if unknown:
            raise ValueError(
                f"{path}: skill {name!r} references unknown pipeline(s) {unknown}; "
                f"known: {sorted(self.pipelines)}"
            )
        return Skill(
            name=name,
            description=fields.get("description", "").strip(),
            when=fields.get("when", "").strip(),
            pipelines=pipelines,
            version=fields.get("version", "").strip(),
            body=body,
            path=path,
        )

    def get(self, name: str) -> Skill:
        try:
            return self._skills[name]
        except KeyError:
            raise KeyError(f"unknown skill {name!r}: known {sorted(self._skills)}") from None

    def catalog(self) -> list[dict[str, str]]:
        """Name/description/when for the prompt: no bodies."""
        return [
            {"name": skill.name, "description": skill.description, "when": skill.when}
            for skill in sorted(self._skills.values(), key=lambda item: item.name)
        ]
