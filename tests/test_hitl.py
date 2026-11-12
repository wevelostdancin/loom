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
