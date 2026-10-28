"""Pilot admission: snapshot facts and a terminal refusal before compute."""

from __future__ import annotations

import time

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from loom.core.config import LoomConfig
from loom.registry.loader import AnalysisSpec
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore
from tests.conftest import FakeLLM

FASTQ = "@read1\nACGTACGT\n+\nIIIIIIII\n"

ANALYSIS = AnalysisSpec.model_validate(
    {"schema_version": 1, "pipeline": "rnaseq-de-rice", "session": "s", "inputs": {}}
)


def make_service(tmp_path, *, admission: bool):
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        pilot_admission=admission,
        explore_requires_pipeline_approval=False,
    )
    store = SessionStore(config.db_path)
    calls: list[dict] = []

    def runner_fn(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})
        raise AssertionError("the pipeline must not be launched for a refused session")

    service = SessionRunnerService(
        store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>done</solution>")]),
        runner_fn=runner_fn,
    )
    return config, store, service, calls


def create_session(store: SessionStore, session_id: str, data_dir, *, mode: str = "explore"):
    store.create_session(
        session_id,
        source="interactive",
        task_text="E. coli WGS",
        mode=mode,
        data_dir=str(data_dir) if data_dir is not None else None,
    )
    return store.get_session(session_id)


def wait_status(store: SessionStore, session_id: str, statuses: set[str], timeout: float = 10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        session = store.get_session(session_id) or {}
        if session.get("status") in statuses:
            return session["status"]
        time.sleep(0.02)
    raise AssertionError(f"status never reached {statuses}")


def write_pair(dataset) -> None:
    (dataset / "S1_R1.fastq").write_text(FASTQ, encoding="utf-8")
    (dataset / "S1_R2.fastq").write_text(FASTQ, encoding="utf-8")


def test_a_folder_without_reads_is_refused_before_any_compute(tmp_path) -> None:
    config, store, service, calls = make_service(tmp_path, admission=True)
    dataset = tmp_path / "empty"
    dataset.mkdir()
    (dataset / "notes.txt").write_text("nothing here", encoding="utf-8")
    create_session(store, "sess-refused-1", dataset)

    service.start_session("sess-refused-1", ANALYSIS)

    assert wait_status(store, "sess-refused-1", {"refused"}) == "refused"
    assert calls == []

    snapshot = store.get_fact("sess-refused-1", "snapshot")
    profile = store.get_fact("sess-refused-1", "data_profile")
    decision = store.get_fact("sess-refused-1", "decision")
    assert snapshot is not None and profile is not None and decision is not None
    assert decision["action"] == "refuse"
    assert decision["blocked_on"] == "no_reads"
    assert decision["snapshot_id"] == snapshot["snapshot_id"]

    terminal = [event for event in service.events.replay("sess-refused-1") if event.kind == "done"]
    assert terminal and terminal[-1].payload["status"] == "refused"

    client = TestClient(create_app(config, service=service))
    report = client.get("/sessions/sess-refused-1/report/explore")
    assert report.status_code == 200
    assert "action: refuse" in report.text
    assert "no FASTQ reads" in report.text


def test_a_refusal_is_not_recorded_as_a_failure(tmp_path) -> None:
    _config, store, service, _calls = make_service(tmp_path, admission=True)
    dataset = tmp_path / "empty"
    dataset.mkdir()
    create_session(store, "sess-refused-2", dataset)

    service.start_session("sess-refused-2", ANALYSIS)
    wait_status(store, "sess-refused-2", {"refused"})

    assert store.list_sessions(status="failed") == []
    assert [row["session_id"] for row in store.list_sessions(status="refused")] == [
        "sess-refused-2"
    ]


def test_a_healthy_folder_is_admitted_and_records_facts(tmp_path) -> None:
    _config, store, service, _calls = make_service(tmp_path, admission=True)
    dataset = tmp_path / "healthy"
    dataset.mkdir()
    write_pair(dataset)
    session = create_session(store, "sess-healthy", dataset)

    assert service._admit("sess-healthy", session) is True

    snapshot = store.get_fact("sess-healthy", "snapshot")
    assert snapshot is not None and snapshot["sample_ids"] == ["S1"]
    assert store.get_fact("sess-healthy", "data_profile") is not None
    assert store.get_fact("sess-healthy", "decision") is None


def test_admission_is_off_by_default(tmp_path) -> None:
    _config, store, service, _calls = make_service(tmp_path, admission=False)
    dataset = tmp_path / "empty"
    dataset.mkdir()
    session = create_session(store, "sess-off", dataset)

    assert service._admit("sess-off", session) is True
    assert store.get_facts("sess-off") == {}


def test_reproduce_sessions_skip_admission(tmp_path) -> None:
    _config, store, service, _calls = make_service(tmp_path, admission=True)
    dataset = tmp_path / "empty"
    dataset.mkdir()
    session = create_session(store, "sess-repro", dataset, mode="reproduce")

    assert service._admit("sess-repro", session) is True
    assert store.get_facts("sess-repro") == {}


def test_sessions_without_a_data_dir_skip_admission(tmp_path) -> None:
    _config, store, service, _calls = make_service(tmp_path, admission=True)
    session = create_session(store, "sess-nodir", None)

    assert service._admit("sess-nodir", session) is True
    assert store.get_facts("sess-nodir") == {}
