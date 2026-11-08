"""Pilot-mode contracts: data roots, modes, shares, inbox, retention, export, demo."""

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
    enforce_hitl_timeouts,
    validate_analysis_inputs,
    validate_data_dir,
)
from loom.pilot.retention import build_manifest, sweep
from loom.provenance.report import mode_notice
from loom.queue.worker import run_once
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore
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


def _age_session(app, session_id: str, *, status: str | None = None) -> None:
    old = (datetime.now(UTC) - timedelta(days=5)).isoformat()
    if status is not None:
        app.state.store.update_status(session_id, status)
    with app.state.store._lock:
        app.state.store._conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE session_id = ?", (old, session_id)
        )
        app.state.store._conn.commit()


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


def test_share_link_is_read_only_and_expires(pilot_app) -> None:
    app, _ = pilot_app
    client = TestClient(app)
    session_id = client.post("/sessions", json={"task_text": "share me"}).json()["session_id"]
    key = app.state.artifacts.put_bytes(session_id, "report.md", b"# Report body")
    app.state.store.add_artifact(session_id, "report", key)
    app.state.store.save_verdict(session_id, "reproduced", "{}", 0)

    created = client.post(f"/sessions/{session_id}/share", json={"ttl_days": 7})
    assert created.status_code == 201
    payload = created.json()
    assert payload["url_path"].startswith("/share/")
    assert len(payload["token"]) >= 32

    page = client.get(payload["url_path"])
    assert page.status_code == 200
    assert "Report body" in page.text
    assert "noindex" in page.headers.get("x-robots-tag", "")
    assert payload["token"] not in page.text

    markdown = client.get(f"{payload['url_path']}/report.md")
    assert markdown.status_code == 200
    assert markdown.text == "# Report body"

    # Expired and unknown tokens are indistinguishable 404s.
    assert client.get("/share/unknown-token").status_code == 404


def test_retention_manifest_protects_shared_and_held(pilot_app) -> None:
    app, _ = pilot_app
    client = TestClient(app)
    session_id = client.post("/sessions", json={"task_text": "old run"}).json()["session_id"]
    app.state.artifacts.put_bytes(session_id, "report.md", b"# old")
    _age_session(app, session_id, status="done")

    shared = client.post(f"/sessions/{session_id}/share", json={"ttl_days": 7}).json()
    manifest = client.get("/retention?older_than_days=1").json()
    item = next(row for row in manifest["items"] if row["session_id"] == session_id)
    assert item["protected"] is True
    assert item["reasons"] == ["active_share_link"]

    client.delete(f"/sessions/{session_id}/shares")
    client.post(f"/sessions/{session_id}/hold", json={"held": True})
    manifest = client.get("/retention?older_than_days=1").json()
    item = next(row for row in manifest["items"] if row["session_id"] == session_id)
    assert item["reasons"] == ["legal_hold"]

    client.post(f"/sessions/{session_id}/hold", json={"held": False})
    dry = client.post(
        "/retention/sweep", json={"older_than_days": 1, "dry_run": True, "confirm": True}
    ).json()
    assert dry["deleted"] == []
    assert client.get(f"/sessions/{session_id}").status_code == 200

    applied = client.post(
        "/retention/sweep", json={"older_than_days": 1, "dry_run": False, "confirm": True}
    ).json()
    assert applied["deleted"] == [session_id]
    assert client.get(f"/sessions/{session_id}").status_code == 404
    assert client.get(shared["url_path"]).status_code == 404


def test_inbox_reports_age_and_timeout_cancels(pilot_app) -> None:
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
    assert item["escalation"] == "overdue"
    assert inbox["overdue"] == 1

    config = app.state.config
    config.hitl_auto_cancel_hours = 24
    cancelled = enforce_hitl_timeouts(app.state.store, app.state.service, config)
    assert cancelled == [session_id]
    assert app.state.store.get_session(session_id)["status"] == "cancelled"
    assert any(
        row["action"] == "hitl.timeout_cancel"
        for row in app.state.store.list_audit(session_id=session_id)
    )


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


def test_retention_sweep_records_a_session_the_store_refuses_to_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore(str(tmp_path / "retention.db"))
    config = LoomConfig(
        db_path=str(tmp_path / "retention.db"),
        artifact_root=str(tmp_path / "runs"),
        actor="pilot-tester",
    )
    try:
        store.create_session("s1", source="cli")
        store.update_status("s1", "done")
        old = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        with store._lock:
            store._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = 's1'", (old,)
            )
            store._conn.commit()
        assert store.claim_execution("s1", "owner-a", "boot-a", 3600) is True
        artifact = Path(config.artifact_root) / "runs" / "s1" / "result.txt"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("keep me", encoding="utf-8")
        # The race the ordering must survive: the manifest snapshot predates the
        # lease claim, so the sweep reaches delete_session before believing the
        # session is protected.
        monkeypatch.setattr(store, "deletion_blockers", lambda session_id: [])

        manifest = sweep(
            store, config, actor="pilot-tester", older_than_days=1, confirm=True, dry_run=False
        )

        assert manifest["deleted"] == []
        assert [item["session_id"] for item in manifest["failed"]] == ["s1"]
        assert "lease" in manifest["failed"][0]["error"]
        assert store.get_session("s1") is not None
        # A refused deletion must not have touched the results it refused to lose.
        assert artifact.exists()
    finally:
        store.close()


def test_retention_manifest_protects_a_session_with_a_live_lease(tmp_path: Path) -> None:
    store = SessionStore(str(tmp_path / "retention.db"))
    config = LoomConfig(
        db_path=str(tmp_path / "retention.db"),
        artifact_root=str(tmp_path / "runs"),
        actor="pilot-tester",
    )
    try:
        store.create_session("s1", source="cli")
        store.update_status("s1", "done")
        old = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        with store._lock:
            store._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = 's1'", (old,)
            )
            store._conn.commit()
        assert store.claim_execution("s1", "owner-a", "boot-a", 3600) is True
        artifact = Path(config.artifact_root) / "runs" / "s1" / "result.txt"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("keep me", encoding="utf-8")

        manifest = build_manifest(store, config, older_than_days=1)

        item = next(row for row in manifest["items"] if row["session_id"] == "s1")
        assert item["protected"] is True
        assert item["reasons"] == ["live_lease"]
        # The protected bytes are real, so the split is not vacuously true.
        assert item["size_bytes"] > 0
        assert manifest["protected_bytes"] == item["size_bytes"]
        assert manifest["reclaimable_bytes"] == 0

        applied = sweep(
            store, config, actor="pilot-tester", older_than_days=1, confirm=True, dry_run=False
        )
        assert applied["deleted"] == []
        assert applied["failed"] == []
        assert store.get_session("s1") is not None
    finally:
        store.close()


def test_retention_reports_artifacts_left_behind_by_a_failed_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore(str(tmp_path / "retention.db"))
    config = LoomConfig(
        db_path=str(tmp_path / "retention.db"),
        artifact_root=str(tmp_path / "runs"),
        actor="pilot-tester",
    )
    try:
        store.create_session("s1", source="cli")
        store.update_status("s1", "done")
        old = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        with store._lock:
            store._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = 's1'", (old,)
            )
            store._conn.commit()
        artifact = Path(config.artifact_root) / "runs" / "s1" / "result.txt"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("keep me", encoding="utf-8")

        def boom(path: Path) -> None:
            raise OSError("disk busy")

        monkeypatch.setattr("loom.pilot.retention.shutil.rmtree", boom)

        manifest = sweep(
            store, config, actor="pilot-tester", older_than_days=1, confirm=True, dry_run=False
        )

        # The row is gone, but leftover bytes are reported instead of a silent pass.
        assert manifest["deleted"] == []
        assert manifest["failed"][0]["session_id"] == "s1"
        assert "artifacts remain" in manifest["failed"][0]["error"]
        assert store.get_session("s1") is None
        assert artifact.exists()
        # The destructive row deletion stays auditable even though the purge of
        # the bytes failed, and the leftover is attributed separately.
        actions = [row["action"] for row in store.list_audit(session_id="s1")]
        assert "retention.delete" in actions
        assert "retention.artifacts_left" in actions
    finally:
        store.close()


def test_retention_reclaims_the_agent_workspace_and_the_sandbox(tmp_path: Path) -> None:
    """The sweep used to reclaim runs/<id> only, leaving the workspaces behind.

    A session also owns artifact_root/<id>/workspace (plots, spilled tool
    output) and artifact_root/sandbox/<id> (the code executor). Neither was
    counted or deleted, so the installation grew forever.
    """
    store = SessionStore(str(tmp_path / "retention.db"))
    config = LoomConfig(
        db_path=str(tmp_path / "retention.db"),
        artifact_root=str(tmp_path / "artifacts"),
        actor="pilot-tester",
    )
    try:
        store.create_session("s1", source="cli")
        store.update_status("s1", "done")
        old = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        with store._lock:
            store._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = 's1'", (old,)
            )
            store._conn.commit()
        root = Path(config.artifact_root)
        files = [
            root / "runs" / "s1" / "report.md",
            root / "s1" / "workspace" / "plots" / "qc.png",
            root / "sandbox" / "s1" / "scratch.txt",
        ]
        for path in files:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x" * 100, encoding="utf-8")

        manifest = build_manifest(store, config, older_than_days=1)
        item = next(row for row in manifest["items"] if row["session_id"] == "s1")
        assert item["size_bytes"] == 300

        applied = sweep(
            store, config, actor="pilot-tester", older_than_days=1, confirm=True, dry_run=False
        )

        assert applied["deleted"] == ["s1"]
        assert not any(path.exists() for path in files)
    finally:
        store.close()


def test_a_symlink_inside_the_root_is_never_followed(tmp_path: Path) -> None:
    """A symlink that points INSIDE the root passes the escape check.

    rmtree would then delete its target: another session, or the shared runs/
    directory. The path must be reported unsafe and the target left alone.
    """
    store = SessionStore(str(tmp_path / "retention.db"))
    config = LoomConfig(
        db_path=str(tmp_path / "retention.db"),
        artifact_root=str(tmp_path / "artifacts"),
        actor="pilot-tester",
    )
    try:
        store.create_session("s1", source="cli")
        store.update_status("s1", "done")
        old = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        with store._lock:
            store._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = 's1'", (old,)
            )
            store._conn.commit()
        root = Path(config.artifact_root)
        other = root / "sandbox" / "s2"
        other.mkdir(parents=True)
        (other / "precious.txt").write_text("keep", encoding="utf-8")
        (root / "sandbox" / "s1").symlink_to(other, target_is_directory=True)

        manifest = build_manifest(store, config, older_than_days=1)
        item = next(row for row in manifest["items"] if row["session_id"] == "s1")

        assert item["protected"] is True
        assert "unsafe_path" in item["reasons"]

        applied = sweep(
            store, config, actor="pilot-tester", older_than_days=1, confirm=True, dry_run=False
        )

        assert applied["deleted"] == []
        assert (other / "precious.txt").exists()
    finally:
        store.close()


def test_a_reserved_session_id_is_refused(tmp_path: Path) -> None:
    """The id names ONE directory under the root; "runs" would name the shared one."""
    store = SessionStore(str(tmp_path / "retention.db"))
    config = LoomConfig(
        db_path=str(tmp_path / "retention.db"),
        artifact_root=str(tmp_path / "artifacts"),
        actor="pilot-tester",
    )
    try:
        store.create_session("runs", source="cli")
        store.update_status("runs", "done")
        old = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        with store._lock:
            store._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = 'runs'", (old,)
            )
            store._conn.commit()

        manifest = build_manifest(store, config, older_than_days=1)
        item = next(row for row in manifest["items"] if row["session_id"] == "runs")

        assert item["protected"] is True
        assert "unsafe_path" in item["reasons"]
    finally:
        store.close()
