"""Tests for the typer CLI (T0.10 + WP2 real `loom run` via SessionRunnerService)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from typer.testing import CliRunner

from loom.cli.main import app
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService
from loom.store import SessionStore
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


@pytest.mark.slow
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


@pytest.mark.slow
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
# loom gc --envs and loom dev
# ---------------------------------------------------------------------------


def test_gc_envs_dry_run_reports_the_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOM_DB_PATH", str(tmp_path / "loom.db"))
    SessionStore(str(tmp_path / "loom.db")).close()
    env = tmp_path / "runs" / "envs" / "old-env"
    (env / "bin").mkdir(parents=True)
    (env / "bin" / "tool").write_text("x", encoding="utf-8")
    stamp = (datetime.now(UTC) - timedelta(days=30)).timestamp()
    os.utime(env, (stamp, stamp))

    result = runner.invoke(app, ["gc", "--envs", "--json"])

    assert result.exit_code == 0, result.output
    plan = json.loads(result.output)
    assert plan["dry_run"] is True
    assert [item["name"] for item in plan["items"]] == ["old-env"]
    assert env.is_dir(), "a dry run never deletes"


def test_gc_envs_without_a_database_refuses_to_guess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOOM_DB_PATH", str(tmp_path / "absent.db"))

    result = runner.invoke(app, ["gc", "--envs"])

    assert result.exit_code == 0, result.output
    assert "cannot tell which environments are in use" in result.output


class _FakeProcess:
    """Stand-in for subprocess.Popen: records the argv and exits immediately."""

    def __init__(self, argv: list[str], cwd: str | None = None) -> None:
        self.argv = argv
        self.cwd = cwd
        self.terminated = False

    def poll(self) -> int:
        return 0

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float | None = None) -> int:
        return 0


def test_dev_starts_the_api_with_reload_and_the_spa(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], str | None]] = []

    def fake_popen(argv: list[str], cwd: str | None = None) -> _FakeProcess:
        calls.append((list(argv), cwd))
        return _FakeProcess(argv, cwd)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    result = runner.invoke(app, ["dev"])

    assert result.exit_code == 0, result.output
    root = Path(__file__).resolve().parents[1]
    assert len(calls) == 2
    api, api_cwd = calls[0]
    assert api[0] == sys.executable
    assert api[1:4] == ["-m", "uvicorn", "loom.server.api:create_app"]
    assert "--factory" in api
    assert "--reload" in api
    assert api[api.index("--host") + 1] == "127.0.0.1"
    assert api[api.index("--port") + 1] == "8000"
    assert api_cwd == str(root)
    spa, spa_cwd = calls[1]
    assert spa == ["npm", "--prefix", str(root / "webapp"), "run", "dev"]
    assert spa_cwd == str(root)


def test_dev_warns_but_still_starts_when_npm_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("loom.cli.main.shutil.which", lambda name: None)
    monkeypatch.setattr(subprocess, "Popen", lambda argv, cwd=None: _FakeProcess(argv, cwd))

    result = runner.invoke(app, ["dev"])

    assert result.exit_code == 0, result.output
    assert "warning: npm is not installed" in result.output
