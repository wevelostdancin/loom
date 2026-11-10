"""Skills policy: pinned/required, per-session toggles, the effective view."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.agent.skills import SkillRegistry
from loom.agent.skills_service import SkillError, SkillsService, overrides_from_store
from loom.core.config import LoomConfig
from loom.server.api import create_app


def _skill(root: Path, name: str, **fields: str) -> None:
    folder = root / name
    folder.mkdir(parents=True)
    rows = {"name": name, "description": f"{name} skill", "when": "always", "version": "1"}
    rows.update(fields)
    front = "\n".join(f"{key}: {value}" for key, value in rows.items())
    (folder / "SKILL.md").write_text(f"---\n{front}\n---\n# body of {name}\n", encoding="utf-8")


def _service(tmp_path: Path) -> SkillsService:
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    for name in ("alpha", "beta", "gamma"):
        _skill(bundled, name, category="qc" if name == "alpha" else "general")
    return SkillsService(
        bundled_root=bundled,
        user_root=tmp_path / "user",
        state_path=tmp_path / "state.json",
        pipelines={"fastq-qc-local"},
    )


class _FakeStore:
    """The two fact methods the session overrides need."""

    def __init__(self) -> None:
        self.facts: dict[tuple[str, str], dict] = {}

    def get_fact(self, session_id: str, kind: str) -> dict | None:
        return self.facts.get((session_id, kind))

    def set_fact(self, session_id: str, kind: str, payload: dict) -> None:
        self.facts[(session_id, kind)] = payload


def test_category_is_read_from_the_frontmatter(tmp_path: Path) -> None:
    skills = _service(tmp_path)
    listed = {item["name"]: item for item in skills.list_skills()}
    assert listed["alpha"]["category"] == "qc"
    assert listed["beta"]["category"] == "general"


def test_registry_required_wins_over_disabled_and_overrides(tmp_path: Path) -> None:
    skills = _service(tmp_path)
    skills.set_policy("alpha", required=True)
    skills.set_policy("beta", enabled=False)

    registry = SkillRegistry(
        tmp_path / "bundled",
        pipelines={"fastq-qc-local"},
        disabled={"alpha", "beta"},
        required={"alpha"},
        overrides={"on": ["beta"], "off": []},
    )
    assert registry.effective_enabled("alpha") is True
    assert registry.effective_enabled("beta") is True
    # gamma was never disabled: the required skill and the override both stay on.
    assert [item["name"] for item in registry.catalog()] == ["alpha", "beta", "gamma"]


def test_pinning_enables_and_disabling_clears_the_pin(tmp_path: Path) -> None:
    skills = _service(tmp_path)
    skills.set_policy("beta", enabled=False)
    detail, action = skills.set_policy("beta", pinned=True)
    assert action == "skill.pin"
    assert detail["pinned"] is True and detail["enabled"] is True

    detail, action = skills.set_policy("beta", enabled=False)
    assert action == "skill.disable"
    assert detail["pinned"] is False and detail["enabled"] is False


def test_required_cannot_be_disabled_or_unpinned(tmp_path: Path) -> None:
    skills = _service(tmp_path)
    detail, action = skills.set_policy("alpha", required=True)
    assert action == "skill.require"
    assert detail["required"] is True and detail["pinned"] is True and detail["enabled"] is True

    with pytest.raises(SkillError) as disabled:
        skills.set_policy("alpha", enabled=False)
    assert disabled.value.status == 409

    with pytest.raises(SkillError) as unpinned:
        skills.set_policy("alpha", pinned=False)
    assert unpinned.value.status == 409

    cleared, action = skills.set_policy("alpha", required=False)
    assert action == "skill.unrequire"
    assert cleared["required"] is False and cleared["pinned"] is True


def test_a_hand_edited_state_file_cannot_disable_a_required_skill(tmp_path: Path) -> None:
    skills = _service(tmp_path)
    skills.state_path.write_text(
        '{"disabled": ["alpha"], "pinned": [], "required": ["alpha"]}', encoding="utf-8"
    )
    listed = {item["name"]: item for item in skills.list_skills()}
    assert listed["alpha"]["enabled"] is True
    assert [item["name"] for item in skills.registry().catalog()] == ["alpha", "beta", "gamma"]


def test_session_override_off_then_reset(tmp_path: Path) -> None:
    skills = _service(tmp_path)
    store = _FakeStore()

    rows = {row["name"]: row for row in skills.list_session_skills("s1", store)}
    assert rows["alpha"]["effective_enabled"] is True
    assert rows["alpha"]["session_override"] is None

    off = skills.set_session_enabled("s1", store, "alpha", False)
    assert off["effective_enabled"] is False and off["session_override"] == "off"
    assert "alpha" not in [
        item["name"]
        for item in skills.registry(overrides=overrides_from_store(store, "s1")).catalog()
    ]

    back = skills.set_session_enabled("s1", store, "alpha", True)
    assert back["effective_enabled"] is True and back["session_override"] is None


def test_session_can_enable_a_globally_disabled_skill(tmp_path: Path) -> None:
    skills = _service(tmp_path)
    skills.set_policy("beta", enabled=False)
    store = _FakeStore()

    on = skills.set_session_enabled("s1", store, "beta", True)
    assert on["effective_enabled"] is True and on["session_override"] == "on"
    assert "beta" in [
        item["name"]
        for item in skills.registry(overrides=overrides_from_store(store, "s1")).catalog()
    ]


def test_a_required_skill_cannot_be_turned_off_in_a_session(tmp_path: Path) -> None:
    skills = _service(tmp_path)
    skills.set_policy("alpha", required=True)
    with pytest.raises(SkillError) as exc:
        skills.set_session_enabled("s1", _FakeStore(), "alpha", False)
    assert exc.value.status == 409


def test_unknown_skill_and_empty_policy_are_errors(tmp_path: Path) -> None:
    skills = _service(tmp_path)
    with pytest.raises(KeyError):
        skills.set_policy("nope", enabled=False)
    with pytest.raises(SkillError):
        skills.set_policy("alpha")


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        skills_path=str(tmp_path / "bundled"),
        user_skills_path=str(tmp_path / "user"),
        skills_state_path=str(tmp_path / "skills.json"),
    )
    return TestClient(create_app(config))


def _make_skill(client: TestClient) -> None:
    created = client.post(
        "/skills",
        json={"name": "my-qc", "description": "QC", "category": "qc", "body": "# steps"},
    )
    assert created.status_code == 201, created.text
    assert created.json()["category"] == "qc"


def test_api_policy_flags_and_required_guard(client: TestClient) -> None:
    _make_skill(client)
    pinned = client.patch("/skills/my-qc", json={"pinned": True})
    assert pinned.status_code == 200 and pinned.json()["pinned"] is True

    required = client.patch("/skills/my-qc", json={"required": True})
    assert required.status_code == 200 and required.json()["required"] is True

    refused = client.patch("/skills/my-qc", json={"enabled": False})
    assert refused.status_code == 409

    empty = client.patch("/skills/my-qc", json={})
    assert empty.status_code == 422


def test_api_session_skills_roundtrip(client: TestClient) -> None:
    _make_skill(client)
    store = client.app.state.store
    store.create_session("s1", source="interactive", task_text="task", mode="explore")

    listed = client.get("/sessions/s1/skills")
    assert listed.status_code == 200
    rows = {row["name"]: row for row in listed.json()["skills"]}
    assert rows["my-qc"]["effective_enabled"] is True

    toggled = client.patch("/sessions/s1/skills/my-qc", json={"enabled": False})
    assert toggled.status_code == 200
    assert toggled.json()["effective_enabled"] is False
    assert toggled.json()["session_override"] == "off"

    assert client.patch("/sessions/nope/skills/my-qc", json={"enabled": False}).status_code == 404
    assert client.patch("/sessions/s1/skills/nope", json={"enabled": False}).status_code == 404
