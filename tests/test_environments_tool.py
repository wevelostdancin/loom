"""Dynamic environment tools: isolated pixi/conda envs with a recorded lock file.

No test here installs a real package: the manager runner is injected and fakes
the filesystem effects (a prefix with conda-meta/history, or a pixi project
with pixi.lock). The tool's job is the contract around that runner — a
deterministic slug, idempotency, argv-only commands and the lock hash.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path

import pytest

from loom.agent.tools.base import ToolDispatcher, ToolEffect, ToolRegistry
from loom.agent.tools.environments import MAX_OUTPUT_CHARS, EnvironmentTools


class FakeRunner:
    """Stand-in manager: records argv, creates the files a real manager would."""

    def __init__(self, *, exit_code: int = 0, output: str = "ok") -> None:
        self.calls: list[tuple[list[str], Path]] = []
        self.exit_code = exit_code
        self.output = output

    def __call__(self, argv: list[str], cwd: Path) -> tuple[int, str]:
        self.calls.append((list(argv), cwd))
        if self.exit_code != 0:
            return self.exit_code, self.output
        binary = Path(argv[0]).name
        if binary == "pixi" and argv[1] == "init":
            project = Path(argv[2])
            project.mkdir(parents=True, exist_ok=True)
            (project / "pixi.toml").write_text("[project]\n", encoding="utf-8")
            return 0, "created project"
        if binary == "pixi" and argv[1] == "add":
            manifest = Path(argv[argv.index("--manifest-path") + 1])
            (manifest.parent / "pixi.lock").write_text("version: 1\n", encoding="utf-8")
            return 0, "added packages"
        prefix = Path(argv[argv.index("-p") + 1])
        (prefix / "conda-meta").mkdir(parents=True, exist_ok=True)
        (prefix / "conda-meta" / "history").write_text("# conda history\n", encoding="utf-8")
        return 0, "created environment"


def make_tools(
    tmp_path: Path,
    runner: FakeRunner,
    *,
    manager: str = "conda",
    env_root: Path | None = None,
) -> tuple[EnvironmentTools, ToolRegistry]:
    tools = EnvironmentTools(
        workspace=tmp_path,
        env_root=env_root if env_root is not None else tmp_path / "envs",
        manager=manager,
        timeout_s=30,
        runner=runner,
    )
    registry = ToolRegistry()
    tools.register(registry)
    return tools, registry


def test_ensure_environment_creates_a_deterministic_slug_and_lock_hash(tmp_path: Path) -> None:
    runner = FakeRunner()
    _, registry = make_tools(tmp_path, runner)

    result = ToolDispatcher().run(
        registry.get("ensure_environment"), {"packages": ["mafft", "iqtree2"]}
    )

    assert result.ok
    data = result.data
    slug = Path(data["path"]).name
    assert re.fullmatch(r"env-[0-9a-f]{12}", slug), slug
    assert Path(data["path"]).parent == (tmp_path / "envs").resolve()
    assert data["manager"] == "conda"
    assert data["packages"] == ["iqtree2", "mafft"], "provenance records the sorted set"
    lock = Path(data["lock_path"])
    assert lock == Path(data["path"]) / "conda-meta" / "history"
    assert data["lock_sha256"] == hashlib.sha256(lock.read_bytes()).hexdigest()
    assert len(runner.calls) == 1


def test_ensure_environment_is_idempotent(tmp_path: Path) -> None:
    """A second call for the same package set reuses the dir and runs no manager."""
    runner = FakeRunner()
    _, registry = make_tools(tmp_path, runner)
    dispatcher = ToolDispatcher()

    first = dispatcher.run(registry.get("ensure_environment"), {"packages": ["bwa", "fastp"]})
    second = dispatcher.run(registry.get("ensure_environment"), {"packages": ["fastp", "bwa"]})

    assert first.ok and second.ok
    assert second.data["path"] == first.data["path"]
    assert second.data["lock_sha256"] == first.data["lock_sha256"]
    assert len(runner.calls) == 1, "the manager must not run for an existing environment"


def test_the_slug_depends_on_the_packages_and_the_manager(tmp_path: Path) -> None:
    first = FakeRunner()
    second = FakeRunner()
    _, conda_registry = make_tools(tmp_path, first, manager="conda")
    _, mamba_registry = make_tools(tmp_path, second, manager="mamba")
    dispatcher = ToolDispatcher()

    conda = dispatcher.run(conda_registry.get("ensure_environment"), {"packages": ["salmon"]})
    mamba = dispatcher.run(mamba_registry.get("ensure_environment"), {"packages": ["salmon"]})
    other = dispatcher.run(
        conda_registry.get("ensure_environment"), {"packages": ["salmon", "scanpy"]}
    )

    assert conda.data["path"] != mamba.data["path"], "the manager is part of the slug"
    assert conda.data["path"] != other.data["path"], "the package set is part of the slug"


def test_a_missing_manager_is_a_structured_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    tools = EnvironmentTools(workspace=tmp_path, env_root=tmp_path / "envs", runner=FakeRunner())
    registry = ToolRegistry()
    tools.register(registry)

    result = ToolDispatcher().run(registry.get("ensure_environment"), {"packages": ["mafft"]})

    assert not result.ok
    assert result.error_code == "environment_manager_missing"
    assert "pixi" in (result.error or "") and "conda" in (result.error or "")


def test_conda_family_commands_are_plain_argv(tmp_path: Path) -> None:
    runner = FakeRunner()
    _, registry = make_tools(tmp_path, runner, manager="micromamba")

    result = ToolDispatcher().run(
        registry.get("ensure_environment"), {"packages": ["bwa", "fastp"]}
    )

    argv, cwd = runner.calls[0]
    assert argv[:2] == ["micromamba", "create"]
    assert argv[2] == "-y"
    assert argv[3] == "-p"
    assert argv[4] == result.data["path"]
    assert argv[5:9] == ["-c", "conda-forge", "-c", "bioconda"]
    assert argv[9:] == ["bwa", "fastp"]
    assert cwd == (tmp_path / "envs").resolve()


def test_pixi_initialises_a_project_then_adds_packages(tmp_path: Path) -> None:
    runner = FakeRunner()
    _, registry = make_tools(tmp_path, runner, manager="pixi")

    result = ToolDispatcher().run(
        registry.get("ensure_environment"), {"packages": ["mafft", "iqtree2"]}
    )

    assert result.ok
    project = Path(result.data["path"])
    assert [call[0][:2] for call in runner.calls] == [["pixi", "init"], ["pixi", "add"]]
    assert runner.calls[0][0][2] == str(project)
    add = runner.calls[1][0]
    assert add[add.index("--manifest-path") + 1] == str(project / "pixi.toml")
    assert add[add.index("-c") + 1] == "conda-forge"
    assert add[-2:] == ["iqtree2", "mafft"]
    assert Path(result.data["lock_path"]) == project / "pixi.lock"
    assert (
        result.data["lock_sha256"]
        == hashlib.sha256((project / "pixi.lock").read_bytes()).hexdigest()
    )


def test_env_lock_reports_the_lock_file_of_a_known_environment(tmp_path: Path) -> None:
    runner = FakeRunner()
    _, registry = make_tools(tmp_path, runner)
    dispatcher = ToolDispatcher()
    ensured = dispatcher.run(registry.get("ensure_environment"), {"packages": ["salmon"]})

    result = dispatcher.run(registry.get("env_lock"), {"name": Path(ensured.data["path"]).name})

    assert result.ok
    assert result.data["lock_path"] == ensured.data["lock_path"]
    assert result.data["lock_sha256"] == ensured.data["lock_sha256"]
    assert json.loads(result.output)["path"] == ensured.data["path"]


def test_env_lock_refuses_an_unknown_environment(tmp_path: Path) -> None:
    _, registry = make_tools(tmp_path, FakeRunner())

    result = ToolDispatcher().run(registry.get("env_lock"), {"name": "env-deadbeef0000"})

    assert not result.ok
    assert result.error_code == "environment_not_found"


def test_env_lock_refuses_a_path_outside_env_root(tmp_path: Path) -> None:
    _, registry = make_tools(tmp_path, FakeRunner())

    result = ToolDispatcher().run(registry.get("env_lock"), {"name": "../../etc"})

    assert not result.ok
    assert result.error_code == "environment_not_found"


def test_a_failed_manager_run_reports_its_output(tmp_path: Path) -> None:
    runner = FakeRunner(exit_code=2, output="solver exploded")
    _, registry = make_tools(tmp_path, runner)

    result = ToolDispatcher().run(registry.get("ensure_environment"), {"packages": ["mafft"]})

    assert not result.ok
    assert result.error_code == "environment_create_failed"
    assert "solver exploded" in (result.error or "")


def test_a_failed_manager_run_returns_its_whole_output(tmp_path: Path) -> None:
    """A conda/pixi log is the point of the call: 4k must not be the ceiling."""
    log = "".join(f"conda: solving package {index}\n" for index in range(400))
    runner = FakeRunner(exit_code=2, output=log)
    _, registry = make_tools(tmp_path, runner)

    result = ToolDispatcher().run(registry.get("ensure_environment"), {"packages": ["mafft"]})

    assert not result.ok
    assert len(log) > 4_000
    assert log.rstrip("\n") in (result.error or "")
    assert "manager output cut" not in (result.error or "")


def test_a_pathological_manager_output_is_cut_with_a_note(tmp_path: Path) -> None:
    runner = FakeRunner(exit_code=2, output="z" * (MAX_OUTPUT_CHARS + 10_000))
    _, registry = make_tools(tmp_path, runner)

    result = ToolDispatcher().run(registry.get("ensure_environment"), {"packages": ["mafft"]})

    assert not result.ok
    error = result.error or ""
    assert f"manager output cut at {MAX_OUTPUT_CHARS:,} characters" in error
    assert error.count("z") == MAX_OUTPUT_CHARS


def test_a_manager_that_creates_nothing_is_a_failure(tmp_path: Path) -> None:
    def lazy_runner(argv: list[str], cwd: Path) -> tuple[int, str]:
        return 0, "pretend success"

    tools = EnvironmentTools(
        workspace=tmp_path,
        env_root=tmp_path / "envs",
        manager="conda",
        runner=lazy_runner,
    )
    registry = ToolRegistry()
    tools.register(registry)

    result = ToolDispatcher().run(registry.get("ensure_environment"), {"packages": ["mafft"]})

    assert not result.ok
    assert result.error_code == "environment_create_failed"


def test_package_names_that_look_like_flags_are_refused(tmp_path: Path) -> None:
    runner = FakeRunner()
    _, registry = make_tools(tmp_path, runner)

    result = ToolDispatcher().run(
        registry.get("ensure_environment"), {"packages": ["--yes", "mafft"]}
    )

    assert not result.ok
    assert result.error_code == "invalid_arguments"
    assert runner.calls == []


def test_both_tools_are_compute_effect_and_exclusive(tmp_path: Path) -> None:
    _, registry = make_tools(tmp_path, FakeRunner())

    assert set(registry.all()) == {"ensure_environment", "env_lock"}
    for spec in registry.all().values():
        assert spec.effect == ToolEffect.COMPUTE
        assert spec.parallel_safe is False


def test_a_relative_env_root_resolves_against_the_workspace(tmp_path: Path) -> None:
    runner = FakeRunner()
    tools = EnvironmentTools(
        workspace=tmp_path, env_root=Path("envs"), manager="conda", runner=runner
    )
    registry = ToolRegistry()
    tools.register(registry)

    result = ToolDispatcher().run(registry.get("ensure_environment"), {"packages": ["mafft"]})

    assert result.ok
    assert Path(result.data["path"]).parent == (tmp_path / "envs").resolve()
    assert runner.calls[0][1] == (tmp_path / "envs").resolve()


def test_the_optional_name_is_recorded_but_does_not_change_the_path(tmp_path: Path) -> None:
    runner = FakeRunner()
    _, registry = make_tools(tmp_path, runner)
    dispatcher = ToolDispatcher()

    unnamed = dispatcher.run(registry.get("ensure_environment"), {"packages": ["scanpy"]})
    named = dispatcher.run(
        registry.get("ensure_environment"), {"packages": ["scanpy"], "name": "scrna"}
    )

    assert named.data["path"] == unnamed.data["path"], "the path stays a pure package-set function"
    assert named.data["name"] == "scrna"
    label = Path(named.data["path"]) / ".loom-env.json"
    assert label.is_file()
    assert json.loads(label.read_text(encoding="utf-8"))["name"] == "scrna"


@pytest.mark.parametrize(
    ("installed", "expected"),
    [
        ({"pixi", "micromamba", "mamba", "conda"}, "pixi"),
        ({"micromamba", "mamba", "conda"}, "micromamba"),
        ({"mamba", "conda"}, "mamba"),
        ({"conda"}, "conda"),
    ],
)
def test_the_manager_is_detected_in_preference_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    installed: set[str],
    expected: str,
) -> None:
    """pixi -> micromamba -> mamba -> conda: the first installed one wins."""
    monkeypatch.setattr(
        shutil, "which", lambda name: f"/usr/local/bin/{name}" if name in installed else None
    )
    runner = FakeRunner()
    tools = EnvironmentTools(workspace=tmp_path, env_root=tmp_path / "envs", runner=runner)
    registry = ToolRegistry()
    tools.register(registry)

    result = ToolDispatcher().run(registry.get("ensure_environment"), {"packages": ["mafft"]})

    assert result.ok
    assert result.data["manager"] == expected
    assert runner.calls[0][0][0] == f"/usr/local/bin/{expected}"
