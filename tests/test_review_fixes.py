"""Review fixes from #plan-3: config, validation and the one-source coverage gate."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from loom.core.config import LoomConfig, NextflowConfig
from loom.registry.loader import NextflowSpec

ROOT = Path(__file__).resolve().parents[1]


def test_pre_command_timeout_is_a_config_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOM_PRE_COMMAND_TIMEOUT_S", "12.5")
    assert LoomConfig().pre_command_timeout_s == 12.5


def test_pre_command_timeout_defaults_to_one_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOM_PRE_COMMAND_TIMEOUT_S", raising=False)
    assert LoomConfig().pre_command_timeout_s == 3600.0


def test_the_step_runner_takes_the_pre_command_timeout_from_its_config() -> None:
    from loom.execution.nextflow_runner import NextflowStepRunner

    runner = NextflowStepRunner(
        object(),  # type: ignore[arg-type] - the constructor only stores the registry
        NextflowConfig(pre_command_timeout_s=0.5),
        session_id="s1",
    )
    assert runner._pre_command_timeout_s == 0.5


def test_an_absolute_script_path_is_a_valid_nextflow_pipeline() -> None:
    spec = NextflowSpec(pipeline="/tmp/loom/run/script.nf", revision="local")
    assert spec.pipeline == "/tmp/loom/run/script.nf"


@pytest.mark.parametrize(
    "bad",
    ["-rf", " /tmp/x.nf", "/tmp/x y.nf", ""],
)
def test_nextflow_pipeline_still_rejects_option_like_and_whitespace_values(bad: str) -> None:
    with pytest.raises(ValueError):
        NextflowSpec(pipeline=bad, revision="local")


def test_dead_agent_fallback_flag_is_gone() -> None:
    assert not hasattr(LoomConfig(), "agent_fallback_enabled")


def test_coverage_gate_lives_in_pyproject() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert config["tool"]["coverage"]["report"]["fail_under"] == 82


def test_ci_does_not_duplicate_the_coverage_threshold() -> None:
    workflow = (ROOT / ".github/workflows/regression.yml").read_text(encoding="utf-8")
    assert "--cov-fail-under" not in workflow
    assert "--cov=loom" in workflow


def test_make_test_measures_coverage() -> None:
    lines = (ROOT / "Makefile").read_text(encoding="utf-8").splitlines()
    start = next(index for index, line in enumerate(lines) if line.startswith("test:"))
    recipe: list[str] = []
    for line in lines[start + 1 :]:
        if not line.startswith("\t"):
            break
        recipe.append(line)
    assert any("--cov=loom" in line for line in recipe)
    assert not any("--cov-fail-under" in line for line in recipe)


def test_readme_does_not_claim_one_shared_connection() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "one shared connection" not in readme.lower()
    assert "read-only" in readme


def test_invalidation_is_documented_as_an_operator_path_without_owner_check() -> None:
    from loom.execution.ledger import RunLedger

    doc = RunLedger.mark_verification.__doc__ or ""
    assert "INVALID" in doc
    assert "owner" in doc.lower()


def test_the_manifest_driver_copies_the_pre_command_timeout_into_the_run_config() -> None:
    from types import SimpleNamespace

    from loom.server.manifest_driver import ManifestMixin

    config = LoomConfig(pre_command_timeout_s=7.5)
    run_config = ManifestMixin._run_config(SimpleNamespace(config=config))
    assert run_config.nextflow.pre_command_timeout_s == 7.5
    assert run_config.nextflow.run_timeout_s == config.run_timeout_seconds
