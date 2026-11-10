"""run_tool and env_info: allowlisted CLI binaries and the measured environment.

Spec §7.3: `run_tool` starts one bioinformatics binary from the policy allowlist
with an argv (never a shell string), cwd inside the workspace and timeout/memory/
disk limits; anything outside the allowlist is a structured refusal. The full
command reaches the run journal (the shell.py contract) so the audit trail names
exactly what ran. `env_info` reports the versions the session actually has, so a
design decision rests on measured capabilities instead of guesses.
"""

from __future__ import annotations

import importlib.metadata
import os
import time
from pathlib import Path

import pytest

from loom.agent.budget import Budget
from loom.agent.loop import ModelDecision, run_loop
from loom.agent.policy import EffectPolicy
from loom.agent.session import run_agent_session
from loom.agent.tools.base import ToolRegistry
from loom.agent.tools.run_tool import CliTools
from loom.server.events import EventBus
from loom.server.store import SessionStore


def fake_binary(directory: Path, name: str, body: str) -> Path:
    """An executable stand-in for one allowlisted CLI tool."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    return path


@pytest.fixture
def cli(workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CliTools:
    bindir = tmp_path / "bin"
    fake_binary(bindir, "seqkit", 'echo "seqkit v2.9.0"')
    # Echoes its argv: proves run_tool passes arguments without a shell.
    fake_binary(bindir, "blastn", 'printf "%s\\n" "$@"')
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return CliTools(workspace=workspace, packages=("numpy", "no-such-loom-package"))


def scripted(decisions: list[ModelDecision]):
    pending = iter(decisions)

    def decide(observations: list[str]) -> ModelDecision:
        return next(pending, decisions[-1])

    return decide


def test_run_tool_allowlisted_binary_executes(cli: CliTools, workspace: Path) -> None:
    result = cli.run_tool(
        {
            "tool": "blastn",
            "args": ["-query", "reads.fa; echo injected", "-db", "nt"],
            "timeout_s": 10,
        }
    )

    assert result.ok
    # argv, not a shell line: the metacharacter stays one literal argument.
    assert result.output.splitlines() == ["-query", "reads.fa; echo injected", "-db", "nt"]
    assert result.data["command"] == "blastn -query 'reads.fa; echo injected' -db nt"
    assert result.data["exit_code"] == 0
    assert result.data["cwd"] == str(workspace.resolve())
    assert "blastn" in result.summary


def test_run_tool_rejects_non_allowlisted(cli: CliTools) -> None:
    outside = cli.run_tool({"tool": "curl", "args": ["https://example.org"]})
    path_attempt = cli.run_tool({"tool": "/bin/sh", "args": ["-c", "id"]})

    assert outside.ok is False
    assert outside.error_code == "tool_not_allowed"
    assert "curl" in (outside.error or "")
    assert path_attempt.error_code == "tool_not_allowed"


def test_run_tool_respects_timeout_and_logs_full_command(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindir = tmp_path / "slow-bin"
    fake_binary(bindir, "blastp", "sleep 30")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    cli = CliTools(workspace=workspace)
    registry = ToolRegistry()
    cli.register(registry)
    journal: list[dict] = []
    arguments = {"tool": "blastp", "args": ["-query", "reads.fa"], "timeout_s": 1}
    started = time.monotonic()

    run = run_loop(
        decide=scripted(
            [
                ModelDecision(
                    thought="search", tool="run_tool", arguments=arguments, tool_call_id="call_1"
                ),
                ModelDecision(thought="done", final="finished"),
            ]
        ),
        registry=registry,
        budget=Budget(max_steps=5),
        journal=journal.append,
        policy=EffectPolicy(workspace=workspace),
        on_message=lambda group: None,
    )

    assert run.stop.value == "final"
    assert time.monotonic() - started < 10
    row = next(item for item in journal if item.get("kind") == "tool_call")
    # The full command is in the journal, not just the tool name.
    assert row["arguments"]["tool"] == "blastp"
    assert row["arguments"]["args"] == ["-query", "reads.fa"]
    assert "blastp -query reads.fa" in row["summary"]
    assert "timed out" in row["observation"]


def test_run_tool_keeps_the_full_command_in_the_durable_journal(
    cli: CliTools, workspace: Path, tmp_path: Path
) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    events = EventBus(store)
    registry = ToolRegistry()
    cli.register(registry)

    run_agent_session(
        store=store,
        events=events,
        session_id="s1",
        workspace=workspace,
        budget=Budget(max_steps=5),
        decider=scripted(
            [
                ModelDecision(
                    thought="count reads",
                    tool="run_tool",
                    arguments={"tool": "seqkit", "args": ["stats", "reads.fq"]},
                ),
                ModelDecision(thought="done", final="ok"),
            ]
        ),
        registry=registry,
    )

    rows = [row for row in store.decisions("s1") if row.get("tool") == "run_tool"]
    assert rows, store.decisions("s1")
    rationale = str(rows[0].get("rationale") or "")
    assert "command:" in rationale
    for fragment in ("seqkit", "stats", "reads.fq"):
        assert fragment in rationale, rationale


def test_env_info_reports_tools_and_packages(cli: CliTools) -> None:
    result = cli.env_info({})

    assert result.ok
    assert result.data["tools"]["seqkit"]["version"] == "seqkit v2.9.0"
    assert str(result.data["tools"]["seqkit"]["path"]).endswith("seqkit")
    numpy_version = importlib.metadata.version("numpy")
    assert result.data["packages"]["numpy"] == numpy_version
    assert result.data["packages"]["no-such-loom-package"] == "missing"
    assert f"numpy {numpy_version}" in result.output
    assert "seqkit v2.9.0" in result.output
    # Every allowlisted binary is reported, installed or not.
    assert "samtools" in result.data["tools"]


def test_env_info_is_a_compute_effect_that_needs_no_approval(
    cli: CliTools, workspace: Path
) -> None:
    registry = ToolRegistry()
    cli.register(registry)
    spec = registry.get("env_info")

    decision = EffectPolicy(workspace=workspace).check(spec, {})

    assert decision.action.value == "allow"
    assert registry.get("run_tool").effect.value == "shell"
