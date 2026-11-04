"""Skill loading with validated pipeline bindings (docs/agent-auto.md §7)."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.agent.skills import SkillRegistry


def write_skill(root: Path, name: str, body: str) -> None:
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(body, encoding="utf-8")


def body(**overrides: str) -> str:
    fields = {
        "name": "bacass-assembly",
        "description": "De novo сборка бактериального изолята",
        "when": "WGS-изоляты, короткие риды",
        "pipelines": "[bacass]",
        "version": "1",
    }
    fields.update(overrides)
    front = "\n".join(f"{key}: {value}" for key, value in fields.items())
    return f"---\n{front}\n---\n# Когда применять\nтекст\n"


def test_frontmatter_is_parsed(tmp_path: Path) -> None:
    write_skill(tmp_path, "bacass-assembly", body())

    registry = SkillRegistry(
        tmp_path,
        pipelines={"bacass"},
    )
    skill = registry.get("bacass-assembly")

    assert skill.name == "bacass-assembly"
    assert skill.description.startswith("De novo")
    assert skill.pipelines == ("bacass",)
    assert skill.body.startswith("# Когда применять")


def test_unknown_pipeline_fails_the_load(tmp_path: Path) -> None:
    write_skill(tmp_path, "ghost", body(name="ghost", pipelines="[does-not-exist]"))

    with pytest.raises(ValueError, match="does-not-exist"):
        SkillRegistry(tmp_path, pipelines={"bacass"})


def test_catalog_exposes_names_and_descriptions_only(tmp_path: Path) -> None:
    write_skill(tmp_path, "bacass-assembly", body())

    catalog = SkillRegistry(tmp_path, pipelines={"bacass"}).catalog()

    assert catalog == [
        {
            "name": "bacass-assembly",
            "description": "De novo сборка бактериального изолята",
            "when": "WGS-изоляты, короткие риды",
        }
    ]


def test_a_skill_without_pipelines_is_allowed(tmp_path: Path) -> None:
    write_skill(tmp_path, "amr-reading", body(name="amr-reading", pipelines="[]"))

    skill = SkillRegistry(tmp_path, pipelines={"bacass"}).get("amr-reading")

    assert skill.pipelines == ()
