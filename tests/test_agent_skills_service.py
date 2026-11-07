"""Skill management: roots, enable/disable state, create/update/delete."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.agent.skills_service import SkillError, SkillsService


def service(tmp_path: Path, *, pipelines: set[str] | None = None) -> SkillsService:
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    (bundled / "bundled-skill").mkdir()
    (bundled / "bundled-skill" / "SKILL.md").write_text(
        "---\nname: bundled-skill\ndescription: bundled\nwhen: always\n"
        "pipelines: [fastq-qc-local]\nversion: 1\n---\n# bundled body\n",
        encoding="utf-8",
    )
    return SkillsService(
        bundled_root=bundled,
        user_root=tmp_path / "user",
        state_path=tmp_path / "state.json",
        pipelines=pipelines or {"fastq-qc-local"},
    )


def test_create_list_and_detail_a_user_skill(tmp_path: Path) -> None:
    skills = service(tmp_path)
    created = skills.create(
        name="my-qc",
        description="My QC recipe",
        when="FASTQ arrives",
        pipelines=["fastq-qc-local"],
        body="# Steps\nrun QC",
    )
    assert created["source"] == "user" and created["enabled"] is True
    listed = {item["name"]: item for item in skills.list_skills()}
    assert set(listed) == {"bundled-skill", "my-qc"}
    detail = skills.detail("my-qc")
    assert detail["body"] == "# Steps\nrun QC"
    assert skills.registry().get("my-qc").pipelines == ("fastq-qc-local",)


def test_disable_hides_a_skill_from_the_agent_but_not_from_management(tmp_path: Path) -> None:
    skills = service(tmp_path)
    skills.set_enabled("bundled-skill", False)
    assert skills.registry().catalog() == []
    with pytest.raises(KeyError):
        skills.registry().get("bundled-skill")
    listed = {item["name"]: item for item in skills.list_skills()}
    assert listed["bundled-skill"]["enabled"] is False
    skills.set_enabled("bundled-skill", True)
    assert [item["name"] for item in skills.registry().catalog()] == ["bundled-skill"]


def test_update_is_user_only_and_validates_pipelines(tmp_path: Path) -> None:
    skills = service(tmp_path)
    with pytest.raises(SkillError) as bundled:
        skills.update("bundled-skill", body="changed")
    assert bundled.value.status == 409
    skills.create(name="mine", description="d", body="b")
    with pytest.raises(SkillError, match="unknown pipeline"):
        skills.update("mine", pipelines=["not-a-pipeline"])
    updated = skills.update("mine", description="new description")
    assert updated["description"] == "new description"


def test_create_overrides_bundled_and_refuses_duplicates(tmp_path: Path) -> None:
    skills = service(tmp_path)
    created = skills.create(name="bundled-skill", description="override", body="b")
    assert created["source"] == "user"
    assert skills.registry().get("bundled-skill").description == "override"
    with pytest.raises(SkillError) as duplicate:
        skills.create(name="bundled-skill", description="again", body="b")
    assert duplicate.value.status == 409
    with pytest.raises(SkillError, match="lowercase"):
        skills.create(name="Bad Name", description="d", body="b")


def test_delete_moves_the_user_skill_to_trash(tmp_path: Path) -> None:
    skills = service(tmp_path)
    skills.create(name="temp", description="d", body="b")
    result = skills.delete("temp")
    assert result["deleted"] == "temp"
    assert not (tmp_path / "user" / "temp" / "SKILL.md").exists()
    assert (Path(result["trash"]) / "SKILL.md").exists()
    assert "temp" not in {item["name"] for item in skills.list_skills()}
