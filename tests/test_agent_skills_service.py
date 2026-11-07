"""Skill management: roots, enable/disable state, create/update/delete."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.agent.budget import Budget
from loom.agent.loop import ModelDecision, run_loop
from loom.agent.policy import ApprovalRequired, EffectPolicy, PolicyAction
from loom.agent.skills_service import SkillError, SkillsService, make_skill_write_tool
from loom.agent.tools.base import ToolDispatcher, ToolEffect, ToolRegistry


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


def test_skill_write_creates_a_user_skill_visible_in_the_catalog(tmp_path: Path) -> None:
    skills = service(tmp_path)

    created = skills.skill_write(
        name="mlst-reading",
        description="Как читать MLST-профили",
        body="# MLST\nпрофили и аллели",
    )

    file = tmp_path / "user" / "mlst-reading" / "SKILL.md"
    assert created["source"] == "user" and file.exists()
    registry = skills.registry()
    assert "mlst-reading" in [item["name"] for item in registry.catalog()]
    assert registry.get("mlst-reading").body == "# MLST\nпрофили и аллели"


def test_skill_write_updates_a_skill_without_breaking_the_frontmatter(tmp_path: Path) -> None:
    skills = service(tmp_path)
    skills.create(
        name="mlst-reading",
        description="first",
        when="после MLST",
        pipelines=["fastq-qc-local"],
        version="2",
        body="# v1",
    )

    skills.skill_write(name="mlst-reading", description="second", body="# v2")

    detail = skills.detail("mlst-reading")
    assert detail["description"] == "second"
    assert detail["body"] == "# v2"
    assert detail["when"] == "после MLST"
    assert detail["pipelines"] == ["fastq-qc-local"]
    assert detail["version"] == "2"


def test_the_skill_write_tool_saves_and_reports_errors(tmp_path: Path) -> None:
    skills = service(tmp_path)
    spec = make_skill_write_tool(skills)
    assert spec.name == "skill_write" and spec.effect == ToolEffect.WRITE

    result = ToolDispatcher().run(spec, {"name": "tool-notes", "description": "d", "body": "# b"})

    assert result.ok
    assert (tmp_path / "user" / "tool-notes" / "SKILL.md").exists()
    assert "tool-notes" in [item["name"] for item in skills.registry().catalog()]
    bad = ToolDispatcher().run(spec, {"name": "Bad Name", "description": "d", "body": "# b"})
    assert bad.ok is False and "lowercase" in (bad.error or "")


def test_delete_moves_the_user_skill_to_trash(tmp_path: Path) -> None:
    skills = service(tmp_path)
    skills.create(name="temp", description="d", body="b")
    result = skills.delete("temp")
    assert result["deleted"] == "temp"
    assert not (tmp_path / "user" / "temp" / "SKILL.md").exists()
    assert (Path(result["trash"]) / "SKILL.md").exists()
    assert "temp" not in {item["name"] for item in skills.list_skills()}


def test_skill_write_without_a_path_asks_for_approval_then_saves(tmp_path: Path) -> None:
    skills = service(tmp_path)
    spec = make_skill_write_tool(skills)
    registry = ToolRegistry()
    registry.register(spec)
    policy = EffectPolicy(workspace=tmp_path)
    arguments = {"name": "mlst-reading", "description": "d", "body": "# b"}

    verdict = policy.check(spec, arguments)
    assert verdict.action is PolicyAction.ASK

    approved: list[str] = []

    def approve(decided, verdict):
        approved.append(decided.tool)
        return {"call_id": decided.tool_call_id, "tool": decided.tool}

    with pytest.raises(ApprovalRequired):
        run_loop(
            decide=lambda observations: ModelDecision(
                thought="save",
                tool="skill_write",
                arguments=arguments,
                tool_call_id="call_1",
            ),
            registry=registry,
            budget=Budget(max_steps=5),
            policy=policy,
            on_approval=approve,
        )
    assert approved == ["skill_write"]

    # the approval resume executes the pending call once (loop.py)
    result = ToolDispatcher().run(spec, arguments)
    assert result.ok
    assert (tmp_path / "user" / "mlst-reading" / "SKILL.md").exists()
