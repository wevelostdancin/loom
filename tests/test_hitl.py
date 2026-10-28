"""HITL interaction kinds: approval / choice / correction (pilot D10, B6)."""

from __future__ import annotations

import json
from typing import ClassVar

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.core.config import LoomConfig
from loom.core.hitl import InteractionType, interaction_type_for, pending_payload
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    return TestClient(create_app(config))


def test_every_known_hitl_type_has_an_interaction_kind() -> None:
    assert interaction_type_for("pipeline_choice") is InteractionType.CHOICE
    assert interaction_type_for("admission") is InteractionType.APPROVAL
    assert interaction_type_for("plan") is InteractionType.APPROVAL
    assert interaction_type_for("params") is InteractionType.APPROVAL
    assert interaction_type_for("conclusion") is InteractionType.APPROVAL
    assert interaction_type_for("qc_gate") is InteractionType.CORRECTION
    assert interaction_type_for("manual_review") is InteractionType.CORRECTION


def test_an_unknown_hitl_type_defaults_to_approval() -> None:
    assert interaction_type_for("something_new") is InteractionType.APPROVAL


def test_the_pending_payload_carries_the_interaction_kind() -> None:
    payload = pending_payload("pipeline_choice", {"candidates": ["bacass"]})

    assert payload == {
        "type": "pipeline_choice",
        "interaction_type": "choice",
        "content": {"candidates": ["bacass"]},
    }
    assert pending_payload("plan", None)["content"] == {}


def test_the_pending_endpoint_exposes_the_interaction_kind(client: TestClient) -> None:
    store = client.app.state.store
    store.create_session("s1", source="interactive")
    store.set_pending("s1", "qc_gate", json.dumps({"verdict": "warn"}))
    store.update_status("s1", "waiting_hitl")

    response = client.get("/sessions/s1/pending")

    assert response.status_code == 200
    pending = response.json()["pending"]
    assert pending["type"] == "qc_gate"
    assert pending["interaction_type"] == "correction"
    assert pending["content"] == {"verdict": "warn"}


def test_the_sse_event_carries_the_interaction_kind(tmp_path) -> None:
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    store.create_session("s1", source="interactive")

    class _Snapshot:
        values: ClassVar[dict] = {
            "hitl_pending": {"type": "manual_review", "content": {"reason": "x"}}
        }
        next: ClassVar[tuple[str, ...]] = ("approve_manual_review",)

    service._record_hitl("s1", _Snapshot())

    events = [event for event in service.events.replay("s1") if event.kind == "hitl_pending"]
    assert len(events) == 1
    assert events[0].payload["interaction_type"] == "correction"
    assert events[0].payload["type"] == "manual_review"
    assert store.get_pending("s1")["type"] == "manual_review"


def test_the_hitl_inbox_exposes_the_interaction_kind(tmp_path) -> None:
    from loom.pilot.hitl import inbox_items

    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    store = SessionStore(config.db_path)
    store.create_session("s1", source="interactive")
    store.set_pending("s1", "plan", json.dumps({"plan": "p"}))
    store.update_status("s1", "waiting_hitl")

    items = inbox_items(store, config)

    assert items[0]["interaction_type"] == "approval"


def test_the_pending_kind_can_come_from_the_stored_content(client: TestClient) -> None:
    store = client.app.state.store
    store.create_session("s2", source="interactive")
    store.set_pending(
        "s2",
        "admission",
        json.dumps({"interaction_type": "choice", "decision": {"action": "ask"}}),
    )
    store.update_status("s2", "waiting_hitl")

    pending = client.get("/sessions/s2/pending").json()["pending"]

    assert pending["type"] == "admission"
    assert pending["interaction_type"] == "choice"


def test_the_hitl_inbox_kind_can_come_from_the_stored_content(tmp_path) -> None:
    from loom.pilot.hitl import inbox_items

    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    store = SessionStore(config.db_path)
    store.create_session("s3", source="interactive")
    store.set_pending("s3", "admission", json.dumps({"interaction_type": "correction"}))
    store.update_status("s3", "waiting_hitl")

    items = inbox_items(store, config)

    assert items[0]["interaction_type"] == "correction"
