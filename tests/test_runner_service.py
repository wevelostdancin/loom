"""WP2 tests: session runner service — e2e, HITL approve/reject, graceful restart.

Covers plan §2 WP2 acceptance: full cycle task → plan → params → run →
interpret → verdict with an explicit pipeline (no selector); approve/reject
through the API; server restart → resume from checkpoint WITHOUT a second
Nextflow process; session status transitions in every branch.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from loom.agent.loop import ModelDecision
from loom.core.config import LoomConfig
from loom.execution.ledger import RunLedger
from loom.provenance.artifacts import LocalStore
from loom.provenance.finalize import ProvenanceResult
from loom.queue.worker import run_once
from loom.registry.loader import AnalysisSpec
from loom.server.api import create_app
from loom.server.runner_service import (
    STATE_FACT,
    SessionRunnerService,
    _resolve_manifest_inputs,
)
from loom.store import SessionStore
from tests.conftest import FakeLLM
from tests.support.fake_step_runner import FakeStepRunner, graph_config, make_data_dir

ANALYSIS_YAML = """\
schema_version: 1
pipeline: rnaseq-de-rice
session: sess_wp2_test
inputs:
  fastq_dir: raw
  samplesheet: samplesheet.csv
reference:
  organism: Oryza_sativa
  assembly: IRGSP-1.0
  source: Ensembl Plants
  source_release: "release 59"
parameters:
  contrast: stress_vs_control
follow_up: null
"""


class FakeRunner(FakeStepRunner):
    """The shared fake StepRunner with the WP2 knobs this file needs.

    exit_code=1 makes every attempt fail; block=True makes an attempt wait
    until the test releases it (the restart and concurrency tests snapshot a
    run that is still in flight).
    """

    def __init__(self, exit_code: int = 0, block: bool = False) -> None:
        self.release = threading.Event()
        super().__init__(
            fail=frozenset({"rnaseq-de-rice"}) if exit_code else frozenset(),
            block=self.release if block else None,
            # Task 9: a verified success must leave its trace, or the graph
            # done gate (like the agent one) refuses done.
            trace=True,
        )


def test_plan_service_treats_manifest_dir_as_a_read_root(tmp_path) -> None:
    """A manifest's data/reference files are readable plan inputs.

    The synthetic fixture lives outside the session data dir, so its reference and
    samplesheet are absolute paths under the manifest directory. Compiling such
    a plan must not reject them as "outside the workspace and read roots".
    """
    from loom.registry.index import RegistryIndex

    config, _store, service, *_ = make_service(tmp_path)
    manifest = tmp_path / "fixture"
    (manifest / "data").mkdir(parents=True)
    session = {"data_dir": None, "manifest_dir": str(manifest)}

    plan_service = service._plan_service(
        "sess-manifest",
        session,
        RegistryIndex(config.registry_path),
        None,
        config,
    )

    assert manifest.resolve() in {root.resolve() for root in plan_service._read_roots}


def test_relative_inputs_resolve_against_manifest_dir(tmp_path) -> None:
    """CLI/server runs must resolve analysis inputs from the manifest directory."""
    data = tmp_path / "data"
    data.mkdir()
    sheet = data / "samplesheet.csv"
    sheet.write_text("sample,fastq_1\nC1,reads/C1.fastq\n", encoding="utf-8")
    analysis = AnalysisSpec.model_validate(
        {
            "schema_version": 1,
            "session": "sess-inputs",
            "inputs": {
                "samplesheet": "data/samplesheet.csv",
                "missing": "data/missing.csv",
                "absolute": str(sheet),
            },
        }
    )

    resolved = _resolve_manifest_inputs(analysis, tmp_path)

    assert resolved.inputs["samplesheet"] == str(sheet.resolve())
    assert resolved.inputs["missing"] == "data/missing.csv"
    assert resolved.inputs["absolute"] == str(sheet)


def make_service(
    tmp_path, analysis_yaml: str = ANALYSIS_YAML, exit_code: int = 0, block: bool = False
):
    """Build (store, service, fake runner, fake llm, analysis) on a tmp db."""
    make_data_dir(tmp_path)
    config = graph_config(tmp_path, explore_requires_pipeline_approval=False)
    store = SessionStore(config.db_path)
    runner = FakeRunner(exit_code=exit_code, block=block)
    llm = FakeLLM([AIMessage(content="<solution>done</solution>")])
    service = SessionRunnerService(store, config, llm=llm, step_runner=runner)
    analysis = AnalysisSpec.model_validate(yaml.safe_load(analysis_yaml))
    return config, store, service, runner, llm, analysis


def wait_for_status(
    store: SessionStore, session_id: str, statuses: set[str], timeout: float = 10.0
) -> str:
    deadline = time.time() + timeout
    status = ""
    while time.time() < deadline:
        status = store.get_session(session_id)["status"]
        if status in statuses:
            return status
        time.sleep(0.05)
    raise AssertionError(f"status did not reach {statuses}: last={status!r}")


def wait_until(predicate, timeout: float = 10.0, message: str = "condition not met") -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(message)


def dispatch(store: SessionStore, service: SessionRunnerService, config: LoomConfig) -> None:
    """Run one queue-dispatch cycle (T5.1: tasks are dispatched by the worker)."""
    assert run_once(store, service, config)


def executed_nodes(service: SessionRunnerService, session_id: str) -> list[str]:
    """Graph nodes executed for a session, from the durable stage/agent_step events.

    The in-memory step log is dropped at a terminal status (T5.4), so terminal
    assertions read the equivalent durable events instead.
    """
    return [
        event.payload["node"]
        for event in service.events.replay(session_id)
        if event.kind in {"stage", "agent_step"}
    ]


class TestEndToEnd:
    def test_task_to_done_full_cycle(self, tmp_path) -> None:
        config, store, service, runner, _llm, _analysis = make_service(tmp_path)
        app = create_app(config, service=service)
        client = TestClient(app)

        session_id = client.post("/sessions", json={"task_text": "DE analysis"}).json()[
            "session_id"
        ]
        response = client.post(
            f"/sessions/{session_id}/task",
            json={"analysis_yaml": ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
        )
        assert response.status_code == 200
        assert response.json() == {"status": "accepted"}
        # T5.1: the task is queued — the worker dispatches it.
        dispatch(store, service, config)

        assert wait_for_status(store, session_id, {"done"}) == "done"
        assert store.get_pending(session_id) is None

        # One launch through the one executor (no selector, no relaunch).
        assert len(runner.calls) == 1
        assert runner.calls[0]["run_id"].startswith("run-")

        # Full cycle of graph steps (plan §2 WP2 acceptance). A verified run
        # goes straight to interpret; generate is the failure/healing loop.
        steps = executed_nodes(service, session_id)
        for node in (
            "select_pipeline",
            "plan",
            "prepare_params",
            "prepare_run",
            "run_pipeline",
            "interpret",
        ):
            assert node in steps, f"{node} not in {steps}"
        assert "generate" not in steps

    def test_failed_run_marks_session_failed(self, tmp_path) -> None:
        _config, store, service, runner, _llm, analysis = make_service(tmp_path, exit_code=1)
        session_id = "sess-failed-1"
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )

        service.start_session(session_id, analysis)
        assert wait_for_status(store, session_id, {"failed"}) == "failed"
        assert len(runner.calls) == 1

    def test_failed_run_still_finalizes_provenance(self, tmp_path, monkeypatch) -> None:
        """A failed pipeline must leave its report/crate, not only a status."""
        _config, store, service, _runner, _llm, analysis = make_service(tmp_path, exit_code=1)
        session_id = "sess-failed-provenance"
        calls: list[dict] = []
        original = service._finalize_provenance

        def spy(*args, **kwargs):
            calls.append(kwargs)
            return original(*args, **kwargs)

        monkeypatch.setattr(service, "_finalize_provenance", spy)
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )
        service.start_session(session_id, analysis)

        assert wait_for_status(store, session_id, {"failed"}) == "failed"
        assert len(calls) == 1
        assert any(row["kind"] == "ro_crate" for row in store.get_artifacts(session_id))

    def test_provenance_failure_marks_session_failed(self, tmp_path, monkeypatch) -> None:
        """A done run without a report would falsely look auditable."""
        _config, store, service, _runner, _llm, analysis = make_service(tmp_path)
        session_id = "sess-provenance-failure"
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )

        def boom(*_args, **_kwargs):
            raise RuntimeError("audit: provenance write failed")

        monkeypatch.setattr(service, "_finalize_provenance_inner", boom)
        service.start_session(session_id, analysis)

        assert wait_for_status(store, session_id, {"done", "failed"}) == "failed"

    def test_manifest_dir_reaches_provenance_finalizer(self, tmp_path, monkeypatch) -> None:
        """File-backed expected results must resolve against their manifest."""
        _config, store, service, _runner, _llm, analysis = make_service(tmp_path)
        session_id = "sess-manifest-dir"
        captured: dict = {}

        def fake_finalize(*_args, **kwargs):
            # Task 9: done requires both artifact keys, so the stand-in writes
            # them (the real finalizer writes the same two artifacts).
            captured.update(kwargs)
            artifacts = LocalStore(_config.artifact_root)
            crate = artifacts.put_bytes(session_id, "ro-crate-metadata.json", b"{}")
            store.add_artifact(session_id, "ro_crate", crate)
            report = artifacts.put_bytes(session_id, "report.md", b"# report")
            store.add_artifact(session_id, "report", report)
            return ProvenanceResult(crate_key=crate, report_key=report)

        monkeypatch.setattr("loom.server.manifest_driver.finalize_provenance", fake_finalize)
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            manifest_dir=str(tmp_path),
            data_dir=str(tmp_path / "data"),
        )
        service.start_session(session_id, analysis)

        assert wait_for_status(store, session_id, {"done", "failed"}) == "done"
        assert captured["manifest_dir"] == str(tmp_path)

    def test_task_text_only_accepted_agent_path(self, tmp_path) -> None:
        """T11.6: a text-only submission is accepted and runs the agent loop.

        There is no deterministic selector path any more: a conversation is the
        agent's job, and the worker dispatches it like any other session.
        """
        registry = tmp_path / "pipelines" / "rnaseq-de-rice"
        registry.mkdir(parents=True)
        (registry / "pipeline.yaml").write_text(PIPELINE_YAML, encoding="utf-8")

        config = graph_config(
            tmp_path,
            registry_path=str(tmp_path / "pipelines"),
            explore_requires_pipeline_approval=False,
        )
        store = SessionStore(config.db_path)
        service = SessionRunnerService(store, config, llm=FakeLLM([AIMessage(content="ok")]))
        app = create_app(config, service=service)
        client = TestClient(app)

        session_id = client.post("/sessions", json={"task_text": "DE analysis"}).json()[
            "session_id"
        ]
        response = client.post(f"/sessions/{session_id}/task", json={"task_text": "DE analysis"})
        assert response.status_code == 200
        assert response.json() == {"status": "accepted"}

        calls: list[str] = []
        service._build_decider = lambda *args: (  # type: ignore[method-assign]
            lambda observations: ModelDecision(thought="готово", final="ok")
        )
        original_agent = service._run_agent
        service._run_agent = lambda target: (calls.append(target), original_agent(target))[1]  # type: ignore[method-assign]
        dispatch(store, service, config)
        assert wait_for_status(store, session_id, {"done"}) == "done"
        assert calls == [session_id]

    def test_task_twice_conflict(self, tmp_path) -> None:
        config, _store, service, _runner, _llm, _analysis = make_service(tmp_path)
        app = create_app(config, service=service)
        client = TestClient(app)

        session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
        first = client.post(
            f"/sessions/{session_id}/task",
            json={"analysis_yaml": ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
        )
        assert first.status_code == 200
        # T5.1: dispatch the queued task so the session leaves `pending`.
        dispatch(_store, service, config)
        second = client.post(
            f"/sessions/{session_id}/task",
            json={"analysis_yaml": ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
        )
        assert second.status_code == 409

    def test_provenance_finalization_reuses_loaded_context(self, tmp_path) -> None:
        """T11.5: the provenance finalizer must not re-call _load_context."""
        _config, store, service, _runner, _llm, analysis = make_service(tmp_path)
        calls: list[tuple] = []
        original = service._load_context

        def counting_load(session_id, analysis_arg=None):
            calls.append((session_id, analysis_arg))
            return original(session_id, analysis_arg)

        service._load_context = counting_load
        session_id = "sess-ctx-reuse"
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )

        service.start_session(session_id, analysis)
        assert wait_for_status(store, session_id, {"done"}) == "done"

        # Exactly two resolves: start_session (pre-parsed spec) and the
        # worker-driven _execute_inner — the finalizer adds no third call.
        assert len(calls) == 2
        assert calls[0][1] is analysis
        assert calls[1][1] is None


PIPELINE_YAML = """\
schema_version: 1
name: rnaseq-de-rice
version: 1.0.0
description: Test pipeline for the T9.1 verdict path.
analysis_type: rnaseq_de
organism_scope: [Oryza_sativa]
input_types: [fastq]
reference_required: false
nextflow:
  pipeline: nf-core/rnaseq
  revision: "3.14.0"
thresholds:
  overlap_de_genes: 0.8
expected_outputs:
  - name: de_genes_table
    path: results/differential/*.tsv
    format: tsv
"""

ANALYSIS_GT_YAML = """\
schema_version: 1
pipeline: rnaseq-de-rice
session: sess_verdict_test
inputs:
  fastq_dir: raw
ground_truth:
  de_genes: "GENE1,GENE2,GENE3,GENE4,GENE5"
follow_up: null
"""


class ProducingRunner(FakeStepRunner):
    """Fake runner that also writes the expected-output TSV (T9.1 verdict path)."""

    def __init__(self) -> None:
        def write_de_table(step, work_dir: Path) -> None:
            de_dir = work_dir / "results" / "differential"
            de_dir.mkdir(parents=True, exist_ok=True)
            (de_dir / "de_genes.tsv").write_text(
                "gene\tlog2fc\n" + "\n".join(f"GENE{i}\t{1.0 + i}" for i in range(1, 6)),
                encoding="utf-8",
            )

        super().__init__(on_run=write_de_table, trace=True)


class TestVerdictFromOutputs:
    def test_task_to_done_ground_truth_verdict_reproduced(self, tmp_path) -> None:
        """T9.1: outputs extracted from expected_outputs → verdict ``reproduced``."""
        registry = tmp_path / "pipelines" / "rnaseq-de-rice"
        registry.mkdir(parents=True)
        (registry / "pipeline.yaml").write_text(PIPELINE_YAML, encoding="utf-8")

        config = graph_config(tmp_path, registry_path=str(tmp_path / "pipelines"))
        store = SessionStore(config.db_path)
        service = SessionRunnerService(
            store,
            config,
            llm=FakeLLM([AIMessage(content="<solution>done</solution>")]),
            step_runner=ProducingRunner(),
        )
        app = create_app(config, service=service)
        client = TestClient(app)

        session_id = client.post("/sessions", json={"task_text": "DE analysis"}).json()[
            "session_id"
        ]
        response = client.post(
            f"/sessions/{session_id}/task",
            json={"analysis_yaml": ANALYSIS_GT_YAML, "data_dir": str(tmp_path / "data")},
        )
        assert response.status_code == 200
        # T5.1: the task is queued — the worker dispatches it.
        dispatch(store, service, config)

        assert wait_for_status(store, session_id, {"done"}) == "done"
        verdict = store.get_latest_verdict(session_id)
        assert verdict is not None, "no verdict saved for a run with ground_truth"
        assert verdict["verdict"] == "reproduced"

    def test_report_generated_when_crate_validation_fails(self, tmp_path, monkeypatch) -> None:
        """T9.2: a validate_crate failure must not prevent report generation."""
        registry = tmp_path / "pipelines" / "rnaseq-de-rice"
        registry.mkdir(parents=True)
        (registry / "pipeline.yaml").write_text(PIPELINE_YAML, encoding="utf-8")

        def _boom(crate_dir: object) -> None:
            raise RuntimeError("validation exploded")

        monkeypatch.setattr("loom.provenance.finalize.validate_crate", _boom)

        config = graph_config(tmp_path, registry_path=str(tmp_path / "pipelines"))
        store = SessionStore(config.db_path)
        service = SessionRunnerService(
            store,
            config,
            llm=FakeLLM([AIMessage(content="<solution>done</solution>")]),
            step_runner=ProducingRunner(),
        )
        app = create_app(config, service=service)
        client = TestClient(app)

        session_id = client.post("/sessions", json={"task_text": "DE analysis"}).json()[
            "session_id"
        ]
        response = client.post(
            f"/sessions/{session_id}/task",
            json={"analysis_yaml": ANALYSIS_GT_YAML, "data_dir": str(tmp_path / "data")},
        )
        assert response.status_code == 200
        # T5.1: the task is queued — the worker dispatches it.
        dispatch(store, service, config)

        assert wait_for_status(store, session_id, {"done"}) == "done"
        report = client.get(f"/sessions/{session_id}/report")
        assert report.status_code == 200


class TestHitlApproveReject:
    """Approve/reject resolve recovery pauses; the manifest has no design gates.

    The audit removed ``plan``/``params``/``conclusion`` from the manifest: an
    explicit pipeline is already the operator's decision. What is left is
    recovery — a run that needs a human (``manual_review``) and the QC preflight
    (``qc_gate``) — plus the intake ``admission`` gate.
    """

    @staticmethod
    def _park(store, session_id: str, hitl_type: str = "manual_review") -> None:
        """Park a session at one recovery gate, the way the drive would."""
        store.update_status(session_id, "waiting_hitl")
        store.set_pending(session_id, hitl_type, json.dumps({"reason": "run_interrupted"}))

    def test_a_manifest_without_design_gates_never_pauses(self, tmp_path) -> None:
        config, store, service, runner, _llm, _analysis = make_service(tmp_path)
        app = create_app(config, service=service)
        client = TestClient(app)

        session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
        client.post(
            f"/sessions/{session_id}/task",
            json={"analysis_yaml": ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
        )
        # T5.1: the task is queued — the worker dispatches it.
        dispatch(store, service, config)

        assert wait_for_status(store, session_id, {"done"}) == "done"
        assert client.get(f"/sessions/{session_id}/pending").json()["pending"] is None
        assert len(runner.calls) == 1

    def test_approve_resumes_a_recovery_pause(self, tmp_path) -> None:
        config, store, service, runner, _llm, _analysis = make_service(tmp_path)
        app = create_app(config, service=service)
        client = TestClient(app)

        session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
        client.post(
            f"/sessions/{session_id}/task",
            json={"analysis_yaml": ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
        )
        self._park(store, session_id)

        response = client.post(f"/sessions/{session_id}/approve", json={"type": "manual_review"})
        assert response.status_code == 200
        assert response.json() == {"status": "resumed"}

        assert wait_for_status(store, session_id, {"done"}) == "done"
        assert client.get(f"/sessions/{session_id}/pending").json()["pending"] is None
        assert len(runner.calls) == 1

    def test_approve_type_mismatch_409(self, tmp_path) -> None:
        config, store, service, _runner, _llm, _analysis = make_service(tmp_path)
        app = create_app(config, service=service)
        client = TestClient(app)

        session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
        client.post(
            f"/sessions/{session_id}/task",
            json={"analysis_yaml": ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
        )
        self._park(store, session_id)

        response = client.post(f"/sessions/{session_id}/approve", json={"type": "qc_gate"})
        assert response.status_code == 409
        # The session stays paused.
        assert store.get_session(session_id)["status"] == "waiting_hitl"


class TestHitlConcurrency:
    """T5.2: approve/reject are atomic per session and only resume from HITL."""

    @staticmethod
    def _park(store, session_id: str) -> None:
        store.update_status(session_id, "waiting_hitl")
        store.set_pending(session_id, "manual_review", json.dumps({"reason": "run_interrupted"}))

    def test_concurrent_approve_only_one_succeeds(self, tmp_path) -> None:
        config, store, service, _runner, _llm, _analysis = make_service(tmp_path)
        app = create_app(config, service=service)
        client = TestClient(app)

        session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
        client.post(
            f"/sessions/{session_id}/task",
            json={"analysis_yaml": ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
        )
        self._park(store, session_id)

        barrier = threading.Barrier(2)
        outcomes: list[str] = []
        outcomes_lock = threading.Lock()

        def _approve() -> None:
            barrier.wait(timeout=10)
            try:
                service.approve(session_id, "manual_review")
                outcome = "ok"
            except ValueError:
                outcome = "error"
            with outcomes_lock:
                outcomes.append(outcome)

        threads = [threading.Thread(target=_approve) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        # Exactly one approve wins; the loser sees the session no longer HITL.
        assert sorted(outcomes) == ["error", "ok"]
        assert wait_for_status(store, session_id, {"done"}) == "done"

    def test_approve_from_non_waiting_hitl_errors(self, tmp_path) -> None:
        _config, store, service, _runner, _llm, _analysis = make_service(tmp_path)
        session_id = "sess-not-waiting"
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )
        # A pending record exists, so only the status guard can reject this.
        store.set_pending(session_id, "manual_review", "{}")

        with pytest.raises(ValueError, match="waiting_hitl"):
            service.approve(session_id, "manual_review")
        # The session is untouched: still pending, pending record intact.
        assert store.get_session(session_id)["status"] == "pending"
        assert store.get_pending(session_id) is not None

    def test_reject_from_non_waiting_hitl_errors(self, tmp_path) -> None:
        _config, store, service, _runner, _llm, _analysis = make_service(tmp_path)
        session_id = "sess-not-waiting-reject"
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )
        store.set_pending(session_id, "manual_review", "{}")

        with pytest.raises(ValueError, match="waiting_hitl"):
            service.reject(session_id, "manual_review", "nope")
        assert store.get_session(session_id)["status"] == "pending"


class TestSessionConcurrency:
    """T5.9: graph execution serializes per session, not globally."""

    def test_two_sessions_run_concurrently(self, tmp_path) -> None:
        _config, store, service, runner, _llm, analysis = make_service(tmp_path, block=True)
        store.create_session(
            "sess-a",
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )
        store.create_session(
            "sess-b",
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )

        service.start_session("sess-a", analysis)
        service.start_session("sess-b", analysis)

        # Both blocked runs must be in flight at once: with the former global
        # lock the second session could never reach the runner (calls == 1).
        wait_until(
            lambda: len(runner.calls) == 2,
            message="sessions did not run concurrently",
        )
        assert store.get_session("sess-a")["status"] == "running"
        assert store.get_session("sess-b")["status"] == "running"

        runner.release.set()
        wait_for_status(store, "sess-a", {"done"})
        wait_for_status(store, "sess-b", {"done"})

    def test_same_session_operations_serialize(self, tmp_path) -> None:
        _config, store, service, runner, _llm, analysis = make_service(tmp_path, block=True)
        store.create_session(
            "sess-a",
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )

        service.start_session("sess-a", analysis)
        wait_until(lambda: len(runner.calls) == 1)

        # A same-session operation cannot proceed while the graph drive holds
        # the per-session lock; it only runs once the drive releases it.
        started = threading.Event()
        proceeded = threading.Event()
        errors: list[Exception] = []

        def _approve() -> None:
            started.set()
            try:
                service.approve("sess-a", "manual_review")
            except ValueError as exc:
                errors.append(exc)
            finally:
                proceeded.set()

        thread = threading.Thread(target=_approve)
        thread.start()
        assert started.wait(timeout=5)
        assert not proceeded.wait(timeout=0.5)

        runner.release.set()
        thread.join(timeout=10)
        assert proceeded.is_set()
        # The drive finished first, so the stale approve is rejected instead
        # of racing it on the same thread_id.
        assert isinstance(errors[0], ValueError)


class TestCancelSession:
    """T5.3: cancelling a session clears its dangling HITL pending record."""

    def test_cancel_clears_pending_hitl_record(self, tmp_path) -> None:
        _config, store, service, _runner, _llm, _analysis = make_service(tmp_path)
        session_id = "sess-cancel-hitl"
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )
        store.update_status(session_id, "waiting_hitl")
        store.set_pending(session_id, "manual_review", "{}")
        assert store.get_pending(session_id) is not None

        assert service.cancel_session(session_id) == "cancelled"
        assert store.get_session(session_id)["status"] == "cancelled"
        assert store.get_pending(session_id) is None

    def test_a_cancel_before_launch_aborts_the_drive_not_the_step(self, tmp_path) -> None:
        """A cancel that arrives before the launch is a session abort (6b fix).

        The graph's step runner raises SessionAbort (a BaseException) so the
        plan executor cannot turn the session-level decision into an
        interrupted step; the drive then ends the session as cancelled, never
        as a manual-review pause for a run that never started.
        """
        from loom.execution.executor import CancellationToken
        from loom.execution.models import PlanStep
        from loom.server.runner_service import SessionAbort, _TracedStepRunner

        _config, _store, service, runner, _llm, _analysis = make_service(tmp_path)
        session_id = "sess-cancel-before-launch"
        service._cancelled.add(session_id)
        traced = _TracedStepRunner(service, runner, session_id)
        step = PlanStep(
            id="step",
            pipeline="rnaseq-de-rice",
            params={},
            inputs={},
            pipeline_content_hash="a" * 64,
        )

        with pytest.raises(SessionAbort) as caught:
            traced.run(
                step,
                {},
                CancellationToken(),
                run_id="run-1",
                work_dir=tmp_path / "work",
            )

        assert isinstance(caught.value.cause, RuntimeError)
        assert runner.calls == []


class TestStartSessionRefusal:
    """A stale dispatch must never resurrect a terminal/paused session."""

    @pytest.mark.parametrize("status", ["cancelled", "done", "failed", "waiting_hitl"])
    def test_start_session_refuses_non_pending_status(self, tmp_path, status: str) -> None:
        _config, store, service, runner, _llm, analysis = make_service(tmp_path)
        session_id = f"sess-start-{status}"
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )
        store.update_status(session_id, status)

        with pytest.raises(ValueError, match=f"status is {status!r}"):
            service.start_session(session_id, analysis)

        assert store.get_session(session_id)["status"] == status
        assert runner.calls == []
        assert session_id not in service._futures

    def test_start_session_accepts_already_claimed_running(self, tmp_path) -> None:
        """The worker path is idempotent: dequeue already set ``running``."""
        _config, store, service, _runner, _llm, analysis = make_service(tmp_path)
        session_id = "sess-start-running"
        store.create_session(
            session_id,
            source="batch",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )
        store.update_status(session_id, "running")

        service.start_session(session_id, analysis)

        assert wait_for_status(store, session_id, {"done"}) == "done"


class TestGracefulShutdown:
    def test_restart_pauses_interrupted_without_a_second_launch(self, tmp_path) -> None:
        """Server restart mid-run → interrupted/HITL, never a second launch (§13.1).

        Task 6b expectation change: the legacy run node attached to the crashed
        run with `-resume`. Now the write-ahead RunRecord is the evidence: a
        resumed session finds it open (owned by the dead boot) and pauses for a
        human. Task 8 expectation change: the record is ADOPTED (its heartbeat is
        stale) and its durable launch record -- launch.lock, which the real
        runner writes before the Popen -- is what proves a process may exist. The
        pause is therefore the explicit interrupted_run route, and the attempt is
        never relaunched. The guarantee this test pins is unchanged: no second
        Nextflow process on the same data, ever.
        """
        config, store, service1, runner, llm, analysis = make_service(tmp_path, block=True)
        session_id = "sess-restart-1"
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )

        service1.start_session(session_id, analysis)
        # The launch happened and the "old server" is blocked mid-run.
        wait_until(lambda: len(runner.calls) == 1, message="fresh launch never started")

        # The write-ahead RunRecord exists before the runner is called, and the
        # driver's durable state (run id, work dir, plan revision) is already
        # persisted, so a restarted service resumes the same revision.
        def _state_ready() -> bool:
            state = store.get_fact(session_id, STATE_FACT) or {}
            return bool(state.get("work_dir") and state.get("run_id") and state.get("active_plan"))

        wait_until(_state_ready, message="prepare_run state is not visible")
        ledger = RunLedger(store, owner_instance_id="probe", boot_id="probe")
        wait_until(lambda: len(ledger.open_runs(session_id)) == 1, message="no open RunRecord")
        record = ledger.open_runs(session_id)[0]
        # The real NextflowStepRunner creates the launch lock BEFORE the Popen;
        # this fake blocks inside run(), so the test has to leave the same
        # durable evidence. Without it the attempt looks like "died before
        # launch" and Task 8 correctly retries that same attempt instead.
        (Path(record.work_dir) / "launch.lock").write_text("", encoding="utf-8")

        # The old server is dead: its lease died with it.
        assert store.release_execution(session_id, service1._owner_instance_id, service1._boot_id)

        # "Restart": a new service over the same durable state (store + db).
        service2 = SessionRunnerService(store, config, llm=llm, step_runner=runner)
        assert service2.resume_running_sessions() == [session_id]

        assert wait_for_status(store, session_id, {"waiting_hitl"}, timeout=30.0) == "waiting_hitl"
        pending = store.get_pending(session_id)
        assert pending is not None and pending["type"] == "interrupted_run"
        content = json.loads(pending["content"])
        assert content["run_id"] == record.run_id
        assert content["liveness"] == "lock_only"  # the lock is the only record
        # No second process: the adopted attempt is paused, never relaunched.
        assert len(runner.calls) == 1

        # Teardown: unblock the abandoned first run and let it finish.
        runner.release.set()
        service1.wait(session_id, timeout=30)
        service1.shutdown()
        service2.shutdown()

    def test_resume_without_stored_state_re_drives_the_session(self, tmp_path) -> None:
        """A crash before anything was written leaves nothing to reconcile."""
        _config, store, service, runner, _llm, _analysis = make_service(tmp_path)
        session_id = "sess-no-state"
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )
        store.update_status(session_id, "running")  # crashed before any state

        assert service.resume_running_sessions() == [session_id]
        assert wait_for_status(store, session_id, {"done"}) == "done"
        assert len(runner.calls) == 1


class TestStatusTransitions:
    def test_full_lifecycle_pending_running_done(self, tmp_path) -> None:
        """A manifest run has no design pause: pending -> running -> done."""
        _config, store, service, _runner, _llm, analysis = make_service(tmp_path)
        session_id = "sess-lifecycle"
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )
        assert store.get_session(session_id)["status"] == "pending"

        service.start_session(session_id, analysis)
        assert wait_for_status(store, session_id, {"done"}) == "done"


class TestResourceCleanup:
    """T5.4/T5.8: per-session in-memory state is released at a terminal status."""

    def test_futures_and_step_log_dropped_at_done(self, tmp_path) -> None:
        _config, store, service, _runner, _llm, analysis = make_service(tmp_path)
        session_id = "sess-cleanup-done"
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )

        service.start_session(session_id, analysis)
        assert wait_for_status(store, session_id, {"done"}) == "done"

        assert session_id not in service._futures
        assert session_id not in service._step_log
        assert session_id not in service._cancelled

    def test_futures_and_step_log_dropped_at_failed(self, tmp_path) -> None:
        _config, store, service, _runner, _llm, analysis = make_service(tmp_path, exit_code=1)
        session_id = "sess-cleanup-failed"
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )

        service.start_session(session_id, analysis)
        assert wait_for_status(store, session_id, {"failed"}) == "failed"

        assert session_id not in service._futures
        assert session_id not in service._step_log

    def test_cancel_paused_session_does_not_accumulate_cancelled(self, tmp_path) -> None:
        _config, store, service, _runner, _llm, _analysis = make_service(tmp_path)
        session_id = "sess-cleanup-paused"
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )
        # A session parked at a recovery gate is not being driven here.
        store.update_status(session_id, "waiting_hitl")
        store.set_pending(session_id, "manual_review", "{}")

        assert service.cancel_session(session_id) == "cancelled"
        # T5.8: a paused session never drains through _finish, so it must not
        # be recorded in _cancelled.
        assert session_id not in service._cancelled

    def test_a_context_failure_ends_the_session(self, tmp_path, monkeypatch) -> None:
        """A failure before the plan starts must not leave the session running.

        Context loading happens on the worker thread (unreadable DB, a stale
        registry entry): without handling it the session would stay in
        `running` forever and burn a concurrency slot.
        """
        _config, store, service, _runner, _llm, analysis = make_service(tmp_path)
        session_id = "sess-build-failure"
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )

        def boom(*_args, **_kwargs):
            raise RuntimeError("provider package is not installed")

        monkeypatch.setattr(service, "_with_reference_inputs", boom)
        service.start_session(session_id, analysis)
        assert wait_for_status(store, session_id, {"failed"}) == "failed"
        assert session_id not in service._futures

    def test_cancelled_running_session_entry_discarded_after_drain(self, tmp_path) -> None:
        _config, store, service, runner, _llm, analysis = make_service(tmp_path, block=True)
        session_id = "sess-cleanup-cancel-run"
        store.create_session(
            session_id,
            source="interactive",
            analysis_yaml=ANALYSIS_YAML,
            data_dir=str(tmp_path / "data"),
        )

        service.start_session(session_id, analysis)
        wait_until(lambda: len(runner.calls) == 1, message="run never started")

        assert service.cancel_session(session_id) == "cancelled"
        # The graph thread is still draining — the entry is recorded for _finish.
        assert session_id in service._cancelled

        runner.release.set()
        wait_until(
            lambda: session_id not in service._cancelled,
            message="cancelled entry never discarded",
        )
        assert session_id not in service._futures
        assert session_id not in service._step_log
        service.shutdown()


class TestStalledSessionSweep:
    """P1-2: a crash-restart must recover a session, not leave it running forever.

    The startup recovery runs once, immediately after the restart: the execution
    lease of the process that just died is still live (EXECUTION_LEASE_TTL_S), so
    that single pass cannot claim the session and nothing used to try again. The
    periodic sweep is the retry; a live foreign lease stays untouched.
    """

    @staticmethod
    def _stalled_session(store: SessionStore, session_id: str, ttl: float) -> None:
        """A session left running by a dead boot holding a lease of ttl seconds.

        runtime=None makes the re-driven session stop deterministically for a human
        (no model, no Nextflow): the test only has to prove the drive ran.
        """
        store.create_session(session_id, source="interactive", task_text="stalled", runtime=None)
        store.update_status(session_id, "running")
        assert store.claim_execution(session_id, "deadhost:111", "bootDEAD", ttl) is True

    def test_sweep_redrives_a_session_whose_lease_expired(self, tmp_path) -> None:
        _config, store, service, _runner, _llm, _analysis = make_service(tmp_path)
        self._stalled_session(store, "stalled", ttl=0.01)
        time.sleep(0.05)

        # The startup pass is exactly what used to give up: the lease is live
        # for the first 300 s, so a restart cannot adopt the session.
        assert service.sweep_stalled_sessions() == ["stalled"]
        # The drive claimed the session and recovered it to a human gate.
        assert wait_for_status(store, "stalled", {"waiting_hitl"}, timeout=10.0) == "waiting_hitl"
        assert store.get_pending("stalled") is not None
        service.shutdown()

    def test_sweep_never_touches_a_live_foreign_lease(self, tmp_path) -> None:
        _config, store, service, runner, _llm, _analysis = make_service(tmp_path)
        self._stalled_session(store, "busy", ttl=300.0)

        assert service.sweep_stalled_sessions() == []
        assert store.get_session("busy")["status"] == "running"
        # The foreign owner keeps its lease: the sweep did not even try to claim.
        assert store.claim_execution("busy", "deadhost:111", "bootDEAD", 300.0) is True
        assert store.claim_execution("busy", "other:222", "bootOTHER", 300.0) is False
        assert runner.calls == []
        service.shutdown()

    def test_resume_running_sessions_twice_is_idempotent(self, tmp_path) -> None:
        _config, store, service, _runner, _llm, _analysis = make_service(tmp_path)
        self._stalled_session(store, "once", ttl=0.01)
        time.sleep(0.05)

        assert service.resume_running_sessions() == ["once"]
        # The second call either sees the drive in flight or the session no
        # longer running; it must never submit a second drive.
        assert service.resume_running_sessions() == []
        service.shutdown()


def test_cancel_session_keeps_a_refused_session_terminal(tmp_path) -> None:
    """A refusal is a terminal status: a late cancel must not rewrite it."""
    _config, store, service, _runner, _llm, _analysis = make_service(tmp_path)
    store.create_session("refused", source="interactive", task_text="refused at admission")
    store.update_status("refused", "refused")

    assert service.cancel_session("refused") == "refused"
    assert store.get_session("refused")["status"] == "refused"
    service.shutdown()
