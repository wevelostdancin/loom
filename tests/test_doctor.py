"""`loom doctor`: readiness probes answer "can this machine run a real test?"."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

import loom.doctor as doctor
from loom.cli.main import app
from loom.core.config import LoomConfig
from loom.registry.references import ReferenceEntry


def _entry(tmp_path: Path, *, sha256: str = "a" * 64) -> ReferenceEntry:
    root = tmp_path / "ref"
    root.mkdir(exist_ok=True)
    return ReferenceEntry(
        organism="Oryza_sativa",
        assembly="IRGSP-1.0",
        source="Ensembl Plants",
        source_release="59",
        annotation_quality="high",
        sha256=sha256,
        locator=str(root),
        params={},
    )


def test_python_is_always_ok_on_a_supported_interpreter():
    assert doctor.check_python().status == "ok"


def test_missing_nextflow_is_a_blocker_with_a_hint(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    config = LoomConfig()
    check = doctor.check_nextflow(config)
    assert check.status == "fail"
    assert "LOOM_NEXTFLOW_PATH" in check.hint


def test_working_nextflow_reports_its_version(tmp_path, monkeypatch):
    binary = tmp_path / "nextflow"
    binary.write_text("#!/bin/sh\necho 'N E X T F L O W version 23.10.0'\n", encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(doctor.shutil, "which", lambda name: str(binary))
    config = LoomConfig()
    config.nextflow.nextflow_path = str(binary)
    check = doctor.check_nextflow(config)
    assert check.status == "ok"
    assert "23.10.0" in check.detail


def test_docker_is_not_probed_when_the_profile_does_not_need_it():
    config = LoomConfig()
    config.nextflow.profile = "singularity"
    assert doctor.check_docker(config).status == "ok"


def test_missing_docker_client_is_a_blocker_for_the_docker_profile(monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    check = doctor.check_docker(LoomConfig())
    assert check.status == "fail"
    assert "singularity/conda" in check.hint


def test_unreachable_docker_daemon_is_a_blocker(monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(
        doctor, "_probe", lambda argv: (False, "Cannot connect to the Docker daemon")
    )
    check = doctor.check_docker(LoomConfig())
    assert check.status == "fail"
    assert "daemon" in check.detail


def test_placeholder_reference_is_a_blocker(tmp_path):
    entry = _entry(tmp_path, sha256="PLACEHOLDER")
    registry = tmp_path / "registry.yaml"
    registry.write_text("[]\n", encoding="utf-8")
    config = LoomConfig(references_path=str(tmp_path))
    (tmp_path / "registry.yaml").write_text(json.dumps([]), encoding="utf-8")
    # An empty registry is a warning, not a blocker.
    assert doctor.check_registry(config).status == "warn"

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(doctor, "load_references", lambda path: [entry])
    try:
        check = doctor.check_registry(config)
    finally:
        monkeypatch.undo()
    assert check.status == "fail"
    assert "PLACEHOLDER" in check.detail


def test_pinned_references_pass(tmp_path, monkeypatch):
    (tmp_path / "registry.yaml").write_text("[]\n", encoding="utf-8")
    monkeypatch.setattr(doctor, "load_references", lambda path: [_entry(tmp_path)])
    check = doctor.check_registry(LoomConfig(references_path=str(tmp_path)))
    assert check.status == "ok"


def test_unwritable_cache_is_a_blocker(tmp_path):
    blocked = tmp_path / "not-a-dir"
    blocked.write_text("x", encoding="utf-8")
    check = doctor.check_reference_cache(LoomConfig(reference_cache_dir=str(blocked)))
    assert check.status == "fail"
    assert "LOOM_REFERENCE_CACHE" in check.hint


def test_paper_count_reflects_the_pre_flight(tmp_path, monkeypatch):
    papers = tmp_path / "papers"
    (papers / "good").mkdir(parents=True)
    (papers / "good" / "paper.yaml").write_text("a: 1\n", encoding="utf-8")
    (papers / "bad").mkdir(parents=True)
    (papers / "bad" / "paper.yaml").write_text("a: 1\n", encoding="utf-8")
    monkeypatch.setattr(
        doctor,
        "build_plan",
        lambda path, config: SimpleNamespace(ready=path.parent.name == "good"),
    )
    check = doctor.check_papers(LoomConfig(), papers)
    assert check.status == "ok"
    assert "1/2 ready: good" in check.detail


def test_cli_json_reports_blockers_and_exits_one(monkeypatch):
    monkeypatch.setattr(
        doctor,
        "run_checks",
        lambda config, papers: [doctor.Check("nextflow", "fail", "missing", "install it")],
    )
    monkeypatch.setattr("loom.cli.main.run_checks", doctor.run_checks)
    result = CliRunner().invoke(app, ["doctor", "--json"])
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["checks"][0]["hint"] == "install it"


def test_cli_text_mode_exits_zero_when_everything_is_ready(monkeypatch):
    monkeypatch.setattr(
        "loom.cli.main.run_checks",
        lambda config, papers: [doctor.Check("python", "ok", "3.13")],
    )
    result = CliRunner().invoke(app, ["doctor"])
    assert result.exit_code == 0
    assert "ready (0 blocker(s))" in result.stdout
