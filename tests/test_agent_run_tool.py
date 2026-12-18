"""run_tool and env_info: allowlisted CLI binaries and the measured environment.

Spec §7.3: `run_tool` starts one bioinformatics binary from the policy allowlist
with an argv (never a shell string), cwd inside the workspace and timeout/memory/
disk limits; anything outside the allowlist is a structured refusal. The full
command reaches the run journal (the shell.py contract) so the audit trail names
exactly what ran. `env_info` reports the versions the session actually has, so a
design decision rests on measured capabilities instead of guesses.
"""

from __future__ import annotations

import ast
import importlib.metadata
import os
import time
from pathlib import Path

import pytest

from loom.agent.budget import Budget
from loom.agent.jobs import JobRegistry
from loom.agent.loop import ModelDecision, run_loop
from loom.agent.policy import EffectPolicy
from loom.agent.session import run_agent_session
from loom.agent.tools.base import ToolRegistry
from loom.agent.tools.run_tool import MAX_VERSION_CHARS, CliTools
from loom.core.sandbox import SandboxPolicy, SandboxResponse
from loom.events import EventBus
from loom.server import agent_driver
from loom.store import SessionStore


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


def test_run_tool_passes_an_argv_without_a_shell(cli: CliTools, workspace: Path) -> None:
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


def test_run_tool_refuses_a_path_and_reports_a_missing_binary(cli: CliTools) -> None:
    """No allowlist: a name is resolved on PATH, a path is never a tool."""
    path_attempt = cli.run_tool({"tool": "/bin/sh", "args": ["-c", "id"]})
    missing = cli.run_tool({"tool": "no-such-bio-tool-xyz", "args": []})

    assert path_attempt.ok is False
    assert path_attempt.error_code == "tool_not_allowed"
    assert missing.ok is False
    assert missing.error_code == "tool_not_found"


@pytest.mark.slow
def test_run_tool_respects_timeout_and_logs_full_command(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bindir = tmp_path / "slow-bin"
    # A provable read (samtools view) so the default ask profile lets it run
    # without an approval round-trip: the timeout and the journal are the point.
    fake_binary(bindir, "samtools", "sleep 30")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    cli = CliTools(workspace=workspace)
    registry = ToolRegistry()
    cli.register(registry)
    journal: list[dict] = []
    arguments = {"tool": "samtools", "args": ["view", "reads.bam"], "timeout_s": 1}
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
    assert row["arguments"]["tool"] == "samtools"
    assert row["arguments"]["args"] == ["view", "reads.bam"]
    assert "samtools view reads.bam" in row["summary"]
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


# -- the platform sandbox: run_tool is not a way around the bash boundary ------


def _sandboxed_cli(workspace: Path, *, sandbox_mode: str | None = None) -> CliTools:
    return CliTools(
        workspace=workspace,
        policy=SandboxPolicy(workspace=workspace, read_roots=(workspace,)),
        sandbox_mode=sandbox_mode,
    )


def test_run_tool_goes_through_the_platform_sandbox(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review round 1: the binary gets the same wrapper (and private HOME) as bash."""
    bindir = tmp_path / "sandboxed-bin"
    fake_binary(bindir, "seqkit", 'echo "wrapped=$LOOM_SANDBOXED home=$HOME"')
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr("loom.agent.tools.shell.sandbox_available", lambda policy: True)
    monkeypatch.setattr(
        "loom.agent.tools.shell.sandboxed_command",
        lambda argv, policy: ["/usr/bin/env", "LOOM_SANDBOXED=1", *argv],
    )

    result = _sandboxed_cli(workspace).run_tool({"tool": "seqkit", "args": ["stats", "reads.fq"]})

    assert result.ok, result.error
    assert result.data["sandboxed"] is True
    # The wrapper ran the binary and the child got a private HOME in the workspace.
    assert result.output == f"wrapped=1 home={workspace.resolve()}"


def test_run_tool_require_mode_fails_closed_without_a_sandbox(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "ran"
    bindir = tmp_path / "require-bin"
    fake_binary(bindir, "seqkit", f'touch "{marker}"')
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr("loom.agent.tools.shell.sandbox_available", lambda policy: False)

    result = _sandboxed_cli(workspace, sandbox_mode="require").run_tool(
        {"tool": "seqkit", "args": ["stats", "reads.fq"]}
    )

    assert result.ok is False
    assert "sandbox" in (result.error or "").lower()
    assert result.data["sandboxed"] is False
    assert not marker.exists()


def test_a_bare_cli_tools_keeps_the_unwrapped_command(cli: CliTools) -> None:
    """Direct callers and the test suite must not depend on a host sandbox."""
    result = cli.run_tool({"tool": "blastn", "args": ["-query", "reads.fa"]})

    assert result.ok
    assert result.data["sandboxed"] is False


def test_run_tool_runs_inside_the_container_backend(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The container backend confines run_tool too; the host binary never starts."""
    seen: dict[str, object] = {}

    class _Executor:
        def __init__(self, policy: SandboxPolicy) -> None:
            self.policy = policy

        def run_command(
            self, command: str, timeout_s: float = 120, *, cwd: Path | None = None
        ) -> SandboxResponse:
            seen.update({"command": command, "timeout_s": timeout_s, "cwd": cwd})
            return SandboxResponse(output="container output", exit_code=0)

    monkeypatch.setattr("loom.agent.tools.run_tool.DockerExecutor", _Executor)
    bindir = tmp_path / "container-bin"
    fake_binary(bindir, "seqkit", 'echo "host run"')
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    cli = CliTools(
        workspace=workspace,
        policy=SandboxPolicy(workspace=workspace, read_roots=(workspace,), backend="container"),
    )

    result = cli.run_tool(
        {"tool": "seqkit", "args": ["stats", "reads fq; echo x"], "timeout_s": 30}
    )

    assert result.ok
    assert result.data["sandboxed"] is True
    # One shell-quoted line for the container's bash -c: the metacharacter stays literal.
    assert str(seen["command"]).endswith("exec seqkit stats 'reads fq; echo x'")
    assert seen["cwd"] == workspace.resolve()
    assert seen["timeout_s"] == 30
    assert result.output == "container output"
    # The journal names the tool invocation, not the container's limit wrapper.
    assert result.data["command"] == "seqkit stats 'reads fq; echo x'"


def test_run_tool_resolves_the_binary_inside_the_container(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review round 2: the image's PATH decides, not the host's.

    `shutil.which` used to run before the backend branch, so a binary that only
    LOOM_SANDBOX_IMAGE carries was refused with `tool_not_found` and never
    reached the container, while a host-only binary ran the image's (absent)
    copy -- unlike `bash`, which always uses whatever the image has.
    """
    seen: dict[str, object] = {}

    class _Executor:
        def __init__(self, policy: SandboxPolicy) -> None:
            self.policy = policy

        def run_command(
            self, command: str, timeout_s: float = 120, *, cwd: Path | None = None
        ) -> SandboxResponse:
            seen.update({"command": command})
            return SandboxResponse(output="blastp from the image", exit_code=0)

    monkeypatch.setattr("loom.agent.tools.run_tool.DockerExecutor", _Executor)
    # The host has neither the binary nor a PATH entry for it.
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    lookups: list[str] = []
    monkeypatch.setattr(
        "loom.agent.tools.run_tool.shutil.which",
        lambda name, *args, **kwargs: lookups.append(name) or None,
    )
    cli = CliTools(
        workspace=workspace,
        policy=SandboxPolicy(workspace=workspace, read_roots=(workspace,), backend="container"),
    )

    result = cli.run_tool({"tool": "blastp", "args": ["-query", "reads.fa"]})

    assert result.ok, result.error
    assert result.error_code is None
    assert result.output == "blastp from the image"
    assert lookups == []  # no host resolution at all
    assert str(seen["command"]).endswith("exec blastp -query reads.fa")


def test_run_tool_applies_the_call_limits_in_the_container(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review round 2: memory_mb/disk_mb are the container's caps, not a claim.

    The container run used to take only `policy.memory_mb` (4096 by default)
    and had no file cap at all, while the result still reported the caller's
    numbers as if they had bounded the run.
    """
    seen: dict[str, object] = {}

    class _Executor:
        def __init__(self, policy: SandboxPolicy) -> None:
            self.policy = policy

        def run_command(
            self, command: str, timeout_s: float = 120, *, cwd: Path | None = None
        ) -> SandboxResponse:
            seen.update({"command": command, "memory_mb": self.policy.memory_mb})
            return SandboxResponse(output="ok", exit_code=0)

    monkeypatch.setattr("loom.agent.tools.run_tool.DockerExecutor", _Executor)
    cli = CliTools(
        workspace=workspace,
        policy=SandboxPolicy(workspace=workspace, read_roots=(workspace,), backend="container"),
    )

    result = cli.run_tool(
        {"tool": "seqkit", "args": ["stats", "reads.fq"], "memory_mb": 512, "disk_mb": 7}
    )

    assert result.ok, result.error
    # docker run --memory 512m, not the policy default 4096.
    assert seen["memory_mb"] == 512
    # RLIMIT_FSIZE inside the container's bash: 7 MiB in 1024-byte blocks.
    assert str(seen["command"]).startswith("ulimit -f 7168 ")
    assert str(seen["command"]).endswith("exec seqkit stats reads.fq")
    # The journal keeps the bare command, not the limit wrapper.
    assert result.data["command"] == "seqkit stats reads.fq"
    assert result.data["memory_mb"] == 512
    assert result.data["disk_mb"] == 7


def test_run_tool_reports_a_missing_binary_from_the_container(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A binary the image lacks is the same structured refusal as on the host."""

    class _Executor:
        def __init__(self, policy: SandboxPolicy) -> None:
            self.policy = policy

        def run_command(
            self, command: str, timeout_s: float = 120, *, cwd: Path | None = None
        ) -> SandboxResponse:
            return SandboxResponse(output="bash: line 1: blastp: command not found", exit_code=127)

    monkeypatch.setattr("loom.agent.tools.run_tool.DockerExecutor", _Executor)
    cli = CliTools(
        workspace=workspace,
        policy=SandboxPolicy(workspace=workspace, read_roots=(workspace,), backend="container"),
    )

    result = cli.run_tool({"tool": "blastp", "args": ["-query", "reads.fa"]})

    assert result.ok is False
    assert result.error_code == "tool_not_found"
    assert "sandbox image" in (result.error or "")
    assert result.data["exit_code"] == 127


def _call_name(node: ast.Call) -> str:
    """The bare function name of one call ("" when it is not a plain name)."""
    func = node.func
    return func.id if isinstance(func, ast.Name) else ""


def test_the_runner_wires_one_policy_into_both_exec_paths() -> None:
    """A wiring guard (review round 1): the registry block must not drift.

    The unit tests above prove CliTools *can* be sandboxed; this proves the
    server actually builds one `sandbox_policy_for(...)` and hands it to both
    ShellTools and CliTools, so deleting the keyword cannot silently restore
    the unconfined exec path.
    """
    # The registry block moved to the agent driver in the SessionRunnerService
    # split; the guard follows the code instead of pinning a file name.
    tree = ast.parse(Path(agent_driver.__file__).read_text(encoding="utf-8"))
    assigned: list[ast.expr] = []
    wired: list[ast.Call] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "agent_sandbox" for target in node.targets
        ):
            assigned.append(node.value)
        elif isinstance(node, ast.Call) and _call_name(node) in {"ShellTools", "CliTools"}:
            wired.append(node)

    assert len(assigned) == 1
    policy_call = assigned[0]
    assert isinstance(policy_call, ast.Call)
    assert _call_name(policy_call) == "sandbox_policy_for"
    assert {_call_name(node) for node in wired} == {"ShellTools", "CliTools"}
    for node in wired:
        keyword = next((item for item in node.keywords if item.arg == "policy"), None)
        assert keyword is not None, _call_name(node)
        assert isinstance(keyword.value, ast.Name), _call_name(node)
        assert keyword.value.id == "agent_sandbox", _call_name(node)


# --- background execution -----------------------------------------------------


def wait_for_job(jobs: JobRegistry, job_id: str, *, deadline_s: float = 10) -> dict:
    """Poll one background job until it leaves 'running'."""
    limit = time.time() + deadline_s
    while time.time() < limit:
        status = jobs.status(job_id)
        if status["status"] != "running":
            return status
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} is still running")


def test_run_tool_background_starts_a_job(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long alignment detaches: run_tool returns a job id and the job closes."""
    bindir = tmp_path / "bg-bin"
    fake_binary(bindir, "seqkit", 'echo "seqkit stats done"')
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    jobs = JobRegistry()
    tools = CliTools(workspace=workspace, jobs=jobs, session_id="s1")

    result = tools.run_tool({"tool": "seqkit", "args": ["stats"], "background": True})

    assert result.ok
    assert result.data["background"] is True
    job_id = result.data["job_id"]
    assert job_id in result.output
    status = wait_for_job(jobs, job_id)
    assert status["status"] == "done"
    assert status["exit_code"] == 0
    assert "seqkit stats done" in status["output_tail"]


def test_run_tool_background_without_a_registry_is_refused(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No registry: the honest answer is a refusal, not a silent blocking run."""
    bindir = tmp_path / "no-jobs-bin"
    fake_binary(bindir, "seqkit", 'echo "seqkit stats done"')
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    tools = CliTools(workspace=workspace)

    result = tools.run_tool({"tool": "seqkit", "args": ["stats"], "background": True})

    assert not result.ok
    assert result.error_code == "background_unavailable"


def test_env_info_returns_a_long_version_line_whole(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version line over the old 200-char cap is not cut by the tool."""
    bindir = tmp_path / "long-version-bin"
    banner = "v" + "x" * 500
    fake_binary(bindir, "seqkit", f'echo "{banner}"')
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    cli = CliTools(workspace=workspace, packages=())

    result = cli.env_info({})

    assert result.ok
    assert result.data["tools"]["seqkit"]["version"] == banner
    assert banner in result.output


def test_env_info_cuts_a_pathological_version_banner_explicitly(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pathological banner is cut with a note, never silently."""
    bindir = tmp_path / "huge-version-bin"
    banner = "v" + "x" * 3_000
    fake_binary(bindir, "seqkit", f'echo "{banner}"')
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    cli = CliTools(workspace=workspace, packages=())

    result = cli.env_info({})

    assert result.ok
    version = result.data["tools"]["seqkit"]["version"]
    assert version.startswith(banner[:MAX_VERSION_CHARS])
    assert f"version banner cut at {MAX_VERSION_CHARS} characters" in version
    assert "env_info" in version
    assert len(version) > MAX_VERSION_CHARS


# -- S1: named environments must not reintroduce server secrets ---------------


def test_run_tool_with_named_env_does_not_leak_canary_secrets(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S1: env=<name> merges the env bin onto the allowlist, never onto os.environ."""
    env_root = tmp_path / "envs"
    env_dir = env_root / "env-test"
    fake_binary(
        env_dir / "bin",
        "envdump",
        'printf "%s|%s|%s" "$OPENAI_API_KEY" "$LOOM_API_TOKEN" "$LOOM_TEST_API_KEY"',
    )
    for name, value in {
        "OPENAI_API_KEY": "CANARY-S1-OPENAI",
        "LOOM_API_TOKEN": "CANARY-S1-API-TOKEN",
        "LOOM_TEST_API_KEY": "CANARY-S1-LOOM-TEST",
        "LOOM_UPDATER_TOKEN": "CANARY-S1-UPDATER",
    }.items():
        monkeypatch.setenv(name, value)
    cli = CliTools(workspace=workspace, env_root=env_root)

    result = cli.run_tool({"tool": "envdump", "env": "env-test"})

    assert result.ok, result.error
    assert result.output == "||"
