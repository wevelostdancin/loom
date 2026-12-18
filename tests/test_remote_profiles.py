"""Remote execution through Nextflow profiles (spec §4, plan Task 11).

LOOM_NEXTFLOW_PROFILE selects the executor profile and LOOM_NEXTFLOW_CONFIG
adds an extra nextflow.config carrying remote executor profiles (Slurm,
cloud). Both must reach the shell-free Nextflow argv unchanged; an unset
deployment keeps the historical argv exactly, and a missing config file must
abort before any process starts.

No real Nextflow here: the fake binary harness of tests/test_runner_nextflow.py
records the argv it was called with.
"""

from __future__ import annotations

import re
import stat
from pathlib import Path

import pytest

from loom.core.config import LoomConfig, NextflowConfig
from loom.registry.loader import PipelineSpec
from loom.runner.nextflow import PipelineRunRequest, run_pipeline, wait

FAKE_SCRIPT = """#!/bin/bash
# Fake nextflow binary for tests.
if [ "$1" = "-version" ]; then
  echo "N E X T F L O W  version 23.10.0"
  exit 0
fi
if [ -n "$FAKE_NEXTFLOW_ARGS_FILE" ]; then
  for arg in "$@"; do
    echo "$arg"
  done > "$FAKE_NEXTFLOW_ARGS_FILE"
fi
exit 0
"""

#: Existing file used as a stand-in input path: run_pipeline validates inputs
#: before launching, so a placeholder path would (correctly) fail.
_SAMPLE_INPUT = str(Path(__file__).resolve())


@pytest.fixture
def fake_nextflow(tmp_path, monkeypatch):
    """Create the fake nextflow script; return its path."""
    # The fake binary's control channel is env-based; with the production
    # allowlist in place it must be named explicitly as a test-only prefix.
    monkeypatch.setattr(
        "loom.runner.nextflow._RUN_ENV_PREFIXES", ("NXF_", "JAVA_", "FAKE_NEXTFLOW_")
    )
    script = tmp_path / "nextflow"
    script.write_text(FAKE_SCRIPT, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("FAKE_NEXTFLOW_ARGS_FILE", str(tmp_path / "args.txt"))
    # The deployment vars are not isolated by conftest; keep tests hermetic.
    monkeypatch.delenv("LOOM_NEXTFLOW_PROFILE", raising=False)
    monkeypatch.delenv("LOOM_NEXTFLOW_CONFIG", raising=False)
    return script


def make_pipeline() -> PipelineSpec:
    """Minimal valid PipelineSpec with a remote project pin."""
    return PipelineSpec.model_validate(
        {
            "schema_version": 1,
            "name": "test-pipeline",
            "version": "1.0.0",
            "description": "test pipeline",
            "analysis_type": "rnaseq_de",
            "organism_scope": ["Oryza_sativa"],
            "input_types": ["fastq"],
            "reference_required": False,
            "nextflow": {"pipeline": "nf-core/rnaseq", "revision": "3.14.0"},
            "parameters": [{"name": "contrast", "type": "str", "required": True}],
            "thresholds": {},
            "expected_outputs": [{"name": "table", "path": "results/*.tsv", "format": "tsv"}],
        }
    )


def launch(config: NextflowConfig):
    """One run_pipeline call against the fake binary (it exits 0 at once)."""
    request = PipelineRunRequest(
        pipeline=make_pipeline(),
        params={"contrast": "control"},
        inputs={"reads": _SAMPLE_INPUT},
        reference=None,
        session_id="sess-1",
    )
    handle = run_pipeline(request, config)
    wait(handle, timeout_s=10)
    return handle


def deployment_config(fake_nextflow, tmp_path) -> NextflowConfig:
    """The NextflowConfig a deployment would use, bound to the fake binary."""
    config = LoomConfig().nextflow
    config.nextflow_path = str(fake_nextflow)
    config.work_dir = str(tmp_path / "work")
    return config


def recorded_args(tmp_path: Path) -> list[str]:
    """The argv the fake binary actually received (one arg per line)."""
    return (tmp_path / "args.txt").read_text(encoding="utf-8").splitlines()


def test_profile_env_reaches_the_nextflow_command(fake_nextflow, tmp_path, monkeypatch) -> None:
    """LOOM_NEXTFLOW_PROFILE is forwarded as "nextflow ... -profile <value>"."""
    monkeypatch.setenv("LOOM_NEXTFLOW_PROFILE", "slurm")
    config = deployment_config(fake_nextflow, tmp_path)

    handle = launch(config)

    assert handle.command[handle.command.index("-profile") + 1] == "slurm"
    args = recorded_args(tmp_path)
    assert args[args.index("-profile") + 1] == "slurm"


def test_unset_deployment_keeps_the_historical_command(fake_nextflow, tmp_path) -> None:
    """Regression: no remote vars -> the argv is exactly what it always was."""
    config = deployment_config(fake_nextflow, tmp_path)
    assert config.profile == "docker"

    handle = launch(config)

    assert handle.command == [
        str(fake_nextflow),
        "run",
        "nf-core/rnaseq",
        "-revision",
        "3.14.0",
        "-profile",
        "docker",
        "-params-file",
        str(handle.params_file),
        "-work-dir",
        str(handle.work_dir),
        "-with-trace",
        str(handle.trace_path),
    ]


def test_config_env_adds_the_c_flag_before_run(fake_nextflow, tmp_path, monkeypatch) -> None:
    """LOOM_NEXTFLOW_CONFIG becomes "nextflow -c <file> run ..." (launcher option)."""
    config_file = tmp_path / "remote.config"
    config_file.write_text("profiles { slurm { process.executor = 'slurm' } }")
    monkeypatch.setenv("LOOM_NEXTFLOW_CONFIG", str(config_file))
    config = deployment_config(fake_nextflow, tmp_path)

    handle = launch(config)

    assert handle.command[1:3] == ["-c", str(config_file.resolve())]
    assert handle.command[3:5] == ["run", "nf-core/rnaseq"]
    args = recorded_args(tmp_path)
    assert args[0:2] == ["-c", str(config_file.resolve())]


def test_missing_config_file_fails_before_launch(fake_nextflow, tmp_path, monkeypatch) -> None:
    """A nonexistent LOOM_NEXTFLOW_CONFIG aborts before any process starts."""
    missing = tmp_path / "nope.config"
    monkeypatch.setenv("LOOM_NEXTFLOW_CONFIG", str(missing))
    config = deployment_config(fake_nextflow, tmp_path)

    with pytest.raises(RuntimeError, match=re.escape(str(missing))):
        launch(config)

    assert not (tmp_path / "args.txt").exists()  # the binary never ran
