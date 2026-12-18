"""HITL interaction kinds: approval / choice / correction (pilot D10, B6)."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.core.config import LoomConfig
from loom.core.hitl import InteractionType, interaction_type_for, pending_payload
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService
from loom.store import SessionStore


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    return TestClient(create_app(config))


def test_every_known_hitl_type_has_an_interaction_kind() -> None:
    # The four primitives: a question, an effect approval, run recovery and the
    # intake gate. A promotion approval is a proposal, not a pause.
    assert interaction_type_for("admission") is InteractionType.APPROVAL
    assert interaction_type_for("qc_gate") is InteractionType.CORRECTION
    assert interaction_type_for("manual_review") is InteractionType.CORRECTION
    assert interaction_type_for("interrupted_run") is InteractionType.CORRECTION
    assert interaction_type_for("verified_without_exit_code") is InteractionType.APPROVAL
    assert interaction_type_for("agent_question") is InteractionType.CHOICE


def test_an_unknown_hitl_type_defaults_to_approval() -> None:
    assert interaction_type_for("something_new") is InteractionType.APPROVAL


def test_the_pending_payload_carries_the_interaction_kind() -> None:
    payload = pending_payload("qc_gate", {"verdict": "warn"})

    assert payload == {
        "type": "qc_gate",
        "interaction_type": "correction",
        "content": {"verdict": "warn"},
    }
    # One type can ask for different things: admission may be a choice.
    choice = pending_payload("admission", {"decision": {}}, interaction_type="choice")
    assert choice["interaction_type"] == "choice"
    assert pending_payload("agent_question", None)["content"] == {}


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

    service._record_pending("s1", {"type": "manual_review", "content": {"reason": "x"}})

    events = [event for event in service.events.replay("s1") if event.kind == "hitl_pending"]
    assert len(events) == 1
    assert events[0].payload["interaction_type"] == "correction"
    assert events[0].payload["type"] == "manual_review"
    assert store.get_pending("s1")["type"] == "manual_review"


def test_the_hitl_inbox_exposes_the_interaction_kind(tmp_path) -> None:
    from loom.server.inbox import inbox_items

    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    store = SessionStore(config.db_path)
    store.create_session("s1", source="interactive")
    store.set_pending("s1", "plan", json.dumps({"plan": "p"}))
    store.update_status("s1", "waiting_hitl")

    items = inbox_items(store)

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
    from loom.server.inbox import inbox_items

    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    store = SessionStore(config.db_path)
    store.create_session("s3", source="interactive")
    store.set_pending("s3", "admission", json.dumps({"interaction_type": "correction"}))
    store.update_status("s3", "waiting_hitl")

    items = inbox_items(store)

    assert items[0]["interaction_type"] == "correction"


def test_take_pending_removes_and_returns_exactly_one_row(tmp_path) -> None:
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    store = SessionStore(config.db_path)
    store.set_pending("s1", "qc_gate", json.dumps({"verdict": "warn"}))
    store.set_pending("s2", "agent_question", "{}")

    taken = store.take_pending("s1")

    assert taken is not None and taken["type"] == "qc_gate"
    assert store.get_pending("s1") is None
    assert store.take_pending("s1") is None
    # Another session's gate is untouched.
    assert store.get_pending("s2")["type"] == "agent_question"


def test_resolve_gate_takes_the_row_atomically(tmp_path, monkeypatch) -> None:
    """A read-then-clear can delete a gate it never announced."""
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    store.create_session("s1", source="interactive")
    store.set_pending("s1", "qc_gate", "{}")
    store.update_status("s1", "waiting_hitl")

    def two_step(session_id: str) -> None:
        raise AssertionError("resolve must take the gate, not read then clear")

    monkeypatch.setattr(store, "clear_pending", two_step)

    service._resolve_gate("s1", "cancel")

    assert store.get_pending("s1") is None
    resolved = [event for event in service.events.replay("s1") if event.kind == "hitl_resolved"]
    assert [event.payload["decision"] for event in resolved] == ["cancel"]


def test_a_gate_created_after_the_take_is_neither_cleared_nor_announced(
    tmp_path, monkeypatch
) -> None:
    """The decision belongs to the row this call removed, never to a new one."""
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    store.create_session("s1", source="interactive")
    store.set_pending("s1", "qc_gate", "{}")
    store.update_status("s1", "waiting_hitl")
    real_take = store.take_pending

    def take_then_new(session_id: str):
        row = real_take(session_id)
        # Another writer creates a gate in the window after the take.
        store.set_pending(session_id, "agent_question", "{}")
        return row

    monkeypatch.setattr(store, "take_pending", take_then_new)

    service._resolve_gate("s1", "cancel")

    assert store.get_pending("s1")["type"] == "agent_question"
    resolved = [event for event in service.events.replay("s1") if event.kind == "hitl_resolved"]
    assert [event.payload["decision"] for event in resolved] == ["cancel"]


def test_a_taken_gate_is_never_announced_twice(tmp_path) -> None:
    """A duplicate decision on an already-resolved gate is journal noise."""
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    store.create_session("s1", source="interactive")
    store.set_pending("s1", "qc_gate", "{}")

    service._resolve_gate("s1", "approve")
    service._resolve_gate("s1", "approve")

    resolved = [event for event in service.events.replay("s1") if event.kind == "hitl_resolved"]
    assert [event.payload["decision"] for event in resolved] == ["approve"]


def test_approving_an_interrupted_run_resolves_the_gate_atomically(tmp_path, monkeypatch) -> None:
    """clear_pending + publish would announce a gate another path already took."""
    from types import SimpleNamespace

    import loom.server.manifest_driver as manifest_driver

    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    store.create_session("s1", source="interactive")
    store.set_pending("s1", "interrupted_run", json.dumps({"run_id": "r1"}))
    store.update_status("s1", "waiting_hitl")
    monkeypatch.setattr(service, "_owned_open_run", lambda session_id, run_id: record)
    monkeypatch.setattr(service, "_ledger", lambda: ledger)
    monkeypatch.setattr(service, "_submit", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        manifest_driver, "inspect_launch", lambda work_dir: SimpleNamespace(liveness="dead")
    )
    monkeypatch.setattr(manifest_driver, "clear_launch_record", lambda work_dir, force=False: True)

    def two_step(session_id: str) -> None:
        raise AssertionError("resolve must take the gate, not read then clear")

    monkeypatch.setattr(store, "clear_pending", two_step)
    record = SimpleNamespace(run_id="r1", work_dir=tmp_path)
    ledger = SimpleNamespace(finish=lambda *args, **kwargs: None)

    service._approve_interrupted_run("s1", store.get_pending("s1"), {})

    resolved = [event for event in service.events.replay("s1") if event.kind == "hitl_resolved"]
    assert [event.payload["decision"] for event in resolved] == ["approve"]
    assert store.get_pending("s1") is None


def test_cancelling_an_interrupted_run_resolves_the_gate_atomically(tmp_path, monkeypatch) -> None:
    """The cancel route of the same gate: take it, then announce it."""
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    store.create_session("s1", source="interactive")
    store.set_pending("s1", "interrupted_run", json.dumps({"run_id": "r1"}))
    store.update_status("s1", "waiting_hitl")
    monkeypatch.setattr(service, "cancel_run", lambda *args, **kwargs: None)
    monkeypatch.setattr(service, "_cleanup_session", lambda *args, **kwargs: None)

    def two_step(session_id: str) -> None:
        raise AssertionError("resolve must take the gate, not read then clear")

    monkeypatch.setattr(store, "clear_pending", two_step)

    service._cancel_hitl_run("s1", store.get_pending("s1"), "stop")

    resolved = [event for event in service.events.replay("s1") if event.kind == "hitl_resolved"]
    assert [event.payload["decision"] for event in resolved] == ["cancel"]
    assert store.get_pending("s1") is None


def test_cancel_does_not_wait_on_the_drive_session_lock(tmp_path, monkeypatch) -> None:
    """A running drive holds the session lock; cancel must still return at once.

    Regression: resolving the gate under the session lock made cancel wait for
    the drive to end, and the drain's _finish then discarded the recorded
    cancellation before the caller saw it.
    """
    import threading

    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    store.create_session("s1", source="interactive")
    store.set_pending("s1", "qc_gate", "{}")
    store.update_status("s1", "waiting_hitl")
    lock = service._session_lock("s1")
    seen: list[str] = []

    def resolve(session_id: str, decision: str) -> None:
        seen.append(decision)

    monkeypatch.setattr(service, "_resolve_gate", resolve)

    outcome: list[str] = []
    with lock:  # the drive runs and keeps the lock
        worker = threading.Thread(target=lambda: outcome.append(service.cancel_session("s1")))
        worker.start()
        worker.join(timeout=5)
        assert not worker.is_alive(), "cancel_session blocked on the drive's session lock"
    assert outcome == ["cancelled"]
    assert seen == ["cancel"]


def test_rewind_resolves_the_gate_under_the_session_lock(tmp_path, monkeypatch) -> None:
    from loom.agent.transcript import USER, TranscriptEntry, TranscriptStore

    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    store.create_session("s1", source="interactive", task_text="x", mode="explore", runtime="agent")
    store.update_status("s1", "done")
    TranscriptStore(store).append("s1", TranscriptEntry(role=USER, content="x"))
    lock = service._session_lock("s1")
    seen: list[tuple[str, bool]] = []

    def resolve(session_id: str, decision: str) -> None:
        seen.append((decision, lock.locked()))

    monkeypatch.setattr(service, "_resolve_gate", resolve)
    monkeypatch.setattr(service, "_submit", lambda *args, **kwargs: None)

    assert service.rewind_session("s1") == "running"
    assert seen == [("rewind", True)]
