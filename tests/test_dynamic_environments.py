"""Dynamic environments: ensure_environment output usable by run_tool and bash.

A conda/pixi environment is useless to the agent if the tools that would run
inside it cannot reach its bin/: the sandbox denies the prefix and PATH still
points at the base interpreter. These tests pin the seam between the
environment builder and the two launchers, and the provenance record that
makes a report name the exact package set a run used.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from loom.agent.tools.environments import (
    EnvironmentTools,
    environment_prefix,
    environment_process_env,
    list_environments,
    resolve_env_argument,
    resolve_environment,
)
from loom.agent.tools.run_tool import CliTools
from loom.agent.tools.shell import ShellTools


def _fake_env(root: Path, name: str = "env-test", *, pixi: bool = False) -> Path:
    """One environment directory with an executable called hello."""
    env_dir = root / name
    bin_dir = env_dir / ".pixi" / "envs" / "default" / "bin" if pixi else env_dir / "bin"
    bin_dir.mkdir(parents=True)
    tool = bin_dir / "hello"
    tool.write_text("#!/bin/sh\necho hello-from-env\n", encoding="utf-8")
    tool.chmod(0o755)
    return env_dir


def test_a_name_is_a_directory_name_never_a_path(tmp_path: Path) -> None:
    root = tmp_path / "envs"
    root.mkdir()
    _fake_env(root)

    for raw in ("../env-test", "/etc", "env-test/bin", ".", ".."):
        with pytest.raises(ValueError):
            resolve_environment(root, raw)

    assert resolve_environment(root, "env-test") == (root / "env-test").resolve()


def test_a_half_created_environment_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "envs"
    (root / "env-empty").mkdir(parents=True)

    with pytest.raises(ValueError, match="no bin"):
        environment_prefix(root / "env-empty")

    env_dir, error = resolve_env_argument(root, "env-empty")
    assert env_dir is None
    assert error is not None and "no bin" in error


def test_both_manager_layouts_are_found(tmp_path: Path) -> None:
    conda = _fake_env(tmp_path / "conda")
    pixi = _fake_env(tmp_path / "pixi", pixi=True)

    assert environment_prefix(conda) == conda
    assert environment_prefix(pixi) == pixi / ".pixi" / "envs" / "default"


def test_the_environment_wins_on_path_and_keeps_the_base_path(tmp_path: Path) -> None:
    env_dir = _fake_env(tmp_path)

    values = environment_process_env(env_dir, {"PATH": "/usr/bin", "HOME": "/home/x"})

    assert values["PATH"].startswith(str(env_dir / "bin") + os.pathsep)
    assert values["PATH"].endswith("/usr/bin")
    assert values["CONDA_PREFIX"] == str(env_dir)
    assert values["HOME"] == "/home/x"


def test_list_environments_reports_packages_and_label(tmp_path: Path) -> None:
    env_dir = _fake_env(tmp_path)
    (env_dir / ".loom-env.json").write_text(
        json.dumps({"name": "trees", "packages": ["iqtree2", "mafft"]}),
        encoding="utf-8",
    )

    found = list_environments(tmp_path)

    assert [item["name"] for item in found] == ["env-test"]
    assert found[0]["label"] == "trees"
    assert found[0]["packages"] == ["iqtree2", "mafft"]


def test_run_tool_runs_the_binary_of_a_named_environment(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env_root = tmp_path / "envs"
    _fake_env(env_root)
    tools = CliTools(workspace=workspace, env_root=env_root)

    result = tools.run_tool({"tool": "hello", "env": "env-test"})

    assert result.ok is True, result.error
    assert "hello-from-env" in (result.output or "")
    assert result.data["env"] == "env-test"


def test_run_tool_refuses_an_unknown_environment(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env_root = tmp_path / "envs"
    env_root.mkdir()
    tools = CliTools(workspace=workspace, env_root=env_root)

    result = tools.run_tool({"tool": "hello", "env": "env-missing"})

    assert result.ok is False
    assert result.error_code == "environment_not_found"


def test_bash_runs_a_command_of_a_named_environment(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env_root = tmp_path / "envs"
    _fake_env(env_root)
    tools = ShellTools(workspace=workspace, env_root=env_root)

    result = tools.run({"command": "hello", "env": "env-test"})

    assert result.ok is True, result.error
    assert "hello-from-env" in (result.output or "")


def test_bash_refuses_an_unknown_environment(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    tools = ShellTools(workspace=workspace, env_root=tmp_path / "envs")

    result = tools.run({"command": "echo hi", "env": "env-missing"})

    assert result.ok is False
    assert "environment" in (result.error or "")


def test_env_info_lists_the_environments_already_built(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env_root = tmp_path / "envs"
    env_dir = _fake_env(env_root)
    (env_dir / ".loom-env.json").write_text(
        json.dumps({"name": "trees", "packages": ["iqtree2"]}),
        encoding="utf-8",
    )
    tools = CliTools(workspace=workspace, env_root=env_root, binaries=())

    result = tools.env_info({})

    assert result.ok is True
    assert result.data["environments"][0]["name"] == "env-test"
    assert "iqtree2" in (result.output or "")


def test_ensure_environment_reports_the_environment_for_provenance(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env_root = tmp_path / "envs"
    recorded: list[dict] = []

    def runner(argv: list[str], cwd: Path) -> tuple[int, str]:
        # The manager would solve the packages; the seam only needs the prefix.
        target = Path(argv[argv.index("-p") + 1]) if "-p" in argv else None
        if target is not None:
            (target / "bin").mkdir(parents=True, exist_ok=True)
        return 0, ""

    tools = EnvironmentTools(
        workspace,
        env_root,
        manager="conda",
        runner=runner,
        on_ready=recorded.append,
    )

    result = tools.ensure_environment({"packages": ["iqtree2"], "name": "trees"})

    assert result.ok is True, result.error
    assert recorded and recorded[0]["path"].startswith(str(env_root))
    assert recorded[0]["packages"] == ["iqtree2"]
    assert recorded[0]["name"] == "trees"
