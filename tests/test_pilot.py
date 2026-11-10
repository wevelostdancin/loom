"""Pilot-mode contracts: data roots, modes, inbox, export, demo."""

from __future__ import annotations

import io
import json
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

import loom.server.api as api_module
from loom.core.config import LoomConfig, NextflowConfig
from loom.pilot import (
    browse,
    validate_analysis_inputs,
    validate_data_dir,
)
from loom.provenance.report import mode_notice
from loom.queue.worker import run_once
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService
from tests.conftest import FakeLLM
from tests.support.fake_step_runner import (
    FakeStepRunner,
    pinned_references,
)

ROOT = Path(__file__).resolve().parents[1]
ANALYSIS = """\
schema_version: 1
pipeline: rnaseq-de-rice
session: pilot
inputs: {}
follow_up: null
"""


@pytest.fixture()
def pilot_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LOOM_SOURCE", "OpenAI")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    data_root = tmp_path / "data"
    (data_root / "study" / "fastq").mkdir(parents=True)
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        artifact_root=str(tmp_path / "runs"),
        data_roots=[str(data_root)],
        actor="pilot-tester",
        demo_path=str(ROOT / "examples" / "synthetic-rnaseq"),
        references_path=str(pinned_references(tmp_path)),
        nextflow=NextflowConfig(work_dir=str(tmp_path / "work")),
    )
    app = create_app(config)
    app.state.service = SessionRunnerService(
        app.state.store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>ok</solution>")]),
        step_runner=FakeStepRunner(),
    )
    yield app, data_root
    app.state.store.close()


def test_report_mode_notice_is_explicit() -> None:
    assert "Authoritative reproduction" in mode_notice("reproduce")
    assert "Exploratory run" in mode_notice("explore")
    assert mode_notice(None) == ""


def test_data_roots_are_contained(pilot_app, tmp_path: Path) -> None:
    app, data_root = pilot_app
    config = app.state.config

    listing = browse(config, str(data_root))
    assert [entry["name"] for entry in listing["entries"]] == ["study"]
    nested = browse(config, str(data_root), "study")
    assert [entry["name"] for entry in nested["entries"]] == ["fastq"]

    selected = validate_data_dir(config, str(data_root / "study"))
    assert selected == str((data_root / "study").resolve())

    with pytest.raises(ValueError):
        browse(config, str(data_root), "../escape")
    with pytest.raises(ValueError):
        validate_data_dir(config, str(tmp_path))
    with pytest.raises(ValueError):
        browse(config, str(tmp_path))

    with pytest.raises(ValueError):
        validate_analysis_inputs(config, {"fastq_dir": str(tmp_path / "outside")})
    validate_analysis_inputs(config, {"fastq_dir": str(data_root / "study")})


def test_data_picker_disabled_without_roots(tmp_path: Path) -> None:
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    with pytest.raises(ValueError, match="disabled"):
        validate_data_dir(config, str(tmp_path))
    validate_analysis_inputs(config, {"x": "/anywhere"})


def test_reproduce_requires_explicit_manifest(pilot_app) -> None:
    app, data_root = pilot_app
    client = TestClient(app)

    response = client.post("/sessions", json={"task_text": "find a pipeline", "mode": "reproduce"})
    assert response.status_code == 422
    assert "analysis.yaml" in response.json()["detail"]

    selector_manifest = ANALYSIS.replace("pipeline: rnaseq-de-rice", "pipeline: null")
    response = client.post(
        "/sessions", json={"analysis_yaml": selector_manifest, "mode": "reproduce"}
    )
    assert response.status_code == 422

    created = client.post("/sessions", json={"analysis_yaml": ANALYSIS, "mode": "reproduce"})
    assert created.status_code == 201
    session = client.get(f"/sessions/{created.json()['session_id']}").json()["session"]
    assert session["mode"] == "reproduce"

    outside = client.post(
        "/sessions",
        json={"task_text": "x", "mode": "explore", "data_dir": str(data_root.parent)},
    )
    assert outside.status_code == 422
    assert "outside" in outside.json()["detail"]

    inside = client.post(
        "/sessions",
        json={
            "task_text": "x",
            "mode": "explore",
            "data_dir": str(data_root / "study"),
        },
    )
    assert inside.status_code == 201
    detail = client.get(f"/sessions/{inside.json()['session_id']}").json()
    assert detail["session"]["data_dir"] == str((data_root / "study").resolve())


def test_reproduce_expected_files_use_selected_folder(pilot_app) -> None:
    app, data_root = pilot_app
    client = TestClient(app)
    study = data_root / "study" / "expected"
    study.mkdir(parents=True)
    (study / "de_genes.txt").write_text("SYNTH_G01\n", encoding="utf-8")
    manifest = """\
schema_version: 1
pipeline: rnaseq-de-rice
session: pilot-expected
inputs: {}
expected_results:
  de_genes: expected/de_genes.txt
follow_up: null
"""
    created = client.post(
        "/sessions",
        json={
            "analysis_yaml": manifest,
            "mode": "reproduce",
            "data_dir": str(data_root / "study"),
        },
    )
    assert created.status_code == 201
    session_id = created.json()["session_id"]
    submitted = client.post(
        f"/sessions/{session_id}/task",
        json={"analysis_yaml": manifest, "mode": "reproduce"},
    )
    assert submitted.status_code == 200
    assert app.state.store.get_session(session_id)["manifest_dir"] == str(
        (data_root / "study").resolve()
    )

    empty = data_root / "empty"
    empty.mkdir()
    rejected = client.post(
        "/sessions",
        json={"analysis_yaml": manifest, "mode": "reproduce", "data_dir": str(empty)},
    )
    assert rejected.status_code == 422
    assert "expected_results.de_genes" in rejected.json()["detail"]


def test_inbox_reports_the_waiting_age(pilot_app) -> None:
    app, _ = pilot_app
    client = TestClient(app)
    session_id = client.post("/sessions", json={"task_text": "needs me"}).json()["session_id"]
    app.state.store.set_pending(session_id, "plan", "{}")
    app.state.store.update_status(session_id, "waiting_hitl")
    old = (datetime.now(UTC) - timedelta(hours=30)).isoformat()
    with app.state.store._lock:
        app.state.store._conn.execute(
            "UPDATE hitl_pending SET created_at = ? WHERE session_id = ?", (old, session_id)
        )
        app.state.store._conn.commit()

    inbox = client.get("/inbox").json()
    item = next(row for row in inbox["items"] if row["session_id"] == session_id)
    assert item["age_hours"] >= 29
    assert inbox["waiting"] == len(inbox["items"])
    # No SLA timer: the run keeps waiting for a human.
    assert app.state.store.get_session(session_id)["status"] == "waiting_hitl"


def test_export_package_contains_evidence(pilot_app) -> None:
    app, _ = pilot_app
    client = TestClient(app)
    session_id = client.post("/sessions", json={"task_text": "export"}).json()["session_id"]
    key = app.state.artifacts.put_bytes(session_id, "report.md", b"# Report")
    app.state.store.add_artifact(session_id, "report", key)
    app.state.store.save_verdict(session_id, "reproduced", json.dumps({"x": 0.9}), 0)

    response = client.get(f"/sessions/{session_id}/export")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = set(archive.namelist())
        assert {"report.md", "verdict.json", "session.json", "audit.json", "manifest.json"} <= names
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["files"]["report.md"]["sha256"]
        readme = archive.read("README.txt").decode()
        assert "Exploratory run" in readme


def test_pipeline_estimate_is_honest(pilot_app) -> None:
    app, _ = pilot_app
    client = TestClient(app)
    empty = client.get("/pipelines/rnaseq-de-rice/estimate").json()
    assert empty["available"] is False
    assert empty["samples"] == 0
    assert client.get("/pipelines/does-not-exist/estimate").status_code == 404

    session_id = "estimate-1"
    app.state.store.create_session(
        session_id,
        source="interactive",
        task_text="t",
        mode="reproduce",
        pipeline_name="rnaseq-de-rice",
    )
    app.state.store.update_status(session_id, "done")
    app.state.store.add_cost(session_id, "compute", 0, 0, 120.0)
    estimate = client.get("/pipelines/rnaseq-de-rice/estimate").json()
    assert estimate["available"] is True
    assert estimate["samples"] == 1
    assert estimate["seconds_median"] == 120.0


def test_demo_creates_reproduce_session(pilot_app) -> None:
    app, _ = pilot_app
    client = TestClient(app)
    response = client.post("/demo")
    assert response.status_code == 201
    body = response.json()
    assert body["mode"] == "reproduce"
    detail = client.get(f"/sessions/{body['session_id']}").json()
    assert detail["session"]["source"] == "demo"
    assert detail["session"]["mode"] == "reproduce"
    assert detail["session"]["actor"] == "pilot-tester"
    assert any(
        row["action"] == "demo.create"
        for row in app.state.store.list_audit(session_id=body["session_id"])
    )
    # The demo bundle is self-contained: its local registry and reference
    # registry are used instead of the deployment defaults.
    _analysis, pipeline, reference, registry = app.state.service._load_context(body["session_id"])
    assert pipeline is not None and pipeline.name == "synthetic-rnaseq"
    assert reference is not None and reference.organism == "Synthetic_yeast"
    assert "synthetic-rnaseq" in {entry.name for entry in registry.entries()}


def test_the_demo_runs_to_done_with_its_report_and_crate(pilot_app) -> None:
    """The one-click demo is a deterministic plan: report + crate, no graph."""
    app, _ = pilot_app
    client = TestClient(app)
    created = client.post("/demo")
    assert created.status_code == 201
    session_id = created.json()["session_id"]
    store = app.state.store
    # A tracing runner: a verified success without its trace is not done.
    service = SessionRunnerService(
        store,
        app.state.config,
        llm=FakeLLM([AIMessage(content="<solution>unused</solution>")]),
        step_runner=FakeStepRunner(trace=True),
    )
    try:
        assert run_once(store, service, app.state.config) is True
        deadline = time.time() + 20
        while time.time() < deadline:
            status = store.get_session(session_id)["status"]
            if status in {"done", "failed"}:
                break
            time.sleep(0.05)
        assert store.get_session(session_id)["status"] == "done"
        kinds = {row["kind"] for row in store.get_artifacts(session_id)}
        assert {"report", "ro_crate"} <= kinds
        report = client.get(f"/sessions/{session_id}/report")
        assert report.status_code == 200
        assert "synthetic-rnaseq" in report.text
    finally:
        service.shutdown()
