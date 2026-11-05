"""Session-level profiling wiring (docs/agent-auto.md §3.1-3.3)."""

from __future__ import annotations

import gzip
from pathlib import Path

from loom.core.config import LoomConfig
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore


def write_pair(root: Path, sample: str = "S1", reads: int = 600) -> None:
    for mate in (1, 2):
        text = "".join(f"@r{index}/{mate}\nACGTACGTAC\n+\nIIIIIIIIII\n" for index in range(reads))
        (root / f"{sample}_R{mate}.fastq.gz").write_bytes(gzip.compress(text.encode("utf-8")))


def make_service(tmp_path: Path, *, profiling: bool = True, agent_mode: str = "auto"):
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        artifact_root=str(tmp_path / "runs"),
        agent_profiling=profiling,
        agent_mode=agent_mode,
    )
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    return config, store, service


def seed_session(store: SessionStore, tmp_path: Path, agent_mode: str = "auto") -> str:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    write_pair(data)
    store.create_session(
        "s1",
        source="test",
        task_text="wgs full cycle",
        data_dir=str(data),
        mode="explore",
        agent_mode=agent_mode,
    )
    return str(data)


def test_profile_writes_fact_journal_event_and_artifacts(tmp_path: Path) -> None:
    _, store, service = make_service(tmp_path)
    seed_session(store, tmp_path)
    try:
        report = service._profile("s1")
    finally:
        service.shutdown()

    assert report is not None
    assert store.get_fact("s1", "data_profile") is not None
    rows = store.decisions("s1")
    assert [row["action"] for row in rows] == ["profile"]
    assert rows[0]["artifacts"]
    kinds = [event["kind"] for event in store.get_events("s1")]
    assert "profile_report" in kinds


def test_profiling_is_off_by_default(tmp_path: Path) -> None:
    _, store, service = make_service(tmp_path, profiling=False)
    seed_session(store, tmp_path)
    try:
        report = service._profile("s1")
    finally:
        service.shutdown()

    assert report is None
    assert store.get_fact("s1", "data_profile") is None
    assert store.decisions("s1") == []


def test_manual_mode_pauses_before_the_graph(tmp_path: Path) -> None:
    _, store, service = make_service(tmp_path)
    seed_session(store, tmp_path, agent_mode="manual")
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "waiting_hitl"
    pending = store.get_pending("s1")
    assert pending is not None and pending["type"] == "profile_report"


def test_auto_mode_does_not_pause(tmp_path: Path, monkeypatch) -> None:
    _, store, service = make_service(tmp_path, agent_mode="auto")
    seed_session(store, tmp_path)

    def boom(*args, **kwargs):
        raise ValueError("graph must not start in this test")

    monkeypatch.setattr(service, "_load_context", boom)
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    assert store.get_fact("s1", "profile_report") is not None
    assert "profile_report" in [event["kind"] for event in store.get_events("s1")]
    pending = store.get_pending("s1")
    assert pending is None
    session = store.get_session("s1")
    assert session is not None and session["status"] == "failed"


def test_profile_is_idempotent_after_approval(tmp_path: Path, monkeypatch) -> None:
    """Approving the report re-enters start: profiling must not run twice."""
    _, store, service = make_service(tmp_path)
    seed_session(store, tmp_path, agent_mode="manual")
    try:
        service._execute_inner("s1", "start")
        assert store.get_pending("s1") is not None
        monkeypatch.setattr(
            service, "_load_context", lambda *args: (_ for _ in ()).throw(ValueError("graph"))
        )
        service.approve("s1", "profile_report")
        service.wait("s1", timeout=5)
    finally:
        service.shutdown()

    assert [row["action"] for row in store.decisions("s1")].count("profile") == 1
