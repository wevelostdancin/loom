"""Tests for the HTTP API (T0.10/T0.11 scaffold + WP2 execution wiring)."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

import loom
import loom.events as events_module
import loom.server.api as api_module
from loom.agent.loop import ModelDecision
from loom.core.config import LoomConfig, NextflowConfig
from loom.queue.worker import run_once, start_worker_thread
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService
from tests.conftest import FakeLLM
from tests.support.fake_step_runner import FakeStepRunner, graph_config, make_data_dir

ANALYSIS_YAML = """\
schema_version: 1
pipeline: rnaseq-de-rice
session: sess_api_test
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


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:
    """App client with nextflow mocked as available, an LLM key set and a tmp db.

    The session service is wired with a fake LLM and a fake runner so tests
    never touch a real provider or Nextflow.
    """
    # Every supported install ships the OpenAI-compatible client; /ready also
    # verifies that the provider package is importable.
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LOOM_SOURCE", "OpenAI")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    make_data_dir(tmp_path)
    config = graph_config(tmp_path)
    app = create_app(config)
    app.state.service = SessionRunnerService(
        app.state.store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>ok</solution>")]),
        step_runner=FakeStepRunner(trace=True),
    )
    return TestClient(app)


def wait_for_status(store, session_id: str, statuses: set[str], timeout: float = 10.0) -> str:
    deadline = time.time() + timeout
    status = ""
    while time.time() < deadline:
        status = store.get_session(session_id)["status"]
        if status in statuses:
            return status
        time.sleep(0.05)
    raise AssertionError(f"status did not reach {statuses}: last={status!r}")


def test_health_returns_ok(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    # The browser settings panel reads the build version from this payload.
    assert body["version"] == loom.__version__
    assert client.app.version == loom.__version__


def test_ready_ok_with_mocked_nextflow(client: TestClient) -> None:
    response = client.get("/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["nextflow"] == "24.04.0"
    assert body["llm"] == "ok"
    assert body["sqlite"] == "ok"
    assert body["minio"] == "not_configured"


def test_ready_503_without_nextflow(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")

    def _boom(config: object) -> str:
        raise RuntimeError("nextflow binary not found in PATH")

    monkeypatch.setattr(api_module, "check_nextflow", _boom, raising=True)
    client = TestClient(create_app(LoomConfig(db_path=str(tmp_path / "loom.db"))))
    response = client.get("/ready")
    assert response.status_code == 503
    assert "nextflow" in response.json()["detail"]


def test_ready_503_without_llm_key(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    client = TestClient(create_app(LoomConfig(db_path=str(tmp_path / "loom.db"))))
    response = client.get("/ready")
    assert response.status_code == 503
    assert "ANTHROPIC_API_KEY" in response.json()["detail"]


def test_llm_config_status_azure_requires_canonical_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Azure maps to AZURE_OPENAI_API_KEY; without it (and the legacy fallback)
    the status reports the canonical variable (T7.2/T10.11)."""
    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    config = LoomConfig(llm="azure-my-deployment", source=None)
    assert api_module._llm_config_status(config) == "missing_env:AZURE_OPENAI_API_KEY"


def test_llm_config_status_azure_accepts_legacy_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy OPENAI_API_KEY keeps Azure status 'ok', mirroring llm/factory.py."""
    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "legacy-key")
    config = LoomConfig(llm="azure-my-deployment", source=None)
    assert api_module._llm_config_status(config) == "ok"


def test_llm_config_status_reports_missing_provider_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key without its langchain client must not look ready (first call would fail)."""
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setitem(api_module._LLM_PACKAGES, "OpenAI", "loom_package_that_is_not_installed")
    config = LoomConfig(llm="gpt-4o", source="OpenAI")

    assert (
        api_module._llm_config_status(config)
        == "missing_package:loom_package_that_is_not_installed"
    )


def test_pipelines_lists_registry(client: TestClient) -> None:
    response = client.get("/pipelines")
    assert response.status_code == 200
    body = response.json()
    names = [p["name"] for p in body["entries"]]
    assert "rnaseq-de-rice" in names
    assert body["errors"] == []


def test_create_session_returns_uuid_and_persists(client: TestClient) -> None:
    response = client.post("/sessions", json={"task_text": "DE analysis of rice RNA-seq"})
    assert response.status_code == 201
    session_id = response.json()["session_id"]
    assert isinstance(session_id, str) and len(session_id) == 32

    # Session is durable in the sqlite store (§11), not in a dict.
    store = client.app.state.store
    session = store.get_session(session_id)
    assert session is not None
    assert session["source"] == "interactive"
    assert session["task_text"] == "DE analysis of rice RNA-seq"
    assert session["status"] == "pending"
    # T9.4: a task-less session must NOT be queued at create time — the worker
    # would dequeue it and mark it `failed` before POST /task.
    assert store.dequeue() is None


def test_create_session_requires_payload(client: TestClient) -> None:
    response = client.post("/sessions", json={})
    assert response.status_code == 422


def test_create_session_stores_the_agent_mode(client: TestClient) -> None:
    """The operator picks auto/explore at creation (docs/agent-auto.md §4)."""
    response = client.post("/sessions", json={"task_text": "t", "agent_mode": "explore"})

    assert response.status_code == 201
    session_id = response.json()["session_id"]
    assert client.app.state.store.get_session(session_id)["agent_mode"] == "explore"
    listed = client.get("/sessions").json()["items"]
    row = next(item for item in listed if item["session_id"] == session_id)
    assert row["agent_mode"] == "explore"


def test_agent_mode_defaults_to_the_deployment_setting(client: TestClient) -> None:
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]

    stored = client.app.state.store.get_session(session_id)["agent_mode"]
    assert stored == client.app.state.config.agent_mode


def test_unknown_agent_mode_is_rejected(client: TestClient) -> None:
    response = client.post("/sessions", json={"task_text": "t", "agent_mode": "yolo"})

    assert response.status_code == 422


def test_submit_task_can_set_the_mode_while_pending(client: TestClient) -> None:
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]

    response = client.post(
        f"/sessions/{session_id}/task", json={"task_text": "t", "agent_mode": "explore"}
    )

    assert response.status_code == 200
    assert client.app.state.store.get_session(session_id)["agent_mode"] == "explore"


def test_submit_task_starts_graph_run(client: TestClient, tmp_path) -> None:
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    response = client.post(
        f"/sessions/{session_id}/task",
        json={"analysis_yaml": ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
    )
    assert response.status_code == 200
    assert response.json() == {"status": "accepted"}

    # T5.1: the task is queued, not started inline — the worker dispatches it.
    store = client.app.state.store
    assert store.get_session(session_id)["status"] == "pending"
    assert run_once(store, client.app.state.service, client.app.state.config)

    # The graph actually ran to completion (WP2).
    assert wait_for_status(store, session_id, {"done"}) == "done"


def test_submit_task_resubmit_while_pending_queued_is_accepted(
    client: TestClient, tmp_path
) -> None:
    """New contract: the corrected analysis.yaml may replace a queued pending task."""
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    first = client.post(
        f"/sessions/{session_id}/task",
        json={"analysis_yaml": ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
    )
    assert first.status_code == 200

    corrected = ANALYSIS_YAML.replace("stress_vs_control", "mutant_vs_control")
    second = client.post(
        f"/sessions/{session_id}/task",
        json={"analysis_yaml": corrected, "data_dir": str(tmp_path / "data")},
    )
    assert second.status_code == 200
    assert second.json() == {"status": "accepted"}

    store = client.app.state.store
    assert store.get_session(session_id)["status"] == "pending"
    assert store.get_session(session_id)["analysis_yaml"] == corrected
    # Still a single queued row: the re-submit updates it in place.
    assert [row["session_id"] for row in store.list_queue()] == [session_id]


def test_submit_task_twice_after_dispatch_409(client: TestClient, tmp_path) -> None:
    """A second submit after the worker claimed the entry → accurate 409."""
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    first = client.post(
        f"/sessions/{session_id}/task",
        json={"analysis_yaml": ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
    )
    assert first.status_code == 200

    # Simulate the worker claiming the queue entry atomically: dequeue both
    # removes the row and flips the status in one transaction.
    store = client.app.state.store
    assert store.dequeue() == session_id
    assert store.get_session(session_id)["status"] == "running"

    second = client.post(
        f"/sessions/{session_id}/task",
        json={
            "analysis_yaml": ANALYSIS_YAML.replace("stress_vs_control", "mutant_vs_control"),
            "data_dir": str(tmp_path / "data"),
        },
    )
    assert second.status_code == 409
    detail = second.json()["detail"]
    assert detail == f"session {session_id} is 'running', expected 'pending'"
    assert "concurrent" not in detail


def test_submit_task_respects_max_concurrent_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # T5.1: interactive sessions go through the queue, so
    # `nextflow.max_concurrent_runs` caps them too — with a limit of 1 the
    # second submitted session stays `pending` while the first is running.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    make_data_dir(tmp_path)
    config = graph_config(tmp_path, nextflow=NextflowConfig(max_concurrent_runs=1))
    app = create_app(config)
    release = threading.Event()

    app.state.service = SessionRunnerService(
        app.state.store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>ok</solution>")]),
        step_runner=FakeStepRunner(block=release, trace=True),
    )
    client = TestClient(app)
    first = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    second = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    client.post(
        f"/sessions/{first}/task",
        json={"analysis_yaml": ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
    )
    client.post(
        f"/sessions/{second}/task",
        json={"analysis_yaml": ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
    )

    store, service = app.state.store, app.state.service
    # First dispatch takes the only slot; the second stays queued and pending.
    assert run_once(store, service, config)
    assert store.get_session(first)["status"] == "running"
    assert not run_once(store, service, config)
    assert store.get_session(second)["status"] == "pending"

    # Once the first finishes, the freed slot lets the second start.
    release.set()
    assert wait_for_status(store, first, {"done"}) == "done"
    assert run_once(store, service, config)
    assert wait_for_status(store, second, {"done"}) == "done"


def test_submit_task_invalid_body_422(client: TestClient) -> None:
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    response = client.post(f"/sessions/{session_id}/task", json={"bogus": 1})
    assert response.status_code == 422


def test_submit_task_invalid_analysis_yaml_422(client: TestClient) -> None:
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    response = client.post(
        f"/sessions/{session_id}/task", json={"analysis_yaml": "schema_version: 1"}
    )
    assert response.status_code == 422


def test_submit_task_file_expected_results_without_manifest_422(
    client: TestClient, tmp_path
) -> None:
    """HTTP has no manifest directory: never resolve expected files against cwd."""
    analysis_yaml = ANALYSIS_YAML.replace(
        "follow_up: null",
        "expected_results:\n  de_genes: expected/genes.txt\nfollow_up: null",
    )
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    response = client.post(
        f"/sessions/{session_id}/task",
        json={"analysis_yaml": analysis_yaml},
    )
    assert response.status_code == 422
    assert "manifest" in response.json()["detail"].lower()


def test_submit_task_text_only_runs_the_agent(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """T11.6: text-only submission is accepted and runs the agent loop.

    create_session already stores task_text-only sessions; submit_task accepts
    them too (the old 422 "selector not implemented" is obsolete) — the worker
    dispatches them to the one interactive runtime end-to-end.
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    # Minimal registry (no required parameters) so the selected pipeline runs.
    registry = tmp_path / "pipelines" / "rnaseq-de-rice"
    registry.mkdir(parents=True)
    (registry / "pipeline.yaml").write_text(
        """\
schema_version: 1
name: rnaseq-de-rice
version: 1.0.0
description: Test pipeline for the T11.6 selector path.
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
""",
        encoding="utf-8",
    )
    config = graph_config(
        tmp_path,
        registry_path=str(tmp_path / "pipelines"),
        # This test pins the selector dispatch path; the explore-mode HITL
        # confirmation has its own test (test_pilot.py).
        explore_requires_pipeline_approval=False,
    )
    app = create_app(config)
    app.state.service = SessionRunnerService(
        app.state.store,
        config,
        llm=FakeLLM([AIMessage(content="ok")]),
        step_runner=FakeStepRunner(trace=True),
    )
    app.state.service._build_decider = lambda *args: (  # type: ignore[method-assign]
        lambda observations: ModelDecision(thought="готово", final="ok")
    )
    client = TestClient(app)

    session_id = client.post("/sessions", json={"task_text": "DE analysis of rice"}).json()[
        "session_id"
    ]
    response = client.post(
        f"/sessions/{session_id}/task", json={"task_text": "DE analysis of rice"}
    )
    assert response.status_code == 200
    assert response.json() == {"status": "accepted"}

    store = app.state.store
    assert run_once(store, app.state.service, config)
    assert wait_for_status(store, session_id, {"done"}) == "done"


def test_submit_task_selector_yaml_without_task_text_422(client: TestClient, tmp_path) -> None:
    """T11.6: analysis.yaml with pipeline: null still requires a task_text."""
    selector_yaml = """
schema_version: 1
pipeline: null
session: sess_api_selector
inputs: {}
follow_up: null
"""
    session_id = client.post(
        "/sessions", json={"analysis_yaml": selector_yaml, "data_dir": str(tmp_path / "data")}
    ).json()["session_id"]
    response = client.post(
        f"/sessions/{session_id}/task",
        json={"analysis_yaml": selector_yaml, "data_dir": str(tmp_path / "data")},
    )
    assert response.status_code == 422
    assert "task_text" in response.json()["detail"]


def test_unknown_session_404(client: TestClient) -> None:
    for method, path, payload in [
        ("post", "/sessions/nope/task", {"task_text": "t"}),
        ("get", "/sessions/nope/events", None),
        ("get", "/sessions/nope/pending", None),
        ("post", "/sessions/nope/approve", {"type": "plan"}),
        ("post", "/sessions/nope/reject", {"type": "plan", "comment": "no"}),
        ("get", "/sessions/nope/report", None),
        ("get", "/sessions/nope/cost", None),
    ]:
        kwargs = {"json": payload} if payload is not None else {}
        response = getattr(client, method)(path, **kwargs)
        assert response.status_code == 404, f"{method} {path}"


def test_pending_reads_store(client: TestClient) -> None:
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    # No HITL wiring yet (Этап 1) → pending is None.
    response = client.get(f"/sessions/{session_id}/pending")
    assert response.status_code == 200
    assert response.json() == {"pending": None}

    # Real data once something is set in hitl_pending (§11); the content is
    # enriched (parsed from JSON) by the endpoint (WP2).
    client.app.state.store.set_pending(session_id, "plan", '{"steps": []}')
    response = client.get(f"/sessions/{session_id}/pending")
    assert response.status_code == 200
    body = response.json()["pending"]
    assert body["type"] == "plan"
    assert body["content"] == {"steps": []}


def test_approve_reject_without_pending_409(client: TestClient) -> None:
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    approve = client.post(f"/sessions/{session_id}/approve", json={"type": "plan"})
    reject = client.post(f"/sessions/{session_id}/reject", json={"type": "plan", "comment": "no"})
    assert approve.status_code == 409
    assert reject.status_code == 409


def test_cost_zeros_and_report_is_honest_404(client: TestClient) -> None:
    # WP5: report is a real endpoint now — honest 404 while no report has
    # been generated. WP6: cost is a real aggregate — an empty session
    # (no cost rows) returns zeros, not an error.
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    report = client.get(f"/sessions/{session_id}/report")
    assert report.status_code == 404
    assert "not generated yet" in report.json()["detail"]
    cost = client.get(f"/sessions/{session_id}/cost")
    assert cost.status_code == 200
    assert cost.json() == {
        "session_id": session_id,
        "by_provider": [],
        "total_compute_seconds": 0.0,
    }


def test_observations_return_aggregates_and_journal(client: TestClient) -> None:
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    store = client.app.state.store
    store.record_decision(session_id, kind="step", action="profile", tool="profiling")
    store.record_decision(
        session_id, kind="tool_call", tool="run_pipeline", action="bacass", outcome="cache_hit"
    )

    response = client.get(f"/sessions/{session_id}/observations")

    assert response.status_code == 200
    body = response.json()
    assert body["session_id"] == session_id
    assert body["aggregates"]["steps"] == 1
    assert body["aggregates"]["cache_hits"] == 1
    assert [row["action"] for row in body["decisions"]] == ["profile", "bacass"]
    assert body["decisions"][0]["tool"] == "profiling"


def test_observations_of_unknown_session_are_404(client: TestClient) -> None:
    assert client.get("/sessions/missing/observations").status_code == 404


def test_events_stream_heartbeat(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    # WP3 (§8): the SSE stream is a real replay+live stream; keep-alive is a
    # comment chunk every ~15 s (interval patched down to keep the test fast).
    # The fake runner blocks until the keep-alive is seen, so the stream ends
    # naturally on `done` (TestClient cannot cancel an infinite stream).
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    monkeypatch.setattr(events_module, "HEARTBEAT_INTERVAL_S", 0.2)
    make_data_dir(tmp_path)
    config = graph_config(tmp_path)
    app = create_app(config)
    release = threading.Event()

    app.state.service = SessionRunnerService(
        app.state.store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>ok</solution>")]),
        step_runner=FakeStepRunner(block=release, trace=True),
    )
    client = TestClient(app)
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    # T5.1: the task is dispatched by the queue worker now, not inline.
    worker_thread, stop_event = start_worker_thread(
        app.state.store, app.state.service, config, interval_s=0.05
    )
    try:
        client.post(
            f"/sessions/{session_id}/task",
            json={"analysis_yaml": ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
        )

        chunks: list[str] = []
        with client.stream("GET", f"/sessions/{session_id}/events") as response:
            assert response.status_code == 200
            assert "text/event-stream" in response.headers["content-type"]
            for chunk in response.iter_text():
                chunks.append(chunk)
                if ": keep-alive" in chunk:
                    release.set()  # unblock the run → the stream ends on `done`
        text = "".join(chunks)
        assert ": keep-alive" in text
        assert "event: done" in text
        assert wait_for_status(app.state.store, session_id, {"done"}) == "done"
    finally:
        stop_event.set()
        worker_thread.join(timeout=5.0)


def test_events_stream_ends_on_cancel(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    # T9.3: `cancelled` is a terminal status — the SSE generator must end instead
    # of keep-aliving forever. A pending session is cancelled (the batch-cancel
    # path), then the stream is opened: it must terminate immediately.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    monkeypatch.setattr(events_module, "HEARTBEAT_INTERVAL_S", 0.2)
    make_data_dir(tmp_path)
    config = graph_config(tmp_path)
    app = create_app(config)
    app.state.service = SessionRunnerService(
        app.state.store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>ok</solution>")]),
        step_runner=FakeStepRunner(trace=True),
    )
    client = TestClient(app)
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    assert app.state.service.cancel_session(session_id) == "cancelled"

    ended = threading.Event()

    def consume_stream() -> None:
        with client.stream("GET", f"/sessions/{session_id}/events") as response:
            assert response.status_code == 200
            for _ in response.iter_text():
                pass
        ended.set()

    thread = threading.Thread(target=consume_stream, daemon=True)
    thread.start()
    assert ended.wait(timeout=5.0), "SSE stream did not end on `cancelled` status"
    assert app.state.store.get_session(session_id)["status"] == "cancelled"


def test_batch_endpoints_real(client: TestClient) -> None:
    # WP7 (§9.1): the batch endpoints are real now — create → aggregate →
    # items → cancel; unknown batch → 404; empty/invalid payload → 422.
    response = client.post("/batch", json={"analysis_yamls": [ANALYSIS_YAML]})
    assert response.status_code == 201
    body = response.json()
    batch_id = body["batch_id"]
    assert len(body["session_ids"]) == 1
    session_id = body["session_ids"][0]

    status = client.get(f"/batch/{batch_id}")
    assert status.status_code == 200
    assert status.json() == {"batch_id": batch_id, "total": 1, "counts": {"pending": 1}}

    items = client.get(f"/batch/{batch_id}/items")
    assert items.status_code == 200
    assert items.json() == {
        "batch_id": batch_id,
        "items": [{"session_id": session_id, "status": "pending"}],
    }

    cancel = client.post(f"/batch/{batch_id}/cancel")
    assert cancel.status_code == 200
    assert cancel.json() == {"batch_id": batch_id, "cancelled": 1}
    assert client.get(f"/batch/{batch_id}").json()["counts"] == {"cancelled": 1}

    assert client.get("/batch/nope").status_code == 404
    assert client.get("/batch/nope/items").status_code == 404
    assert client.post("/batch/nope/cancel").status_code == 404
    assert client.post("/batch", json={"analysis_yamls": []}).status_code == 422


# -- optional bearer-token auth (audit fix #1) -------------------------------


@pytest.fixture()
def token_client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:
    """App client with ``api_token`` set (same mocks as ``client``)."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LOOM_SOURCE", "OpenAI")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    config = graph_config(tmp_path, api_token="secret-token")
    app = create_app(config)
    app.state.service = SessionRunnerService(
        app.state.store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>ok</solution>")]),
        step_runner=FakeStepRunner(trace=True),
    )
    return TestClient(app)


def test_api_without_token_works_as_before(client: TestClient) -> None:
    """No token configured → open dev mode, no auth headers needed."""
    assert client.get("/health").status_code == 200
    response = client.post("/sessions", json={"task_text": "DE analysis of rice RNA-seq"})
    assert response.status_code == 201
    assert client.get("/pipelines").status_code == 200


def test_api_with_token_rejects_missing_or_wrong(token_client: TestClient) -> None:
    """Token set → protected routes 401 without/with a wrong bearer token."""
    assert token_client.get("/pipelines").status_code == 401
    wrong = {"Authorization": "Bearer nope"}
    assert token_client.get("/pipelines", headers=wrong).status_code == 401
    response = token_client.post("/sessions", json={"task_text": "x"})
    assert response.status_code == 401


def test_api_with_token_accepts_correct_bearer(token_client: TestClient) -> None:
    """Token set → correct bearer token grants access (200/201)."""
    headers = {"Authorization": "Bearer secret-token"}
    assert token_client.get("/pipelines", headers=headers).status_code == 200
    response = token_client.post("/sessions", json={"task_text": "DE analysis"}, headers=headers)
    assert response.status_code == 201


def test_health_and_ready_open_without_token(token_client: TestClient) -> None:
    """/health and /ready stay unauthenticated even when a token is set."""
    assert token_client.get("/health").status_code == 200
    assert token_client.get("/ready").status_code == 200


def test_api_token_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """``LOOM_API_TOKEN`` env var is picked up by LoomConfig."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("LOOM_API_TOKEN", "env-token")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    make_data_dir(tmp_path)
    config = graph_config(tmp_path)
    assert config.api_token == "env-token"
    client = TestClient(create_app(config))
    assert client.get("/pipelines").status_code == 401
    headers = {"Authorization": "Bearer env-token"}
    assert client.get("/pipelines", headers=headers).status_code == 200


class _LifecycleSpyService:
    """Duck-typed service recording lifespan startup/shutdown calls."""

    def __init__(self) -> None:
        self.resume_calls = 0
        self.shutdown_calls = 0

    def resume_running_sessions(self) -> None:
        self.resume_calls += 1

    def shutdown(self) -> None:
        self.shutdown_calls += 1


def test_lifespan_resumes_on_startup_and_shuts_down_on_exit(tmp_path) -> None:
    """Lifespan (audit fix №15): startup resumes interrupted sessions; on
    context exit the shutdown phase calls ``service.shutdown()``."""
    make_data_dir(tmp_path)
    config = graph_config(tmp_path)
    spy = _LifecycleSpyService()
    app = create_app(config, service=spy)
    with TestClient(app) as client:
        # Startup phase ran before the first request: resume side effect done,
        # shutdown not yet.
        assert spy.resume_calls == 1
        assert spy.shutdown_calls == 0
        assert client.get("/health").status_code == 200
    # Shutdown phase ran exactly once when the app context exited.
    assert spy.resume_calls == 1
    assert spy.shutdown_calls == 1


def test_lifespan_closes_store_on_shutdown(tmp_path) -> None:
    """T10.9: the shutdown phase also closes the SessionStore connection."""
    make_data_dir(tmp_path)
    config = graph_config(tmp_path)
    spy = _LifecycleSpyService()
    app = create_app(config, service=spy)
    with TestClient(app) as client:
        store = app.state.store
        assert client.get("/health").status_code == 200
    # After the lifespan exit the store connection is closed: any query fails.
    with pytest.raises(sqlite3.ProgrammingError):
        store.get_session("no-such-session")


# -- T15: observability (/metrics, request-id middleware, JSON logging) ------


def test_metrics_endpoint_exposes_counters(client: TestClient) -> None:
    """/metrics returns the Prometheus text exposition with the T15 families."""
    client.post("/sessions", json={"task_text": "t"})
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    # A gauge: sessions leave the status bucket when they finish.
    assert "# TYPE loom_sessions_total gauge" in body
    assert 'loom_sessions_total{status="pending"} 1' in body
    assert "# TYPE loom_run_duration_seconds summary" in body
    assert "loom_run_duration_seconds_count 0" in body
    assert "# TYPE loom_session_errors_total counter" in body
    assert "loom_session_errors_total 0" in body


def test_metrics_after_completed_run(client: TestClient, tmp_path) -> None:
    """A completed run moves the session counter to `done` and records a
    run duration (costs.compute_seconds, WP6)."""
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    client.post(
        f"/sessions/{session_id}/task",
        json={"analysis_yaml": ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
    )
    store = client.app.state.store
    assert run_once(store, client.app.state.service, client.app.state.config)
    assert wait_for_status(store, session_id, {"done"}) == "done"

    body = client.get("/metrics").text
    assert 'loom_sessions_total{status="done"} 1' in body
    assert "loom_run_duration_seconds_count 1" in body


def test_request_id_header_echoed_and_generated(client: TestClient) -> None:
    """The middleware echoes an incoming X-Request-ID and generates a fresh
    uuid4 hex when the header is absent."""
    echoed = client.get("/health", headers={"X-Request-ID": "test-rid-123"})
    assert echoed.headers["x-request-id"] == "test-rid-123"
    generated = client.get("/health")
    request_id = generated.headers["x-request-id"]
    assert len(request_id) == 32
    assert all(c in "0123456789abcdef" for c in request_id)


def test_json_log_formatter_includes_request_id() -> None:
    """JsonFormatter emits one JSON object per line with the T15 fields and
    the request id from the contextvar."""
    from loom.server.api import JsonFormatter, request_id_var

    record = logging.LogRecord("loom.test", logging.INFO, __file__, 1, "hello %s", ("world",), None)
    formatter = JsonFormatter()
    token = request_id_var.set("rid-42")
    try:
        payload = json.loads(formatter.format(record))
    finally:
        request_id_var.reset(token)
    assert payload["message"] == "hello world"
    assert payload["request_id"] == "rid-42"
    assert payload["level"] == "INFO"
    assert payload["logger"] == "loom.test"
    assert "timestamp" in payload


# ------------------------------------------------------- bind safety (P0-1, post-review)
#
# The agent executes LLM-generated Python in-process, so an unauthenticated
# non-loopback bind is remote code execution. The rule is fail-closed with an
# explicit opt-out for trusted lab networks.


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.53", "localhost", "::1", "[::1]"])
def test_is_loopback_host_accepts_loopback(host: str) -> None:
    from loom.server.api import is_loopback_host

    assert is_loopback_host(host) is True


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "10.0.0.5", "lab.example.org", ""])
def test_is_loopback_host_rejects_public_or_unknown(host: str) -> None:
    from loom.server.api import is_loopback_host

    assert is_loopback_host(host) is False


def test_secure_bind_refuses_public_bind_without_token() -> None:
    from loom.server.api import require_secure_bind

    with pytest.raises(ValueError, match="LOOM_API_TOKEN"):
        require_secure_bind("0.0.0.0", LoomConfig())


def test_secure_bind_allows_public_bind_with_token() -> None:
    from loom.server.api import require_secure_bind

    token = "0123456789abcdef0123456789abcdef"
    require_secure_bind("0.0.0.0", LoomConfig(api_token=token))  # must not raise


def test_secure_bind_rejects_placeholder_token() -> None:
    """The token shipped in .env.example must not satisfy the gate (P0-1)."""
    from loom.server.api import require_secure_bind

    with pytest.raises(ValueError, match="placeholder"):
        require_secure_bind("0.0.0.0", LoomConfig(api_token="change-me-to-a-long-random-string"))
    with pytest.raises(ValueError, match="placeholder"):
        require_secure_bind("0.0.0.0", LoomConfig(api_token="short"))


def test_secure_bind_allows_loopback_without_token() -> None:
    from loom.server.api import require_secure_bind

    require_secure_bind("127.0.0.1", LoomConfig())  # must not raise


def test_secure_bind_honours_explicit_opt_out() -> None:
    from loom.server.api import require_secure_bind

    require_secure_bind("0.0.0.0", LoomConfig(allow_insecure_bind=True))  # must not raise


def test_allow_insecure_bind_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOM_ALLOW_INSECURE_BIND", "yes")
    assert LoomConfig().allow_insecure_bind is True
    monkeypatch.setenv("LOOM_ALLOW_INSECURE_BIND", "0")
    assert LoomConfig().allow_insecure_bind is False


def test_serve_exits_1_on_insecure_bind(monkeypatch: pytest.MonkeyPatch) -> None:
    """`loom serve --host 0.0.0.0` without a token must fail fast (P0-1)."""
    from typer.testing import CliRunner

    from loom.cli.main import app

    monkeypatch.delenv("LOOM_API_TOKEN", raising=False)
    monkeypatch.delenv("LOOM_ALLOW_INSECURE_BIND", raising=False)
    result = CliRunner().invoke(app, ["serve", "--host", "0.0.0.0", "--no-worker"])
    assert result.exit_code == 1
    assert "LOOM_API_TOKEN" in result.output


# --- explicit run routes (Task 8, spec section 4.10) --------------------------


def _open_run(client: TestClient, tmp_path):
    """A session with one open RunRecord of a stored plan (the crash case)."""
    from loom.execution.ledger import InputManifest, RunLedger
    from loom.execution.models import PlanProposal

    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    store, service = client.app.state.store, client.app.state.service
    plan_service = service.recovery_plan_service(session_id)
    plan = plan_service.compile_proposal(
        PlanProposal.model_validate(
            {
                "goal": "QC",
                "steps": [
                    {
                        "id": "step-a",
                        # A pipeline without a reference: this fixture exists
                        # for the cancel/accept plumbing, and a text-only
                        # session cannot supply a reference-required one.
                        "pipeline": "qc-fastq",
                    }
                ],
            }
        )
    )
    plan_service.save(plan)
    ledger = RunLedger(store, owner_instance_id="old-owner", boot_id="old-boot")
    work_dir = tmp_path / "work" / "attempt-1"
    record = ledger.prepare(plan, plan.steps[0], 1, str(work_dir), InputManifest.empty())
    return session_id, record, plan, work_dir, ledger


def test_cancelling_an_open_run_records_it_and_audits_the_operator(
    client: TestClient, tmp_path
) -> None:
    session_id, record, _plan, _work_dir, _ledger = _open_run(client, tmp_path)

    response = client.post(f"/sessions/{session_id}/runs/{record.run_id}/cancel")

    assert response.status_code == 200
    body = response.json()
    assert body["run_id"] == record.run_id
    assert body["state"] == "cancelled"
    audit = client.app.state.store.list_audit(session_id=session_id)
    assert any(row["action"] == "run.cancel" for row in audit)


def test_cancelling_an_unknown_or_terminal_run_is_refused(client: TestClient, tmp_path) -> None:
    session_id, record, _plan, _work_dir, _ledger = _open_run(client, tmp_path)

    missing = client.post(f"/sessions/{session_id}/runs/run-nope/cancel")
    assert missing.status_code == 409
    assert client.post(f"/sessions/{session_id}/runs/{record.run_id}/cancel").status_code == 200
    again = client.post(f"/sessions/{session_id}/runs/{record.run_id}/cancel")
    assert again.status_code == 409


def test_accepting_a_verified_run_without_an_exit_code_is_an_explicit_route(
    client: TestClient, tmp_path
) -> None:
    from loom.execution.ledger import RunState, VerificationState
    from loom.execution.outputs import verify_outputs
    from tests.support.fake_step_runner import materialize_outputs

    session_id, record, plan, work_dir, ledger = _open_run(client, tmp_path)
    ledger.mark_launch_lock(record.run_id, str(work_dir / "launch.lock"))
    ledger.mark_running(record.run_id, 4242)
    materialize_outputs(plan.steps[0], work_dir)
    verification = verify_outputs(plan.steps[0], work_dir)
    ledger.freeze_outputs(record.run_id, verification.hashes)
    ledger.mark_verification(record.run_id, VerificationState.VERIFIED)
    ledger.finish(record.run_id, RunState.VERIFIED_WITHOUT_EXIT_CODE)

    refused = client.post(f"/sessions/{session_id}/runs/run-nope/accept")
    assert refused.status_code == 409

    response = client.post(f"/sessions/{session_id}/runs/{record.run_id}/accept")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "accepted_without_exit_code"
    assert body["exit_code"] is None
    store = client.app.state.store
    audit = store.list_audit(session_id=session_id)
    assert any(row["action"] == "run.accept_unverified_exit" for row in audit)
    warnings = [event for event in store.get_events(session_id) if event["kind"] == "warning"]
    assert warnings and json.loads(warnings[-1]["payload"])["code"] == "exit_code_unknown"


# -- 2026-11-12 audit: /ready, loopback origin, pipeline estimate, promotion --


def test_ready_probe_is_cached_between_requests(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """One Nextflow probe serves many /ready calls (the route is unauthenticated).

    Probing per call meant starting a JVM (1-60 s) for every monitoring request;
    the TTL cache is what keeps a readiness poll cheap.
    """
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LOOM_SOURCE", "OpenAI")
    calls: list[int] = []

    def probe(config: object) -> str:
        calls.append(1)
        return "24.04.0"

    monkeypatch.setattr(api_module, "check_nextflow", probe, raising=True)
    app = create_app(graph_config(tmp_path))
    client = TestClient(app)

    assert client.get("/ready").status_code == 200
    assert client.get("/ready").status_code == 200
    assert len(calls) == 1


async def test_ready_probe_does_not_block_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """A slow probe must not freeze /health (and therefore SSE) any more.

    Before the fix the route called the blocking probe on the event loop: three
    concurrent /ready requests took 9 s each and /health was blocked for 8.5 s.
    """
    import asyncio
    import time as time_module

    import httpx

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LOOM_SOURCE", "OpenAI")

    def slow_probe(config: object) -> str:
        time_module.sleep(0.4)
        return "24.04.0"

    monkeypatch.setattr(api_module, "check_nextflow", slow_probe, raising=True)
    app = create_app(graph_config(tmp_path))
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as ac:
        ready_task = asyncio.create_task(ac.get("/ready"))
        await asyncio.sleep(0.05)
        started = time_module.monotonic()
        health = await ac.get("/health")
        elapsed = time_module.monotonic() - started
        ready = await ready_task

    assert health.status_code == 200
    assert ready.status_code == 200
    assert elapsed < 0.2, f"/health waited {elapsed:.3f}s behind /ready"


def test_loopback_peer_rejects_a_foreign_host_header(tmp_path) -> None:
    """DNS rebinding: the peer is loopback but the Host names the attacker.

    A loopback caller needs no credential, so the Host header is the only thing
    telling the operator's browser apart from a page it happens to have open.
    """
    app = create_app(graph_config(tmp_path, api_token="s3cret"))
    client = TestClient(app, client=("127.0.0.1", 50000))

    rejected = client.get("/sessions", headers={"host": "evil.example"})
    assert rejected.status_code == 403
    assert "LOOM_ALLOWED_HOSTS" in rejected.json()["detail"]

    assert client.get("/sessions", headers={"host": "localhost:8000"}).status_code == 200
    assert client.get("/sessions", headers={"host": "127.0.0.1:8000"}).status_code == 200


def test_loopback_peer_accepts_a_declared_proxy_host(tmp_path) -> None:
    """A same-host reverse proxy is a supported deployment, once declared."""
    app = create_app(graph_config(tmp_path, api_token="s3cret", allowed_hosts=["loom.lab.example"]))
    client = TestClient(app, client=("127.0.0.1", 50000))

    response = client.get("/sessions", headers={"host": "loom.lab.example"})
    assert response.status_code == 200


def test_loopback_unsafe_methods_reject_a_cross_site_origin(tmp_path) -> None:
    """The Origin/Sec-Fetch-Site check now runs before the loopback shortcut."""
    app = create_app(graph_config(tmp_path, api_token="s3cret"))
    client = TestClient(app, client=("127.0.0.1", 50000))

    # A real browser on the operator's machine: Host is loopback (the proxy or
    # the page itself), so the Host rule passes and the Origin rule decides.
    browser = {"host": "localhost:8000"}

    foreign = client.post("/system/drain", headers={**browser, "origin": "http://evil.example"})
    assert foreign.status_code == 403

    null_origin = client.post("/system/drain", headers={**browser, "origin": "null"})
    assert null_origin.status_code == 403

    cross_site = client.post("/system/drain", headers={**browser, "sec-fetch-site": "cross-site"})
    assert cross_site.status_code == 403

    # The Vite dev server proxies with changeOrigin:false, so both the Host and
    # the Origin stay on localhost:5173 -- still the operator's own machine.
    dev = client.post(
        "/system/drain",
        headers={"host": "localhost:5173", "origin": "http://localhost:5173"},
    )
    assert dev.status_code == 200

    # A CLI or a script sends no Origin at all.
    assert client.post("/system/drain", headers=browser).status_code == 200


def test_pipeline_estimate_reports_history_and_manifest_resources(client: TestClient) -> None:
    """GET /pipelines/{name}/estimate is the route the SPA has always called."""
    store = client.app.state.store
    for seconds in (10.0, 30.0):
        session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
        store.set_pipeline_name(session_id, "qc-fastq")
        store.update_status(session_id, "done")
        store.add_cost(session_id, "openai", 0, 0, seconds)

    body = client.get("/pipelines/qc-fastq/estimate").json()
    assert body["pipeline"] == "qc-fastq"
    assert body["available"] is True
    assert body["samples"] == 2
    assert body["seconds_min"] == 10.0
    assert body["seconds_max"] == 30.0
    assert body["seconds_median"] == 20.0
    assert body["resources"] == {"cpus": 2, "memory_gb": 4}


def test_pipeline_estimate_without_history_is_explicit(client: TestClient) -> None:
    """A clean install answers available=False instead of a bare 404."""
    body = client.get("/pipelines/qc-fastq/estimate").json()
    assert body["available"] is False
    assert body["samples"] == 0
    assert body["seconds_median"] is None
    assert body["resources"] == {"cpus": 2, "memory_gb": 4}


def test_audit_verify_calls_a_fresh_journal_empty_not_broken(client: TestClient) -> None:
    """A fresh install has no rows and no key: that is "empty", not "tampered"."""
    body = client.get("/audit/verify").json()
    assert body["ok"] is False  # an empty journal is not evidence of integrity
    assert body["empty"] is True
    assert "empty" in body["reason"]
    assert body["key_present"] is False

    client.app.state.store.add_audit("pilot", "test.action", None, "detail")
    verified = client.get("/audit/verify").json()
    assert verified["ok"] is True
    assert verified["empty"] is False
    assert verified["key_present"] is True


def test_lifespan_retries_a_stalled_session(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Recovery retries after startup: a killed process leaves a live lease.

    The startup pass runs once, immediately, while the dead process's lease is
    still within its TTL; without the periodic sweep a --no-worker deployment
    would never pick the session up (2026-11-12 audit, P1-2).
    """
    calls: list[int] = []

    class FakeService:
        def resume_running_sessions(self) -> list[str]:
            return []

        def sweep_stalled_sessions(self) -> list[str]:
            calls.append(1)
            return ["s1"] if len(calls) == 1 else []

        def shutdown(self, wait: bool = True) -> None:
            return None

    monkeypatch.setattr(api_module, "_RECOVERY_SWEEP_INTERVAL_S", 0.01, raising=True)
    app = create_app(graph_config(tmp_path), service=FakeService())

    with TestClient(app) as running:
        time.sleep(0.1)
        assert running.get("/health").status_code == 200

    assert calls, "the sweep must run while the app is up"

    # The task is cancelled on shutdown: no further sweeps on a closing store.
    ticks = len(calls)
    time.sleep(0.05)
    assert len(calls) == ticks


def test_loopback_origin_is_enforced_without_any_credential(tmp_path) -> None:
    """The default `loom serve` (no token, no password) is where this matters.

    The credential-less branch returns early; the check used to sit after it, so
    the P1 was still open in exactly the deployment the audit named (review of
    the fixes, 2026-11-12).
    """
    app = create_app(graph_config(tmp_path))  # no token, no password
    client = TestClient(app, client=("127.0.0.1", 50000))

    assert client.get("/sessions", headers={"host": "evil.example"}).status_code == 403
    assert (
        client.post(
            "/system/drain", headers={"host": "localhost:8000", "origin": "http://evil.example"}
        ).status_code
        == 403
    )

    # The operator's own page is still open: no login on the laptop.
    assert client.get("/sessions", headers={"host": "localhost:8000"}).status_code == 200
    assert client.post("/system/drain", headers={"host": "localhost:8000"}).status_code == 200


def test_loopback_host_and_origin_edge_cases(tmp_path) -> None:
    """Absolute DNS names, same-site ports and a declared proxy name stay usable."""
    app = create_app(graph_config(tmp_path, api_token="s3cret"))
    client = TestClient(app, client=("127.0.0.1", 50000))

    # "localhost." is the absolute form of the same name a browser may send.
    assert client.get("/sessions", headers={"host": "localhost.:8000"}).status_code == 200

    # same-site = another port on the operator's machine (a local dev tool).
    same_site = client.post(
        "/system/drain",
        headers={
            "host": "localhost:8000",
            "sec-fetch-site": "same-site",
            "origin": "http://localhost:3000",
        },
    )
    assert same_site.status_code == 200

    # A same-host proxy that rewrites Host: the operator declares both names.
    proxied = create_app(
        graph_config(
            tmp_path, api_token="s3cret", allowed_hosts=["api.internal", "loom.lab.example"]
        )
    )
    proxy_client = TestClient(proxied, client=("127.0.0.1", 50000))
    behind_proxy = proxy_client.post(
        "/system/drain",
        headers={"host": "api.internal", "origin": "https://loom.lab.example"},
    )
    assert behind_proxy.status_code == 200


def test_ready_caches_a_failed_probe(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """A missing binary must not become a probe storm either.

    The docstring promised failures were cached; they were not, so every
    monitoring call started another subprocess (review of the fixes).
    """
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LOOM_SOURCE", "OpenAI")
    calls: list[int] = []

    def boom(config: object) -> str:
        calls.append(1)
        raise RuntimeError("nextflow binary not found")

    monkeypatch.setattr(api_module, "check_nextflow", boom, raising=True)
    client = TestClient(create_app(graph_config(tmp_path)))

    for _ in range(3):
        assert client.get("/ready").status_code == 503
    assert len(calls) == 1
