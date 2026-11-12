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
from loom.intake.roots import browse, validate_analysis_inputs, validate_data_dir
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
    assert inbox["waiting"] == sum(1 for row in inbox["items"] if row["notification_id"] is None)
    # No SLA timer: the run keeps waiting for a human.
    assert app.state.store.get_session(session_id)["status"] == "waiting_hitl"


def test_inbox_notices_can_be_dismissed(pilot_app) -> None:
    """A finished-job notice is a fact: it counts separately and can be cleared."""
    app, _ = pilot_app
    client = TestClient(app)
    session_id = client.post("/sessions", json={"task_text": "notice"}).json()["session_id"]
    app.state.store.update_status(session_id, "done")
    app.state.store.add_notification(session_id, "job_done", {"job_id": "j1", "exit_code": 0})

    inbox = client.get("/inbox").json()
    assert inbox["notices"] == 1
    assert inbox["waiting"] == 0
    notice = next(item for item in inbox["items"] if item["notification_id"] is not None)

    dismissed = client.post(f"/inbox/notifications/{notice['notification_id']}/dismiss")

    assert dismissed.status_code == 200
    assert client.get("/inbox").json()["items"] == []
    assert client.post("/inbox/notifications/999999/dismiss").status_code == 404


def test_inbox_clear_can_target_one_session(pilot_app) -> None:
    app, _ = pilot_app
    client = TestClient(app)
    first = client.post("/sessions", json={"task_text": "first"}).json()["session_id"]
    second = client.post("/sessions", json={"task_text": "second"}).json()["session_id"]
    for session_id in (first, second):
        app.state.store.update_status(session_id, "done")
        app.state.store.add_notification(session_id, "job_done", {"job_id": session_id})

    response = client.post(f"/inbox/clear?session_id={first}")

    assert response.status_code == 200
    remaining = client.get("/inbox").json()["items"]
    assert [row["session_id"] for row in remaining] == [second]


def test_inbox_dismiss_audits_the_notice_session(pilot_app) -> None:
    """A dismissal belongs to the run whose notice it removed, not to no run."""
    app, _ = pilot_app
    client = TestClient(app)
    session_id = client.post("/sessions", json={"task_text": "audit"}).json()["session_id"]
    app.state.store.update_status(session_id, "done")
    app.state.store.add_notification(session_id, "job_done", {"job_id": "j1"})
    notice = next(
        item for item in client.get("/inbox").json()["items"] if item["notification_id"] is not None
    )

    client.post(f"/inbox/notifications/{notice['notification_id']}/dismiss")

    rows = [
        row
        for row in app.state.store.list_audit(session_id=session_id)
        if row["action"] == "inbox.dismiss"
    ]
    assert [row["session_id"] for row in rows] == [session_id]


def test_inbox_clear_of_nothing_writes_no_audit_row(pilot_app) -> None:
    """An action that changed nothing is noise in the tamper-evident chain."""
    app, _ = pilot_app
    client = TestClient(app)
    session_id = client.post("/sessions", json={"task_text": "empty inbox"}).json()["session_id"]

    response = client.post(f"/inbox/clear?session_id={session_id}")

    assert response.json() == {"dismissed": 0}
    rows = [
        row
        for row in app.state.store.list_audit(session_id=session_id)
        if row["action"] == "inbox.clear"
    ]
    assert rows == []


def test_delete_session_drops_its_inbox_notices(pilot_app) -> None:
    """A deleted run must not leave notices that wake the badge but are invisible."""
    app, _ = pilot_app
    client = TestClient(app)
    session_id = client.post("/sessions", json={"task_text": "gone"}).json()["session_id"]
    app.state.store.update_status(session_id, "done")
    app.state.store.add_notification(session_id, "job_done", {"job_id": "j1"})
    assert client.get("/inbox").json()["notices"] == 1

    assert app.state.store.delete_session(session_id) is True

    assert client.get("/inbox").json()["items"] == []
    assert app.state.store.notifications_after(0) == []


def test_inbox_clear_of_an_unknown_session_is_404(pilot_app) -> None:
    """An unknown session is a 404 here too, like /audit: not a silent no-op."""
    app, _ = pilot_app
    client = TestClient(app)

    response = client.post("/inbox/clear?session_id=nope")

    assert response.status_code == 404


def test_reject_publishes_hitl_resolved(pilot_app, monkeypatch) -> None:
    """A rejection must wake the global inbox stream, not only clear the row."""
    app, _ = pilot_app
    client = TestClient(app)
    session_id = client.post("/sessions", json={"task_text": "reject me"}).json()["session_id"]
    app.state.store.set_pending(session_id, "plan", "{}")
    app.state.store.update_status(session_id, "waiting_hitl")
    monkeypatch.setattr(app.state.service, "_submit", lambda *args, **kwargs: None)

    response = client.post(f"/sessions/{session_id}/reject", json={"type": "plan", "comment": "no"})

    assert response.status_code == 200
    kinds = [
        event["kind"] for event in client.get(f"/sessions/{session_id}/journal").json()["events"]
    ]
    assert "hitl_resolved" in kinds


def test_a_streamed_delta_never_appears_in_the_journal(pilot_app) -> None:
    """R2-A1: a reload replays the journal, so answer chunks must not be in it."""
    app, _ = pilot_app
    client = TestClient(app)
    session_id = client.post("/sessions", json={"task_text": "stream"}).json()["session_id"]
    events = app.state.service.events
    events.publish_ephemeral(session_id, "answer_delta", {"text_delta": "ток"})
    events.publish(session_id, "stage", {"node": "plan"})

    page = client.get(f"/sessions/{session_id}/journal").json()

    assert [event["kind"] for event in page["events"]] == ["stage"]
    assert page["events"][0]["seq"] == 1


def test_export_package_contains_evidence(pilot_app) -> None:
    app, _ = pilot_app
    client = TestClient(app)
    session_id = client.post("/sessions", json={"task_text": "export"}).json()["session_id"]
    key = app.state.artifacts.put_bytes(session_id, "report.md", b"# Report")
    app.state.store.add_artifact(session_id, "report", key)
    app.state.store.save_verdict(session_id, "reproduced", json.dumps({"x": 0.9}), 0)
    # The run's actual results live in the workspace, not in the artifact table.
    workspace = Path(app.state.config.artifact_root) / session_id / "workspace"
    (workspace / "plots").mkdir(parents=True)
    (workspace / "plots" / "plot-1.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (workspace / "logs").mkdir()
    (workspace / "logs" / "run.log").write_text("done\n", encoding="utf-8")
    app.state.store.append_event(session_id, "stage", json.dumps({"node": "plan"}))

    response = client.get(f"/sessions/{session_id}/export")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = set(archive.namelist())
        assert {"report.md", "verdict.json", "session.json", "audit.json", "manifest.json"} <= names
        assert {"workspace/plots/plot-1.png", "workspace/logs/run.log"} <= names
        assert "journal/events.jsonl" in names
        assert b"plan" in archive.read("journal/events.jsonl")
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["files"]["report.md"]["sha256"]
        assert manifest["files"]["workspace/plots/plot-1.png"]["sha256"]
        readme = archive.read("README.txt").decode()
        assert "Exploratory run" in readme


def test_export_all_packages_every_session(pilot_app) -> None:
    app, _ = pilot_app
    client = TestClient(app)
    first = client.post("/sessions", json={"task_text": "first"}).json()["session_id"]
    second = client.post("/sessions", json={"task_text": "second"}).json()["session_id"]

    response = client.get("/export/all")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = set(archive.namelist())
        assert {"index.json", "README.txt"} <= names
        assert {f"sessions/{first}.zip", f"sessions/{second}.zip"} <= names
        index = json.loads(archive.read("index.json"))
        assert index["count"] == 2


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
