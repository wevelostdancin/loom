"""One runtime: the stored marker and the planned-session decision (A4).

Every new session is created on the one runtime. The legacy ``graph`` marker
of a stored row is migrated to ``agent`` on open, and a manifest that names an
explicit pipeline or a chain selects the deterministic driver while anything
else runs the agent loop.
"""

from __future__ import annotations

import sqlite3

from loom.server.runner_service import SessionRunnerService
from loom.server.store import SESSION_RUNTIMES, SessionStore
from tests.support.fake_step_runner import analysis_yaml, graph_config


def test_the_only_runtime_is_agent() -> None:
    assert frozenset({"agent"}) == SESSION_RUNTIMES


def test_a_new_session_records_the_agent_runtime(tmp_path) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        store.create_session("s1", source="interactive")
        assert store.get_session("s1")["runtime"] == "agent"
    finally:
        store.close()


def test_a_stored_graph_row_is_migrated_to_agent(tmp_path) -> None:
    """A pre-existing ``graph`` row cannot route into a removed runtime."""
    path = str(tmp_path / "loom.db")
    store = SessionStore(path)
    try:
        store.create_session("s1", source="interactive")
    finally:
        store.close()
    # Simulate a database written by the release that still had the graph:
    # that release stopped at schema version 2, so the v3 runtime migration
    # (and every later one) must still run on open. Pinning the version to
    # SCHEMA_VERSION - 1 would silently stop testing this once a v4 exists.
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE sessions SET runtime = 'graph' WHERE session_id = 's1'")
        conn.execute("UPDATE schema_version SET version = 2 WHERE id = 1")
        conn.commit()

    reopened = SessionStore(path)
    try:
        assert reopened.get_session("s1")["runtime"] == "agent"
    finally:
        reopened.close()


def test_an_explicit_pipeline_is_a_planned_session(tmp_path) -> None:
    manifest = analysis_yaml(None, session="s", pipeline="rnaseq-de-rice")
    assert SessionRunnerService._planned_session({"analysis_yaml": manifest}) is True


def test_a_chain_is_a_planned_session(tmp_path) -> None:
    manifest = "schema_version: 1\nchain: demo\nsession: s\ninputs: {}\nfollow_up: null\n"
    assert SessionRunnerService._planned_session({"analysis_yaml": manifest}) is True


def test_a_pipeline_null_manifest_is_a_conversation(tmp_path) -> None:
    manifest = analysis_yaml(None, session="s", pipeline="")
    assert SessionRunnerService._planned_session({"analysis_yaml": manifest}) is False


def test_a_text_only_session_is_a_conversation(tmp_path) -> None:
    assert SessionRunnerService._planned_session({"task_text": "hello"}) is False


def test_an_invalid_manifest_is_not_planned(tmp_path) -> None:
    assert SessionRunnerService._planned_session({"analysis_yaml": "not: [valid"}) is False


def test_a_planned_session_refuses_a_conversation_follow_up(tmp_path) -> None:
    config = graph_config(tmp_path)
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    try:
        manifest = analysis_yaml(None, session="s", pipeline="rnaseq-de-rice")
        store.create_session("s1", source="interactive", analysis_yaml=manifest)
        store.update_status("s1", "done")
        try:
            service.continue_session("s1", "another question")
        except ValueError as exc:
            assert "planned session" in str(exc)
        else:
            raise AssertionError("a planned session must not accept a follow-up turn")
    finally:
        service.shutdown(wait=False)
        store.close()
