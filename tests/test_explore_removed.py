"""Contract test: the Loom Explore research layer is gone (design 2026-12-15)."""

from __future__ import annotations

import importlib
import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.agent.policy import HITL_PROFILES
from loom.agent.tools.base import ToolRegistry
from loom.core.config import LoomConfig
from loom.server.api import create_app
from loom.server.runner_common import hitl_profile_name
from loom.store import SessionStore
from loom.store import schema as schema_module

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    return TestClient(create_app(config))


def test_explore_modules_are_gone() -> None:
    for name in (
        "loom.corpus",
        "loom.agent.tools.corpus",
        "loom.agent.tools.cite",
        "loom.agent.tools.promote",
        "loom.agent.research_state",
        "loom.agent.tools.sources",
    ):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(name)
    assert not (ROOT / "loom" / "corpus").exists()
    assert not (ROOT / "loom" / "agent" / "tools" / "sources").exists()


def test_data_first_intake_layer_is_kept() -> None:
    from loom.explore.models import DataProfile  # noqa: F401
    from loom.intake.profiling import profile_dataset  # noqa: F401


def test_corpus_api_routes_are_gone(client: TestClient) -> None:
    paths = {getattr(route, "path", "") for route in client.app.routes}
    assert not any(path.startswith("/corpus") for path in paths)
    assert "/sessions/{session_id}/corpus" not in paths
    assert "/sessions/{session_id}/topic" not in paths
    assert "/sessions/{session_id}/report/research" not in paths


def test_hitl_profiles_have_no_free_preset() -> None:
    assert set(HITL_PROFILES) == {"smart", "manual"}


def test_literature_tool_is_gone_from_the_network_registry() -> None:
    from loom.agent.tools.network import NetworkTools

    registry = ToolRegistry()
    NetworkTools().register(registry)
    names = set(registry.all())
    assert "literature" not in names
    assert {"ncbi", "uniprot", "ensembl", "pdb", "kegg", "web_fetch", "download"} <= names


def test_agent_mode_surface_is_gone() -> None:
    for name in ("AGENT_MODES", "AGENT_MODE_ALIASES", "MODE_HITL_PROFILES"):
        assert not hasattr(schema_module, name), name
    config = LoomConfig()
    for name in (
        "agent_mode",
        "explore_requires_pipeline_approval",
        "disk_budget_mb",
        "download_limit_mb",
    ):
        assert not hasattr(config, name), name


def test_fresh_database_has_no_corpus_tables(tmp_path: Path) -> None:
    store = SessionStore(str(tmp_path / "fresh.db"))
    try:
        names = {
            row[0]
            for row in store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger')"
            )
        }
    finally:
        store.close()
    assert not any(name.startswith("corpus") for name in names)


def test_an_old_database_with_corpus_tables_still_opens(tmp_path: Path) -> None:
    path = str(tmp_path / "old.db")
    store = SessionStore(path)
    with store._conn:
        store._conn.executescript(
            "CREATE TABLE corpus_entities (id TEXT PRIMARY KEY, payload TEXT);"
            "CREATE TABLE corpus_topics (id TEXT PRIMARY KEY, summary TEXT);"
        )
    store.close()
    reopened = SessionStore(path)
    try:
        assert reopened.get_session("nope") is None
    finally:
        reopened.close()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM corpus_entities").fetchone()[0] == 0


def test_legacy_explore_session_reads_as_smart(tmp_path: Path) -> None:
    store = SessionStore(str(tmp_path / "legacy.db"))
    try:
        store.create_session("legacy", source="interactive", task_text="old explore")
        columns = {row[1] for row in store._conn.execute("PRAGMA table_info(sessions)")}
        with store._conn:
            if "agent_mode" not in columns:
                store._conn.execute(
                    "ALTER TABLE sessions ADD COLUMN agent_mode TEXT NOT NULL DEFAULT 'auto'"
                )
            store._conn.execute(
                "UPDATE sessions SET agent_mode = ? WHERE session_id = ?", ("explore", "legacy")
            )
        assert hitl_profile_name(store, "legacy", store.get_session("legacy")) == "smart"
    finally:
        store.close()


def test_removed_corpus_routes_answer_json_404(client: TestClient) -> None:
    response = client.get("/corpus/topics")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")


def test_legacy_free_hitl_fact_reads_as_smart(tmp_path: Path) -> None:
    store = SessionStore(str(tmp_path / "legacy-free.db"))
    try:
        store.create_session("legacy", source="interactive", task_text="old explore")
        store.set_fact("legacy", "hitl_profile", {"profile": "free"})
        assert hitl_profile_name(store, "legacy", store.get_session("legacy")) == "smart"
    finally:
        store.close()


def test_bundled_skill_bodies_do_not_name_removed_tools() -> None:
    removed = ("literature", "corpus_add", "corpus_list", "corpus_update_hypothesis", "corpus_ref")
    for path in sorted((ROOT / "skills").rglob("SKILL.md")):
        body = path.read_text(encoding="utf-8").split("---", 2)[-1]
        for name in removed:
            assert not re.search(rf"\b{name}\b", body), f"{path}: removed tool {name!r}"
