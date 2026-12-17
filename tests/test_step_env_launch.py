"""A plan step runs in the Bioconda environment it named (audit: env steps).

A step that asks for an environment must launch Nextflow with that prefix's
bin/ first on PATH and CONDA_PREFIX pointing at it, and a local .nf script with
no container directive must not inherit the deployment's docker profile: the
profile would make Nextflow demand an image the script never names. These tests
pin both, with the launcher replaced by a fake that records what it was given.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from loom.core.config import NextflowConfig
from loom.execution.executor import CancellationToken
from loom.execution.models import OutputContract, PlanStep
from loom.execution.nextflow_runner import NextflowStepRunner
from loom.registry.loader import PipelineSpec
from loom.runner.nextflow import RunHandle


def pipeline_spec(name: str = "demo", *, profile: str | None = None) -> PipelineSpec:
    nextflow: dict[str, object] = {"pipeline": "pipelines/local/demo.nf", "revision": "v1"}
    if profile is not None:
        nextflow["profile"] = profile
    return PipelineSpec.model_validate(
        {
            "schema_version": 1,
            "name": name,
            "version": "1.0.0",
            "description": "demo pipeline",
            "analysis_type": "preprocessing",
            "organism_scope": [],
            "input_types": ["fastq"],
            "reference_required": False,
            "tier": "core",
            "nextflow": nextflow,
            "parameters": [],
            "thresholds": {},
            "expected_outputs": [{"name": "out", "path": "results/out.txt", "format": "txt"}],
        }
    )


class FakeRegistry:
    def __init__(self, spec: PipelineSpec | None = None) -> None:
        self.spec = spec or pipeline_spec()

    def require_runnable(self, name: str) -> PipelineSpec:
        return self.spec


def make_step(**overrides: object) -> PlanStep:
    payload: dict[str, object] = {
        "id": "step",
        "pipeline": "demo",
        "params": {"min_quality": 20},
        "inputs": {"in": "/data/s.fastq"},
        "pipeline_content_hash": "a" * 64,
    }
    payload.update(overrides)
    return PlanStep(**payload)


def config(tmp_path: Path) -> NextflowConfig:
    return NextflowConfig(work_dir=str(tmp_path / "nf"), profile="docker")


def fake_launch(seen: list[dict[str, object]]):
    """A run_pipeline look-alike: records the config and the environment it sees."""

    def launch(request, cfg, *, run_id: str, work_dir, resume: bool, env=None) -> RunHandle:
        seen.append(
            {
                "profile": cfg.profile,
                "path": (env or {}).get("PATH", ""),
                "conda_prefix": (env or {}).get("CONDA_PREFIX"),
                "env": env,
            }
        )
        log = (Path(work_dir) / "runner.log").open("w", encoding="utf-8")
        try:
            process = subprocess.Popen(
                [sys.executable, "-c", "raise SystemExit(0)", "nextflow-fake"],
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=str(work_dir),
                start_new_session=True,
            )
        finally:
            log.close()
        return RunHandle(
            run_id=run_id,
            work_dir=Path(work_dir),
            trace_path=Path(work_dir) / "trace.txt",
            params_file=Path(work_dir) / "params.yaml",
            command=["nextflow", "run", "demo"],
            process=process,
        )

    return launch


def run_step(
    runner: NextflowStepRunner,
    work_dir: Path,
    step: PlanStep | None = None,
    *,
    inputs: dict[str, str] | None = None,
) -> object:
    return runner.run(
        step or make_step(),
        {"in": "/data/s.fastq"} if inputs is None else inputs,
        CancellationToken(),
        run_id="run-1",
        work_dir=work_dir,
    )


def _environment(env_root: Path, name: str = "bio-tools") -> Path:
    env_dir = env_root / name
    (env_dir / "bin").mkdir(parents=True)
    return env_dir


def _script(tmp_path: Path, body: str = "workflow {\n    channel.empty()\n}\n") -> PlanStep:
    script = tmp_path / "workspace" / "demo.nf"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(body, encoding="utf-8")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    return make_step(
        script=str(script),
        script_sha256=digest,
        outputs=(OutputContract(name="out", glob="results/out.txt"),),
        inputs={},
    )


def test_a_step_runs_in_the_environment_it_named(tmp_path: Path, monkeypatch) -> None:
    env_root = tmp_path / "envs"
    env_dir = _environment(env_root)
    seen: list[dict[str, object]] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen))
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    before_path = os.environ["PATH"]

    runner = NextflowStepRunner(
        FakeRegistry(),
        config(tmp_path),
        session_id="s1",
        env_root=env_root,
    )
    result = run_step(runner, tmp_path / "run", make_step(env="bio-tools"))

    assert result.state.value == "succeeded", result.error
    assert seen[0]["path"] == f"{env_dir / 'bin'}{os.pathsep}{before_path}"
    assert seen[0]["conda_prefix"] == str(env_dir)
    # The patch is scoped to the launch: the server's own environment is back.
    assert os.environ["PATH"] == before_path
    assert "CONDA_PREFIX" not in os.environ


@pytest.mark.slow
def test_the_launched_process_inherits_the_environment(tmp_path: Path, monkeypatch) -> None:
    """The real launcher path: the child sees the prefix, not just the parent."""
    env_root = tmp_path / "envs"
    env_dir = _environment(env_root)
    record = tmp_path / "child-env.txt"
    binary = tmp_path / "nextflow"
    binary.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/bash
            env > "{record}"
            exit 0
            """
        ),
        encoding="utf-8",
    )
    binary.chmod(0o755)
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    monkeypatch.setenv("AUDIT_SECRET_TOKEN", "child-canary")
    monkeypatch.setenv("OPENAI_API_KEY", "child-key-canary")
    runner = NextflowStepRunner(
        FakeRegistry(),
        NextflowConfig(
            nextflow_path=str(binary),
            work_dir=str(tmp_path / "nf"),
            profile="docker",
        ),
        session_id="s1",
        env_root=env_root,
    )

    result = run_step(
        runner, tmp_path / "run", make_step(env="bio-tools", params={}, inputs={}), inputs={}
    )

    assert result.state.value == "succeeded", result.error
    child = dict(
        line.split("=", 1)
        for line in record.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert child["PATH"].startswith(f"{env_dir / 'bin'}{os.pathsep}")
    assert child["CONDA_PREFIX"] == str(env_dir)
    assert "AUDIT_SECRET_TOKEN" not in child
    assert "OPENAI_API_KEY" not in child


def test_an_unknown_environment_is_a_prelaunch_failure(tmp_path: Path, monkeypatch) -> None:
    env_root = tmp_path / "envs"
    env_root.mkdir()
    seen: list[dict[str, object]] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen))
    runner = NextflowStepRunner(
        FakeRegistry(), config(tmp_path), session_id="s1", env_root=env_root
    )

    result = run_step(runner, tmp_path / "run", make_step(env="missing"))

    assert result.state.value == "failed"
    assert result.error_code == "prelaunch_failed"
    assert "missing" in (result.error or "")
    # Never a silent fallback to the base environment, never a phantom launch.
    assert seen == []
    assert not (tmp_path / "run" / "launch.json").exists()


def test_an_env_step_without_an_env_root_is_refused(tmp_path: Path, monkeypatch) -> None:
    seen: list[dict[str, object]] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen))
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    result = run_step(runner, tmp_path / "run", make_step(env="bio-tools"))

    assert result.state.value == "failed"
    assert "no environment root" in (result.error or "")
    assert seen == []


def test_a_local_script_step_launches_without_the_docker_profile(
    tmp_path: Path, monkeypatch
) -> None:
    seen: list[dict[str, object]] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen))
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    result = run_step(runner, tmp_path / "run", _script(tmp_path))

    assert result.state.value == "succeeded", result.error
    assert seen[0]["profile"] == ""


def test_a_local_script_with_a_container_directive_keeps_the_profile(
    tmp_path: Path, monkeypatch
) -> None:
    seen: list[dict[str, object]] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen))
    body = "process score {\n    container 'quay.io/biocontainers/mafft:7.5'\n}\n"
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    result = run_step(runner, tmp_path / "run", _script(tmp_path, body))

    assert result.state.value == "succeeded", result.error
    assert seen[0]["profile"] == "docker"


def test_a_registry_pipeline_step_keeps_the_deployment_profile(tmp_path: Path, monkeypatch) -> None:
    seen: list[dict[str, object]] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen))
    runner = NextflowStepRunner(FakeRegistry(), config(tmp_path), session_id="s1")

    result = run_step(runner, tmp_path / "run")

    assert result.state.value == "succeeded", result.error
    assert seen[0]["profile"] == "docker"


def test_the_launch_env_is_explicit_and_secret_free(tmp_path: Path, monkeypatch) -> None:
    """The launcher receives an env mapping; no secret and no global patch."""
    env_root = tmp_path / "envs"
    env_dir = _environment(env_root)
    seen: list[dict[str, object]] = []
    monkeypatch.setattr("loom.execution.nextflow_runner.run_pipeline", fake_launch(seen))
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    monkeypatch.setenv("AUDIT_SECRET_TOKEN", "launch-canary")
    monkeypatch.setenv("LOOM_API_TOKEN", "launch-token")
    runner = NextflowStepRunner(
        FakeRegistry(), config(tmp_path), session_id="s1", env_root=env_root
    )

    result = run_step(runner, tmp_path / "run", make_step(env="bio-tools"))

    assert result.state.value == "succeeded", result.error
    env = seen[0]["env"]
    assert isinstance(env, dict), "run_pipeline received no explicit env mapping"
    assert "AUDIT_SECRET_TOKEN" not in env
    assert "LOOM_API_TOKEN" not in env
    assert env["CONDA_PREFIX"] == str(env_dir)
    assert env["PATH"].startswith(f"{env_dir / 'bin'}{os.pathsep}")
    assert "CONDA_PREFIX" not in os.environ
