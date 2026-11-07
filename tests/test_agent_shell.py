"""The bash tool: the LOOM_AGENT_SHELL gate, workspace bounds, timeout kill.

Policy floors are checked before anything runs; every executed command must
reach the run journal with its full command line (RO-Crate env/log).
"""

from __future__ import annotations

import subprocess
import time
import tracemalloc
from pathlib import Path

import pytest

from loom.agent.budget import Budget
from loom.agent.loop import ModelDecision, run_loop
from loom.agent.output import DEFAULT_TOOL_OUTPUT_CHARS
from loom.agent.policy import EffectPolicy, PolicyAction
from loom.agent.tools.base import ToolRegistry, ToolSpec
from loom.agent.tools.files import WorkspaceFiles
from loom.agent.tools.network import NetworkTools
from loom.agent.tools.shell import ShellTools
from loom.core.sandbox import SandboxPolicy, SandboxResponse


def bash_spec(tmp_path: Path) -> ToolSpec:
    registry = ToolRegistry()
    ShellTools(workspace=tmp_path).register(registry)
    return registry.get("bash")


def test_shell_asks_by_default(tmp_path: Path, monkeypatch) -> None:
    # spec §3.2: LOOM_AGENT_SHELL defaults to ask — approval before execution.
    monkeypatch.delenv("LOOM_AGENT_SHELL", raising=False)

    decision = EffectPolicy(workspace=tmp_path).check(bash_spec(tmp_path), {"command": "echo hi"})

    assert decision.action is PolicyAction.ASK


def test_shell_off_denies_every_command(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LOOM_AGENT_SHELL", "off")

    decision = EffectPolicy(workspace=tmp_path).check(bash_spec(tmp_path), {"command": "echo hi"})

    assert decision.action is PolicyAction.DENY


def test_shell_ask_mode_asks_for_approval(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LOOM_AGENT_SHELL", "ask")

    decision = EffectPolicy(workspace=tmp_path).check(bash_spec(tmp_path), {"command": "echo hi"})

    assert decision.action is PolicyAction.ASK


def test_a_hardline_command_is_denied_even_when_shell_is_on(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LOOM_AGENT_SHELL", "on")

    decision = EffectPolicy(workspace=tmp_path).check(bash_spec(tmp_path), {"command": "rm -rf /"})

    assert decision.action is PolicyAction.DENY
    assert "hardline" in decision.provenance


def test_bash_runs_a_command_with_bash_c(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LOOM_AGENT_SHELL", "on")

    result = ShellTools(workspace=tmp_path).run(
        {"command": "echo hello-$((6*7))", "cwd": None, "timeout": 10}
    )

    assert result.ok
    assert result.output == "hello-42"
    assert "echo hello-$((6*7))" in result.summary
    assert result.data["command"] == "echo hello-$((6*7))"


def test_bash_a_failing_command_reports_exit_code_and_output(tmp_path: Path) -> None:
    result = ShellTools(workspace=tmp_path).run(
        {"command": "echo out; echo err 1>&2; exit 3", "cwd": None, "timeout": 10}
    )

    assert not result.ok
    error = result.error or ""
    assert "exit code 3" in error
    assert "out" in error and "err" in error


def test_bash_timeout_kills_the_process_group(tmp_path: Path) -> None:
    started = time.monotonic()

    result = ShellTools(workspace=tmp_path).run({"command": "sleep 30", "cwd": None, "timeout": 1})

    assert not result.ok
    assert "timed out" in (result.error or "")
    assert result.data["timed_out"] is True
    assert time.monotonic() - started < 10


def test_bash_cwd_stays_inside_the_workspace(tmp_path: Path) -> None:
    tools = ShellTools(workspace=tmp_path)
    (tmp_path / "sub").mkdir()

    escaped = tools.run({"command": "pwd", "cwd": "../escape", "timeout": 10})
    inside = tools.run({"command": "pwd", "cwd": "sub", "timeout": 10})

    assert not escaped.ok
    assert "workspace" in (escaped.error or "")
    assert inside.ok
    assert inside.output.strip().endswith("/sub")


def test_every_command_reaches_the_run_journal(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LOOM_AGENT_SHELL", "on")
    registry = ToolRegistry()
    ShellTools(workspace=tmp_path).register(registry)
    journal: list[dict] = []
    decisions = iter(
        [
            ModelDecision(
                thought="probe",
                tool="bash",
                arguments={"command": "echo journal-me", "cwd": None, "timeout": 10},
                tool_call_id="call_1",
            ),
            ModelDecision(thought="done", final="finished"),
        ]
    )

    run = run_loop(
        decide=lambda observations: next(decisions),
        registry=registry,
        budget=Budget(max_steps=5),
        journal=journal.append,
        policy=EffectPolicy(workspace=tmp_path),
        on_message=lambda group: None,
    )

    assert run.stop.value == "final"
    row = next(item for item in journal if item.get("kind") == "tool_call")
    assert row["arguments"]["command"] == "echo journal-me"
    assert "echo journal-me" in row["summary"]
    assert "journal-me" in row["observation"]


def test_read_only_tools_are_parallel_safe_but_mutating_ones_are_not(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry()
    NetworkTools(workspace=tmp_path).register(registry)
    ShellTools(workspace=tmp_path).register(registry)
    WorkspaceFiles(tmp_path).register(registry)

    for name in (
        "papers",
        "ncbi",
        "uniprot",
        "ensembl",
        "pdb",
        "literature",
        "kegg",
        "web_fetch",
    ):
        assert registry.get(name).parallel_safe is True, name
    for name in ("bash", "write_file", "download"):
        assert registry.get(name).parallel_safe is False, name


# -- container backend (Task 10) ----------------------------------------------


def test_bash_container_backend_uses_the_container_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOOM_SANDBOX_BACKEND", "container")
    calls: list[tuple[str, float]] = []

    class FakeDocker:
        def __init__(self, policy: SandboxPolicy) -> None:
            pass

        def run_command(self, command: str, timeout_s: float = 120, *, cwd=None) -> SandboxResponse:
            calls.append((command, timeout_s))
            return SandboxResponse(output="from-docker", exit_code=0)

    monkeypatch.setattr("loom.agent.tools.shell.DockerExecutor", FakeDocker)

    result = ShellTools(workspace=tmp_path).run({"command": "echo hi", "cwd": None, "timeout": 7})

    assert result.ok
    assert result.output == "from-docker"
    assert calls == [("echo hi", 7)]


def test_bash_container_backend_fails_closed_without_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # fail closed: the command must NOT quietly run on the host instead.
    monkeypatch.setenv("LOOM_SANDBOX_BACKEND", "container")
    monkeypatch.setattr("loom.core.sandbox_container.shutil.which", lambda *_: None)
    marker = tmp_path / "marker.txt"

    result = ShellTools(workspace=tmp_path).run(
        {"command": f"touch {marker}", "cwd": None, "timeout": 10}
    )

    assert not result.ok
    assert "SANDBOX_UNAVAILABLE" in (result.error or "")
    assert not marker.exists()


# -- bounded output capture (I4) ----------------------------------------------


_HUGE_OUTPUT = "yes x | head -c 100000000"


def test_a_huge_output_is_capped_and_never_buffered_in_memory(tmp_path: Path) -> None:
    """I4: communicate() must not buffer a 100 MB dump in RAM."""
    tools = ShellTools(workspace=tmp_path)
    tracemalloc.start()
    try:
        result = tools.run({"command": _HUGE_OUTPUT, "cwd": None, "timeout": 60})
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result.ok
    assert len(result.output) <= DEFAULT_TOOL_OUTPUT_CHARS
    assert peak < 8 * 1024 * 1024, f"{peak} bytes buffered in memory"


def test_the_container_backend_caps_a_huge_output_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I4: the docker executor's streams get the same file + tail treatment."""
    real_popen = subprocess.Popen

    def bash_popen(argv: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        return real_popen(["bash", "-c", _HUGE_OUTPUT], **kwargs)  # type: ignore[arg-type]

    monkeypatch.setenv("LOOM_SANDBOX_BACKEND", "container")
    monkeypatch.setattr("loom.core.sandbox_container.shutil.which", lambda *_: "/usr/bin/docker")
    monkeypatch.setattr("loom.core.sandbox_container.subprocess.Popen", bash_popen)
    tools = ShellTools(workspace=tmp_path)
    tracemalloc.start()
    try:
        result = tools.run({"command": "echo ignored", "cwd": None, "timeout": 60})
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result.ok
    assert len(result.output) <= 2 * DEFAULT_TOOL_OUTPUT_CHARS
    assert peak < 8 * 1024 * 1024, f"{peak} bytes buffered in memory"
