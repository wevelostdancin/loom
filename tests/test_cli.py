"""Tests for the typer CLI (T0.10 + WP2 real `loom run` via SessionRunnerService)."""

from __future__ import annotations

import re
import sys
import types
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from typer.testing import CliRunner

from loom.cli.main import app
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore
from tests.conftest import FakeLLM
from tests.support.fake_step_runner import (
    FakeStepRunner,
    graph_config,
    make_data_dir,
    pinned_references,
)
from tests.test_runner_service import (
    ANALYSIS_YAML,
    dispatch,
    executed_nodes,
    wait_for_status,
)

runner = CliRunner()

VALID_ANALYSIS_YAML = """\
schema_version: 1
pipeline: rnaseq-de-rice
session: sess_test_001
inputs:
  fastq_dir: data/raw
  samplesheet: data/samplesheet.csv
reference:
  organism: Oryza_sativa
  assembly: IRGSP-1.0
  source: Ensembl Plants
  source_release: "release 59"
parameters:
  contrast: stress_vs_control
follow_up: null
ground_truth:
  de_genes: "GENE1,GENE2,GENE3,GENE4,GENE5"
"""

SELECTOR_ANALYSIS_YAML = """\
schema_version: 1
pipeline: null
session: sess_sel_cli
inputs: {}
reference:
  organism: Oryza_sativa
  assembly: IRGSP-1.0
  source: Ensembl Plants
  source_release: "release 59"
parameters:
  contrast: stress_vs_control
follow_up: null
"""


@pytest.fixture(autouse=True)
def _cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the CLI's own config at this test's tmp dirs (no checkout writes)."""
    data = make_data_dir(tmp_path)
    monkeypatch.setenv("LOOM_DATA_ROOTS", str(data))
    monkeypatch.setenv("LOOM_ARTIFACT_ROOT", str(tmp_path / "runs"))
    monkeypatch.setenv("LOOM_NEXTFLOW_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("LOOM_REFERENCES_PATH", str(pinned_references(tmp_path)))
    return data


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert "loom 0.1.0" in result.output


def test_pipelines_lists_rnaseq_de_rice() -> None:
    result = runner.invoke(app, ["pipelines"])
    assert result.exit_code == 0
    assert "rnaseq-de-rice" in result.output
    assert "rnaseq_de" in result.output


def _write_registry(tmp_path: Path, entries: list[dict]) -> Path:
    registry = tmp_path / "registry.yaml"
    registry.write_text(yaml.safe_dump(entries), encoding="utf-8")
    return registry


def test_references_all_pinned(tmp_path: Path) -> None:
    """`loom references` exits 0 and lists every entry when all sha256 are pinned."""
    registry = _write_registry(
        tmp_path,
        [
            {
                "organism": "Oryza_sativa",
                "assembly": "IRGSP-1.0",
                "source": "Ensembl Plants",
                "source_release": "release 59",
                "sha256": "a" * 64,
                "annotation_quality": "high",
            }
        ],
    )
    result = runner.invoke(app, ["references", "--registry", str(registry)])
    assert result.exit_code == 0
    assert "Oryza_sativa/IRGSP-1.0" in result.output
    assert "all 1 reference(s) pinned" in result.output
    assert "UNPINNED" not in result.output


def test_references_flags_placeholder_sha256(tmp_path: Path) -> None:
    """`loom references` exits 1 and lists offending entries for PLACEHOLDER sha256."""
    registry = _write_registry(
        tmp_path,
        [
            {
                "organism": "Oryza_sativa",
                "assembly": "IRGSP-1.0",
                "source": "Ensembl Plants",
                "source_release": "release 59",
                "sha256": "a" * 64,
                "annotation_quality": "high",
            },
            {
                "organism": "Solanum_lycopersicum",
                "assembly": "SL4.0",
                "source": "Ensembl Plants",
                "source_release": "release 59",
                "sha256": "PLACEHOLDER",
                "annotation_quality": "high",
            },
        ],
    )
    result = runner.invoke(app, ["references", "--registry", str(registry)])
    assert result.exit_code == 1
    assert "UNPINNED" in result.output
    assert "Solanum_lycopersicum/SL4.0" in result.output
    assert "1 of 2 reference(s) UNPINNED" in result.output


def test_validate_valid_analysis(tmp_path: Path) -> None:
    path = tmp_path / "analysis.yaml"
    path.write_text(VALID_ANALYSIS_YAML, encoding="utf-8")
    result = runner.invoke(app, ["validate", str(path)])
    assert result.exit_code == 0
    assert "valid analysis spec" in result.output


def test_validate_valid_pipeline(tmp_path: Path) -> None:
    path = Path("pipelines/rnaseq-de-rice/pipeline.yaml")
    result = runner.invoke(app, ["validate", str(path)])
    assert result.exit_code == 0
    assert "valid pipeline spec" in result.output


def test_validate_16s_pipeline() -> None:
    path = Path("pipelines/ampliseq-16s-soil/pipeline.yaml")
    result = runner.invoke(app, ["validate", str(path)])
    assert result.exit_code == 0
    assert "valid pipeline spec" in result.output


def test_validate_invalid_schema_version(tmp_path: Path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("schema_version: 2\nsession: x\n", encoding="utf-8")
    result = runner.invoke(app, ["validate", str(path)])
    assert result.exit_code == 1
    assert "schema_version 2" in result.output


def test_validate_malformed_yaml(tmp_path: Path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("a: [unclosed\n", encoding="utf-8")
    result = runner.invoke(app, ["validate", str(path)])
    assert result.exit_code == 1


def test_run_executes_graph_and_prints_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`loom run` really executes the graph (WP2): steps + report, exit 0."""

    path = tmp_path / "analysis.yaml"
    path.write_text(VALID_ANALYSIS_YAML, encoding="utf-8")
    db = tmp_path / "loom.db"
    # The provenance report is written to the artifact store — keep it in tmp.
    monkeypatch.setenv("LOOM_ARTIFACT_ROOT", str(tmp_path / "runs"))

    llm = FakeLLM([AIMessage(content="<solution>ok</solution>")])
    fake = FakeStepRunner(trace=True)

    import loom.cli.main as cli_main

    monkeypatch.setattr(cli_main, "_build_llm", lambda config: llm)
    monkeypatch.setattr(cli_main, "_build_step_runner", lambda config: fake)

    result = runner.invoke(app, ["run", str(path), "--db", str(db)])
    assert result.exit_code == 0
    assert "rnaseq-de-rice" in result.output
    assert "nf-core/rnaseq@3.14.0" in result.output
    # Graph steps streamed to stdout and the report printed at the end.
    assert "[step] run_pipeline" in result.output
    assert "[step] interpret" in result.output
    assert "Loom session report" in result.output
    # One launch through the one executor.
    assert len(fake.calls) == 1
    assert fake.calls[0]["run_id"].startswith("run-")


def test_run_session_id_unique_per_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The session_id (checkpointer thread_id) is unique per run; `spec.session`
    is only a label prefix (T7.3)."""

    path = tmp_path / "analysis.yaml"
    path.write_text(VALID_ANALYSIS_YAML, encoding="utf-8")

    import loom.cli.main as cli_main

    monkeypatch.setattr(
        cli_main,
        "_build_llm",
        lambda config: FakeLLM([AIMessage(content="<solution>ok</solution>")]),
    )
    monkeypatch.setattr(cli_main, "_build_step_runner", lambda config: FakeStepRunner(trace=True))

    session_ids: list[str] = []
    for i in range(2):
        db = tmp_path / f"loom{i}.db"
        result = runner.invoke(app, ["run", str(path), "--db", str(db)])
        assert result.exit_code == 0
        store = SessionStore(str(db))
        sessions = store.list_sessions()
        store.close()
        assert len(sessions) == 1
        session_ids.append(sessions[0]["session_id"])

    assert session_ids[0] != session_ids[1]
    assert all(sid.startswith("sess_test_001-") for sid in session_ids)


def test_run_selector_path_requires_task(tmp_path: Path) -> None:
    """`pipeline: null` without --task fails fast with a readable error."""
    path = tmp_path / "analysis.yaml"
    path.write_text(SELECTOR_ANALYSIS_YAML, encoding="utf-8")
    result = runner.invoke(app, ["run", str(path)])
    assert result.exit_code == 1
    assert "requires --task" in result.output


def test_cli_and_server_identical_node_sequence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 4.2 parity: CLI and POST /sessions/{id}/task — one execution path.

    The same analysis.yaml driven through the CLI and through the server API
    must produce the identical ordered node sequence; any divergence fails.
    """
    # -- server path: POST /sessions + /task, then a worker dispatch --
    config = graph_config(tmp_path, db_path=str(tmp_path / "server.db"))
    store = SessionStore(config.db_path)
    service = SessionRunnerService(
        store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>done</solution>")]),
        step_runner=FakeStepRunner(trace=True),
    )
    server_app = create_app(config, service=service)
    client = TestClient(server_app)
    session_id = client.post("/sessions", json={"task_text": "DE analysis"}).json()["session_id"]
    response = client.post(
        f"/sessions/{session_id}/task",
        json={"analysis_yaml": ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
    )
    assert response.status_code == 200
    dispatch(store, service, config)
    assert wait_for_status(store, session_id, {"done"}) == "done"
    server_nodes = executed_nodes(service, session_id)

    # -- CLI path: `loom run` on the same analysis.yaml --
    # The CLI resolves relative inputs against the manifest directory, so the
    # fixture inputs point at the data dir next to the manifest.
    path = tmp_path / "analysis.yaml"
    path.write_text(
        ANALYSIS_YAML.replace("fastq_dir: raw", "fastq_dir: data/raw").replace(
            "samplesheet: samplesheet.csv", "samplesheet: data/samplesheet.csv"
        ),
        encoding="utf-8",
    )

    import loom.cli.main as cli_main

    monkeypatch.setattr(
        cli_main,
        "_build_llm",
        lambda config: FakeLLM([AIMessage(content="<solution>done</solution>")]),
    )
    monkeypatch.setattr(cli_main, "_build_step_runner", lambda config: FakeStepRunner(trace=True))

    result = runner.invoke(app, ["run", str(path), "--db", str(tmp_path / "cli.db")])
    assert result.exit_code == 0
    cli_nodes = re.findall(r"\[step\] (\S+)", result.output)

    assert cli_nodes, "CLI produced no step events"
    assert cli_nodes == server_nodes


def test_run_failure_exits_1_with_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failing graph run exits 1 with a readable message, not a crash."""

    def broken_llm(config):
        raise RuntimeError("no LLM available in tests")

    import loom.cli.main as cli_main

    monkeypatch.setattr(cli_main, "_build_llm", broken_llm)
    path = tmp_path / "analysis.yaml"
    path.write_text(VALID_ANALYSIS_YAML, encoding="utf-8")
    result = runner.invoke(app, ["run", str(path), "--db", str(tmp_path / "loom.db")])
    assert result.exit_code == 1
    assert "run failed" in result.output


def test_run_unknown_pipeline_fails(tmp_path: Path) -> None:
    spec = yaml.safe_load(VALID_ANALYSIS_YAML)
    spec["pipeline"] = "no-such-pipeline"
    path = tmp_path / "analysis.yaml"
    path.write_text(yaml.safe_dump(spec), encoding="utf-8")
    result = runner.invoke(app, ["run", str(path)])
    assert result.exit_code == 1
    assert "not found in registry index" in result.output


def test_run_param_mismatch_fails(tmp_path: Path) -> None:
    # The real manifest enables nf-core passthrough; a declared parameter still
    # keeps its type contract, so use a wrong type rather than an unknown name.
    spec = yaml.safe_load(VALID_ANALYSIS_YAML)
    spec["parameters"] = {"contrast": 42}
    path = tmp_path / "analysis.yaml"
    path.write_text(yaml.safe_dump(spec), encoding="utf-8")
    result = runner.invoke(app, ["run", str(path)])
    assert result.exit_code == 1
    assert "expected str" in result.output and "'contrast'" in result.output


# ---------------------------------------------------------------------------
# `loom ui` bind guard (P0: unauthenticated non-loopback Gradio = open proxy)
# ---------------------------------------------------------------------------


def _clear_ui_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop UI/auth env vars that may leak from the ambient ``.env``."""
    for name in (
        "LOOM_UI_USER",
        "LOOM_UI_PASSWORD",
        "LOOM_ALLOW_INSECURE_BIND",
        "LOOM_API_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)


def test_ui_refuses_non_loopback_bind_without_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`loom ui --host 0.0.0.0` fails closed without UI credentials."""
    _clear_ui_env(monkeypatch)
    result = runner.invoke(app, ["ui", "--host", "0.0.0.0"])
    assert result.exit_code == 1
    assert "refusing to bind the UI" in result.output
    assert "LOOM_UI_USER" in result.output
    assert "LOOM_ALLOW_INSECURE_BIND" in result.output


def test_ui_non_loopback_bind_with_basic_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With both UI credentials the bind proceeds and the API token is forwarded."""
    _clear_ui_env(monkeypatch)
    monkeypatch.setenv("LOOM_UI_USER", "loom")
    monkeypatch.setenv("LOOM_UI_PASSWORD", "s3cret")
    monkeypatch.setenv("LOOM_API_TOKEN", "api-token")
    calls: list[dict] = []

    import web.gradio_demo as gradio_demo

    monkeypatch.setattr(gradio_demo, "run_demo", lambda **kwargs: calls.append(kwargs))
    # `loom ui` lazy-imports gradio only to fail fast when the extra is absent.
    monkeypatch.setitem(sys.modules, "gradio", types.ModuleType("gradio"))

    result = runner.invoke(app, ["ui", "--host", "0.0.0.0", "--port", "7861"])

    assert result.exit_code == 0, result.output
    assert calls == [
        {
            "api_url": None,
            "host": "0.0.0.0",
            "port": 7861,
            "share": False,
            "api_token": "api-token",
        }
    ]


def test_ui_allow_insecure_bind_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    """`LOOM_ALLOW_INSECURE_BIND=1` allows the bind but warns loudly."""
    _clear_ui_env(monkeypatch)
    monkeypatch.setenv("LOOM_ALLOW_INSECURE_BIND", "1")
    calls: list[dict] = []

    import web.gradio_demo as gradio_demo

    monkeypatch.setattr(gradio_demo, "run_demo", lambda **kwargs: calls.append(kwargs))
    monkeypatch.setitem(sys.modules, "gradio", types.ModuleType("gradio"))

    result = runner.invoke(app, ["ui", "--host", "0.0.0.0"])

    assert result.exit_code == 0, result.output
    assert "warning" in result.output.lower()
    assert "WITHOUT authentication" in result.output
    assert calls


def test_ui_share_refuses_without_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    """`loom ui --share` is a public tunnel: fail closed without UI credentials."""
    _clear_ui_env(monkeypatch)
    result = runner.invoke(app, ["ui", "--share"])
    assert result.exit_code == 1
    assert "refusing to enable --share" in result.output
    assert "LOOM_UI_USER" in result.output
    assert "LOOM_ALLOW_INSECURE_BIND" in result.output


def test_ui_share_with_basic_auth_proceeds(monkeypatch: pytest.MonkeyPatch) -> None:
    """With both UI credentials the shared tunnel launches (share=True forwarded)."""
    _clear_ui_env(monkeypatch)
    monkeypatch.setenv("LOOM_UI_USER", "loom")
    monkeypatch.setenv("LOOM_UI_PASSWORD", "s3cret")
    calls: list[dict] = []

    import web.gradio_demo as gradio_demo

    monkeypatch.setattr(gradio_demo, "run_demo", lambda **kwargs: calls.append(kwargs))
    monkeypatch.setitem(sys.modules, "gradio", types.ModuleType("gradio"))

    result = runner.invoke(app, ["ui", "--share"])

    assert result.exit_code == 0, result.output
    assert calls and calls[0]["share"] is True


# -- `loom update` (spec §2.2) ----------------------------------------------


def test_update_streams_the_script_and_propagates_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    calls: list[list[str]] = []

    def fake_run(
        command: list[str], check: bool, env: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = runner.invoke(app, ["update", "--skip-drain"])

    assert result.exit_code == 0, result.output
    assert calls == [["bash", "scripts/update.sh", "--skip-drain"]]


def test_update_passes_the_configured_database_to_the_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The script gets this shell's config paths, absolute (it changes cwd)."""
    import os
    import subprocess

    monkeypatch.setenv("LOOM_DB_PATH", "./relative.db")
    monkeypatch.setenv("LOOM_ARTIFACT_ROOT", str(tmp_path / "artefacts"))
    captured: list[dict[str, str]] = []

    def fake_run(
        command: list[str], check: bool, env: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        captured.append(env)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = runner.invoke(app, ["update"])

    assert result.exit_code == 0, result.output
    assert captured[0]["LOOM_DB_PATH"] == os.path.abspath("./relative.db")
    assert captured[0]["LOOM_BACKUPS_DIR"] == str(tmp_path / "artefacts" / "backups")


def test_update_propagates_the_script_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, check, env: subprocess.CompletedProcess(command, 1),
    )

    result = runner.invoke(app, ["update"])

    assert result.exit_code == 1


def test_update_refuses_outside_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["update"])

    assert result.exit_code == 1
    assert "repository checkout" in result.output
