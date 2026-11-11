"""Approval timeout: a gate nobody answers is closed, visibly, never silently.

A real Explore session parked in ``waiting_hitl`` on an effect approval was
never resolved: the drive never resumed and the operator never learned that the
question had died. The sweep closes only the two gates whose rejection the model
can work around (an effect approval and its own question), publishes a warning
event plus an audit row, and resumes the drive with a denial or a decline.

No test sleeps: the sweep takes an explicit ``now``.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from loom.core.config import LoomConfig
from loom.execution.recovery import INTERRUPTED_RUN, VERIFIED_WITHOUT_EXIT_CODE
from loom.queue.worker import worker_loop
from tests.test_runner_service import make_service

#: The comment the platform records when it closes an expired gate.
TIMEOUT_COMMENT = "истёк таймаут ожидания оператора"

#: A clock well past the default 30-minute timeout.
AFTER_TIMEOUT_S = 31 * 60


def _park(store, session_id: str, hitl_type: str, content: dict | None = None) -> None:
    """Create a session parked in waiting_hitl on one pending gate."""
    store.create_session(session_id, source="test", runtime="agent")
    store.update_status(session_id, "waiting_hitl")
    store.set_pending(session_id, hitl_type, json.dumps(content or {}))


def _effect_approval() -> dict:
    return {"call_id": "call_1", "tool": "write_file", "arguments": {"path": "out.txt"}}


def _warnings(service, session_id: str) -> list:
    return [event for event in service.events.replay(session_id) if event.kind == "warning"]


# -- config ------------------------------------------------------------------


def test_the_approval_timeout_defaults_to_30_minutes(monkeypatch) -> None:
    monkeypatch.delenv("LOOM_AGENT_APPROVAL_TIMEOUT_MIN", raising=False)

    config = LoomConfig()

    assert config.agent_approval_timeout_minutes == 30
    assert config.to_dict()["agent_approval_timeout_minutes"] == 30


def test_the_timeout_is_configurable_and_zero_disables_it(monkeypatch) -> None:
    for raw, expected in (("5", 5), ("0", 0), ("-3", 0)):
        monkeypatch.setenv("LOOM_AGENT_APPROVAL_TIMEOUT_MIN", raw)
        assert LoomConfig().agent_approval_timeout_minutes == expected, raw


# -- expiry ------------------------------------------------------------------


def test_a_stale_effect_approval_is_declined_and_the_drive_resumes(tmp_path: Path) -> None:
    _config, store, service, *_ = make_service(tmp_path)
    _park(store, "s1", "effect_approval", _effect_approval())
    submitted: list[tuple] = []
    service._submit = lambda *args, **kwargs: submitted.append(args)  # type: ignore[method-assign]

    expired = service.expire_stale_pending(now=time.time() + AFTER_TIMEOUT_S)

    assert expired == [("s1", "effect_approval")]
    # The normal reject path ran: a denial the model can work around, and the
    # drive was submitted again instead of staying parked.
    stored = store.get_fact("s1", "effect_approval")
    assert stored["decision"] == "reject"
    assert stored["comment"] == TIMEOUT_COMMENT
    assert store.get_pending("s1") is None
    assert store.get_session("s1")["status"] == "running"
    assert submitted and submitted[0][0] == "s1"

    warnings = _warnings(service, "s1")
    assert warnings and warnings[-1].payload["code"] == "approval_timeout"
    assert warnings[-1].payload["type"] == "effect_approval"
    assert warnings[-1].payload["session_id"] == "s1"
    audit = store.list_audit(session_id="s1")
    assert audit[0]["action"] == "session.approval_timeout"
    assert "effect_approval" in audit[0]["detail"]


def test_a_stale_agent_question_is_declined_and_the_drive_resumes(tmp_path: Path) -> None:
    _config, store, service, *_ = make_service(tmp_path)
    _park(
        store,
        "s1",
        "agent_question",
        {"call_id": "call_2", "questions": [{"id": "q1", "question": "which reference?"}]},
    )
    submitted: list[tuple] = []
    service._submit = lambda *args, **kwargs: submitted.append(args)  # type: ignore[method-assign]

    expired = service.expire_stale_pending(now=time.time() + AFTER_TIMEOUT_S)

    assert expired == [("s1", "agent_question")]
    answer = store.get_fact("s1", "agent_answer")
    assert answer["declined"] is True
    assert answer["comment"] == TIMEOUT_COMMENT
    assert answer["call_id"] == "call_2"
    assert store.get_pending("s1") is None
    assert store.get_session("s1")["status"] == "running"
    assert submitted and submitted[0][0] == "s1"
    assert _warnings(service, "s1")[-1].payload["type"] == "agent_question"


def test_a_fresh_gate_is_untouched(tmp_path: Path) -> None:
    _config, store, service, *_ = make_service(tmp_path)
    _park(store, "s1", "effect_approval", _effect_approval())

    expired = service.expire_stale_pending(now=time.time())

    assert expired == []
    assert store.get_pending("s1")["type"] == "effect_approval"
    assert store.get_session("s1")["status"] == "waiting_hitl"
    assert _warnings(service, "s1") == []
    assert store.list_audit(session_id="s1") == []


@pytest.mark.parametrize(
    "hitl_type",
    [INTERRUPTED_RUN, VERIFIED_WITHOUT_EXIT_CODE, "qc_gate", "admission"],
)
def test_a_recovery_gate_is_never_expired(tmp_path: Path, hitl_type: str) -> None:
    """A recovery gate records a durable unknown: only a human settles it."""
    _config, store, service, *_ = make_service(tmp_path)
    _park(store, "s1", hitl_type, {"run_id": "run-1"})

    expired = service.expire_stale_pending(now=time.time() + 10 * AFTER_TIMEOUT_S)

    assert expired == []
    assert store.get_pending("s1")["type"] == hitl_type
    assert store.get_session("s1")["status"] == "waiting_hitl"
    assert _warnings(service, "s1") == []


def test_timeout_zero_disables_the_sweep(tmp_path: Path) -> None:
    config, store, service, *_ = make_service(tmp_path)
    config.agent_approval_timeout_minutes = 0
    _park(store, "s1", "effect_approval", _effect_approval())

    assert service.expire_stale_pending(now=time.time() + 10 * AFTER_TIMEOUT_S) == []

    assert store.get_pending("s1")["type"] == "effect_approval"
    assert store.get_session("s1")["status"] == "waiting_hitl"


def test_one_failing_session_does_not_stop_the_sweep(tmp_path: Path) -> None:
    _config, store, service, *_ = make_service(tmp_path)
    _park(store, "broken", "effect_approval", _effect_approval())
    _park(store, "ok", "effect_approval", _effect_approval())
    # No drive in this test: the sweep's own behaviour is what is under test.
    service._submit = lambda *args, **kwargs: None  # type: ignore[method-assign]
    real_reject = service.reject

    def flaky_reject(session_id: str, hitl_type: str, comment: str) -> None:
        if session_id == "broken":
            raise RuntimeError("store is down")
        real_reject(session_id, hitl_type, comment)

    service.reject = flaky_reject  # type: ignore[method-assign]

    expired = service.expire_stale_pending(now=time.time() + AFTER_TIMEOUT_S)

    assert expired == [("ok", "effect_approval")]
    assert store.get_session("ok")["status"] == "running"
    # The failing gate stays where it was: it is still the operator's to answer.
    assert store.get_pending("broken")["type"] == "effect_approval"
    assert store.get_session("broken")["status"] == "waiting_hitl"


# -- worker wiring -----------------------------------------------------------


class _SweepService:
    """Minimal service double: only the two worker hooks exist."""

    def __init__(self, sweep, stop_event: threading.Event) -> None:
        self._sweep = sweep
        self._stop = stop_event

    def resume_running_sessions(self) -> list[str]:
        return []

    def expire_stale_pending(self):
        try:
            return self._sweep()
        finally:
            self._stop.set()


def test_the_worker_sweeps_stale_gates(tmp_path: Path) -> None:
    config, store, _service, *_ = make_service(tmp_path)
    calls: list[int] = []
    stop_event = threading.Event()

    worker_loop(
        store,
        _SweepService(lambda: calls.append(1) or [], stop_event),  # type: ignore[arg-type]
        config,
        stop_event=stop_event,
        interval_s=0.01,
    )

    assert calls == [1]


def test_a_failing_sweep_never_kills_the_worker(tmp_path: Path) -> None:
    config, store, _service, *_ = make_service(tmp_path)
    stop_event = threading.Event()

    def boom() -> list[tuple[str, str]]:
        raise RuntimeError("store unavailable")

    worker_loop(
        store,
        _SweepService(boom, stop_event),  # type: ignore[arg-type]
        config,
        stop_event=stop_event,
        interval_s=0.01,
    )

    assert stop_event.is_set()
