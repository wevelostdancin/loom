"""Skills are markdown knowledge files, not code (docs/agent-auto.md §7).

A skill says when to use which pipeline and with which parameters; the agent
loads the body only when it is relevant, so the catalog stays cheap in context.

Two roots are supported: the repository's bundled skills and the operator's
user skills (~/.loom/skills). A user skill with the same name overrides the
bundled one, and the disabled set is applied by the service that owns the state
file, so the agent only ever sees enabled skills.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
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
    category: str = "general"
    source: str = "bundled"
    #: Pipelines this deployment does not have: `pipelines` is only a hint,
    #: so the skill stays in the catalog marked `pipeline: unknown` and a
    #: partial registry cannot break a session.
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
        required: set[str] | frozenset[str] = frozenset(),
        overrides: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        self.root = Path(root)
        self.pipelines = frozenset(pipelines)
        self.disabled = frozenset(disabled)
        self.required = frozenset(required)
        self.overrides = {
            "on": frozenset((overrides or {}).get("on") or ()),
            "off": frozenset((overrides or {}).get("off") or ()),
        }
        self._skills: dict[str, Skill] = {}
        roots: list[tuple[Path, str]] = [(self.root, "bundled")]
        roots.extend((Path(item), "user") for item in extra_roots)
        for base, source in roots:
            if not base.is_dir():
                continue
            for path in sorted(base.glob("*/SKILL.md")):
                skill = self._load(path, source)
                existing = self._skills.get(skill.name)
                if existing is not None:
                    if existing.source == source:
                        raise ValueError(f"{path}: duplicate skill name {skill.name!r}")
                    if source == "bundled":
                        # The user root is loaded second and wins by name.
                        continue
                self._skills[skill.name] = skill

    def _load(self, path: Path, source: str) -> Skill:
        fields, body = _split_frontmatter(path.read_text(encoding="utf-8"))
        name = fields.get("name", "").strip()
        if not name:
            raise ValueError(f"{path}: frontmatter has no name")
        pipelines = _parse_list(fields.get("pipelines", ""))
        unknown = sorted(item for item in pipelines if item not in self.pipelines)
        return Skill(
            name=name,
            description=fields.get("description", "").strip(),
            when=fields.get("when", "").strip(),
            pipelines=pipelines,
            version=fields.get("version", "").strip(),
            body=body,
            path=path,
            category=fields.get("category", "").strip() or "general",
            source=source,
            unknown_pipelines=tuple(unknown),
        )

    def get(self, name: str, *, include_disabled: bool = False) -> Skill:
        try:
            skill = self._skills[name]
        except KeyError:
            raise KeyError(f"unknown skill {name!r}: known {sorted(self._skills)}") from None
        if not include_disabled and not self.effective_enabled(name):
            raise KeyError(f"skill {name!r} is disabled in this session")
        return skill

    def effective_enabled(self, name: str) -> bool:
        """Whether this session actually runs with the skill.

        Required skills are always on; a session override beats the global
        default; otherwise the operator's disabled set decides.
        """
        if name in self.required:
            return True
        if name in self.overrides["off"]:
            return False
        if name in self.overrides["on"]:
            return True
        return name not in self.disabled

    def all(self) -> list[Skill]:
        """Every loaded skill, including disabled ones (the management UI)."""
        return [self._skills[name] for name in sorted(self._skills)]

    def catalog(self) -> list[dict[str, str]]:
        """Name/description/when for the prompt: no bodies, enabled only.

        `pipelines` is only a hint: a skill without a pipeline this deployment
        has stays in the catalog, marked `pipeline: unknown`.
        """
        entries: list[dict[str, str]] = []
        for skill in self.all():
            if not self.effective_enabled(skill.name):
                continue
            description = skill.description
            if skill.unknown_pipelines or not skill.pipelines:
                description = f"{description} (pipeline: unknown)".strip()
            entries.append({"name": skill.name, "description": description, "when": skill.when})
        return entries
