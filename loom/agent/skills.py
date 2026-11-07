"""Skills are markdown knowledge files, not code (docs/agent-auto.md §7).

A skill says when to use which pipeline and with which parameters; the agent
loads the body only when it is relevant, so the catalog stays cheap in context.

Two roots are supported: the repository's bundled skills and the operator's
user skills (~/.loom/skills). A user skill with the same name overrides the
bundled one, and the disabled set is applied by the service that owns the state
file, so the agent only ever sees enabled skills.
"""

from __future__ import annotations

from collections.abc import Sequence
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
    source: str = "bundled"
    #: Pipelines this deployment does not have (a bundled skill may reference
    #: an optional pipeline): the skill is shown in management but never
    #: offered to the agent, so a partial registry cannot break a session.
    unknown_pipelines: tuple[str, ...] = ()

    @property
    def enabled(self) -> bool:
        """A skill object is always enabled; the registry filters disabled ones."""
        return True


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
    """Every SKILL.md under the bundled root and the user root."""

    def __init__(
        self,
        root: str | Path,
        *,
        pipelines: set[str] | frozenset[str],
        extra_roots: Sequence[str | Path] = (),
        disabled: set[str] | frozenset[str] = frozenset(),
        strict: bool = True,
    ) -> None:
        self.root = Path(root)
        self.pipelines = frozenset(pipelines)
        self.disabled = frozenset(disabled)
        self._skills: dict[str, Skill] = {}
        roots: list[tuple[Path, str]] = [(self.root, "bundled")]
        roots.extend((Path(item), "user") for item in extra_roots)
        for base, source in roots:
            if not base.is_dir():
                continue
            for path in sorted(base.glob("*/SKILL.md")):
                skill = self._load(path, source, strict=strict)
                existing = self._skills.get(skill.name)
                if existing is not None:
                    if existing.source == source:
                        raise ValueError(f"{path}: duplicate skill name {skill.name!r}")
                    if source == "bundled":
                        # The user root is loaded second and wins by name.
                        continue
                self._skills[skill.name] = skill

    def _load(self, path: Path, source: str, *, strict: bool) -> Skill:
        fields, body = _split_frontmatter(path.read_text(encoding="utf-8"))
        name = fields.get("name", "").strip()
        if not name:
            raise ValueError(f"{path}: frontmatter has no name")
        pipelines = _parse_list(fields.get("pipelines", ""))
        unknown = sorted(item for item in pipelines if item not in self.pipelines)
        if unknown and strict:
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
            source=source,
            unknown_pipelines=tuple(unknown),
        )

    def get(self, name: str, *, include_disabled: bool = False) -> Skill:
        try:
            skill = self._skills[name]
        except KeyError:
            raise KeyError(f"unknown skill {name!r}: known {sorted(self._skills)}") from None
        if not include_disabled and name in self.disabled:
            raise KeyError(f"skill {name!r} is disabled by the operator")
        if not include_disabled and skill.unknown_pipelines:
            raise KeyError(
                f"skill {name!r} references pipelines this deployment does not have: "
                f"{', '.join(skill.unknown_pipelines)}"
            )
        return skill

    def all(self) -> list[Skill]:
        """Every loaded skill, including disabled ones (the management UI)."""
        return [self._skills[name] for name in sorted(self._skills)]

    def catalog(self) -> list[dict[str, str]]:
        """Name/description/when for the prompt: no bodies, enabled only."""
        return [
            {"name": skill.name, "description": skill.description, "when": skill.when}
            for skill in self.all()
            if skill.name not in self.disabled and not skill.unknown_pipelines
        ]
