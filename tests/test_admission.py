"""Pilot admission: snapshot facts and a terminal refusal before compute."""

from __future__ import annotations

import json
import time

import pytest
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

    class RefusingRunner:
        """StepRunner that records (and fails) any launch attempt."""

        def run(self, step, inputs, token, *, run_id, work_dir):
            calls.append({"step": step.id, "run_id": run_id})
            raise AssertionError("the pipeline must not be launched for a refused session")

    service = SessionRunnerService(
        store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>done</solution>")]),
        step_runner=RefusingRunner(),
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


def write_two_pairs(dataset) -> None:
    for sample in ("A", "B"):
        (dataset / f"{sample}_R1.fastq").write_text(FASTQ, encoding="utf-8")
        (dataset / f"{sample}_R2.fastq").write_text(FASTQ, encoding="utf-8")


def write_mixed_layout(dataset) -> None:
    """One sample as a pair plus a single-end file: a real admission ambiguity."""
    write_pair(dataset)
    (dataset / "S1.fastq").write_text(FASTQ, encoding="utf-8")


def test_several_samples_pass_admission_without_asking(tmp_path) -> None:
    """A cohort is the normal shape of an experiment, not an ambiguity.

    The single-isolate rule belonged to the pilot: it stopped every RNA-seq
    comparison and every set of isolates for a human who could only delete
    files. Several samples now proceed, and the profile carries the count.
    """
    _config, store, service, calls = make_service(tmp_path, admission=True)
    dataset = tmp_path / "multi"
    dataset.mkdir()
    write_two_pairs(dataset)
    create_session(store, "sess-cohort", dataset)
    store.update_status("sess-cohort", "running")

    assert service._admit("sess-cohort", store.get_session("sess-cohort")) is True

    assert store.get_pending("sess-cohort") is None
    assert store.get_session("sess-cohort")["status"] == "running"
    events = [e for e in service.events.replay("sess-cohort") if e.kind == "hitl_pending"]
    assert events == []
    assert calls == []


def test_approving_an_admission_ask_rechecks_the_folder(tmp_path) -> None:
    _config, store, service, calls = make_service(tmp_path, admission=True)
    dataset = tmp_path / "mixed"
    dataset.mkdir()
    write_mixed_layout(dataset)
    create_session(store, "sess-ask-2", dataset)
    store.update_status("sess-ask-2", "running")
    assert service._admit("sess-ask-2", store.get_session("sess-ask-2")) is False

    pending = store.get_pending("sess-ask-2")
    assert pending is not None
    assert json.loads(pending["content"])["interaction_type"] == "correction"

    service.approve("sess-ask-2", "admission")

    # The folder was not fixed: the re-check pauses again instead of running.
    wait_status(store, "sess-ask-2", {"waiting_hitl"})
    pending = store.get_pending("sess-ask-2")
    assert pending is not None and pending["type"] == "admission"
    assert calls == []


def test_rejecting_an_admission_ask_refuses_the_session(tmp_path) -> None:
    _config, store, service, calls = make_service(tmp_path, admission=True)
    dataset = tmp_path / "mixed"
    dataset.mkdir()
    write_mixed_layout(dataset)
    create_session(store, "sess-ask-3", dataset)
    store.update_status("sess-ask-3", "running")
    assert service._admit("sess-ask-3", store.get_session("sess-ask-3")) is False

    service.reject("sess-ask-3", "admission", "not now")

    assert wait_status(store, "sess-ask-3", {"refused"}) == "refused"
    decision = store.get_fact("sess-ask-3", "decision")
    assert decision is not None and decision["blocked_on"] == "rejected_by_human"
    assert calls == []


def test_a_changed_input_is_detected_before_launch(tmp_path) -> None:
    from loom.server.runner_service import SnapshotChanged

    _config, store, service, _calls = make_service(tmp_path, admission=True)
    dataset = tmp_path / "healthy"
    dataset.mkdir()
    write_pair(dataset)
    session = create_session(store, "sess-recheck", dataset)
    assert service._admit("sess-recheck", session) is True
    assert service._verify_snapshot("sess-recheck") is None

    (dataset / "S1_R1.fastq").write_text(FASTQ + FASTQ, encoding="utf-8")

    with pytest.raises(SnapshotChanged) as caught:
        service._verify_snapshot("sess-recheck")
    decision = caught.value.decision
    assert decision.action.value == "refuse"
    assert decision.blocked_on == "snapshot_changed"


def test_a_changed_input_after_admission_refuses_the_graph_run(tmp_path, monkeypatch) -> None:
    """The snapshot re-check inside the plan executor must refuse the session.

    Task 6b fix: the check runs in the graph's step runner, so a session-level
    abort must escape the executor's "a runner must not take the plan down"
    handler. If it is swallowed there, the step becomes an interrupted run and
    the session pauses as `run_interrupted`: the refusal contract (decision
    fact `blocked_on=snapshot_changed`, `done: refused`, no launch) is lost.
    """
    import yaml

    from loom.registry.loader import AnalysisSpec
    from tests.support.fake_step_runner import FakeStepRunner, graph_config

    config = graph_config(tmp_path, pilot_admission=True, explore_requires_pipeline_approval=False)
    store = SessionStore(config.db_path)
    runner = FakeStepRunner(trace=True)
    service = SessionRunnerService(
        store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>done</solution>")]),
        step_runner=runner,
    )
    dataset = tmp_path / "healthy"
    dataset.mkdir()
    write_pair(dataset)
    (dataset / "samplesheet.csv").write_text(
        "sample,fastq_1,fastq_2\nS1,S1_R1.fastq,S1_R2.fastq\n", encoding="utf-8"
    )
    analysis_yaml = f"""schema_version: 1
pipeline: rnaseq-de-rice
session: sess-changed-graph
inputs:
  fastq_dir: {dataset}
  samplesheet: {dataset / "samplesheet.csv"}
reference:
  organism: Oryza_sativa
  assembly: IRGSP-1.0
  source: Ensembl Plants
  source_release: "release 59"
parameters:
  contrast: stress_vs_control
follow_up: null
"""
    session_id = "sess-changed-graph"
    store.create_session(
        session_id,
        source="interactive",
        task_text="E. coli WGS",
        mode="explore",
        data_dir=str(dataset),
        analysis_yaml=analysis_yaml,
    )
    analysis = AnalysisSpec.model_validate(yaml.safe_load(analysis_yaml))

    # Admission ran and recorded the snapshot; the drive start must not take a
    # second one — the change lands in the window between admission and launch
    # (a real race while the agent plans).
    assert service._admit(session_id, store.get_session(session_id)) is True
    monkeypatch.setattr(service, "_admit", lambda *_args, **_kwargs: True)
    (dataset / "S1_R1.fastq").write_text(FASTQ + FASTQ, encoding="utf-8")

    service.start_session(session_id, analysis)

    assert wait_status(store, session_id, {"refused", "waiting_hitl", "failed"}) == "refused"
    decision = store.get_fact(session_id, "decision")
    assert decision is not None
    assert decision["blocked_on"] == "snapshot_changed"
    # The pipeline never ran on the changed bytes.
    assert runner.calls == []
    terminal = [e for e in service.events.replay(session_id) if e.kind in {"done", "error"}]
    assert [e.kind for e in terminal] == ["done"]
    assert terminal[0].payload["status"] == "refused"


def test_a_changed_input_refuses_instead_of_failing(tmp_path) -> None:
    from loom.server.runner_service import SnapshotChanged

    _config, store, service, _calls = make_service(tmp_path, admission=True)
    store.create_session("sess-changed", source="interactive", mode="explore")
    store.update_status("sess-changed", "running")

    service._fail_session("sess-changed", SnapshotChanged(["S1_R1.fastq"], "snap-1"))

    assert store.get_session("sess-changed")["status"] == "refused"
    decision = store.get_fact("sess-changed", "decision")
    assert decision is not None and decision["blocked_on"] == "snapshot_changed"
    events = [e for e in service.events.replay("sess-changed") if e.kind in {"done", "error"}]
    assert [e.kind for e in events] == ["done"]
