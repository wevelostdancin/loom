"""Autonomy profiles (free/smart/manual): gates, ladder and budgets (spec §5)."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.agent.budget import Budget
from loom.agent.guardrails import (
    DEFAULT_GUARDRAILS,
    GuardrailAction,
    Guardrails,
    GuardrailThresholds,
)
from loom.agent.loop import AgentStop, ModelDecision, run_loop
from loom.agent.policy import (
    HITL_PROFILES,
    DiskBudget,
    HitlProfile,
    PolicyAction,
    hitl_profile,
)
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.core.config import LoomConfig

MB = 1024 * 1024


class _Args(ToolArgs):
    path: str = "."
    command: str = ""
    n: int = 1


def _spec(effect: ToolEffect, name: str = "tool") -> ToolSpec:
    return ToolSpec(
        name=name,
        description="test",
        effect=effect,
        args_model=_Args,
        run=lambda args: ToolResult(ok=True, output="ran"),
    )


def _free_policy(tmp_path: Path, **kwargs: object):
    profile = hitl_profile("free", **kwargs)
    return profile.policy(workspace=tmp_path)


def test_free_profile_asks_nothing_within_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOOM_AGENT_SHELL", raising=False)
    policy = _free_policy(tmp_path)

    calls = (
        (_spec(ToolEffect.READ, "read_file"), {"path": "notes.md"}),
        (_spec(ToolEffect.NETWORK, "literature"), {}),
        (_spec(ToolEffect.NETWORK, "download"), {"path": "in/data.fa"}),
        (_spec(ToolEffect.COMPUTE, "run_python"), {}),
        (_spec(ToolEffect.COMPUTE, "run_plan"), {}),
        (_spec(ToolEffect.SHELL, "bash"), {"command": "python train.py"}),
    )
    for spec, arguments in calls:
        decision = policy.check(spec, arguments)
        assert decision.action is PolicyAction.ALLOW, (spec.name, decision.findings)


def test_free_profile_still_stops_hardline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOM_AGENT_SHELL", raising=False)
    profile = hitl_profile("free")
    policy = profile.policy(workspace=tmp_path, deny_globs=("*.env",))

    hardline = policy.check(_spec(ToolEffect.SHELL, "bash"), {"command": "rm -rf /"})
    assert hardline.action is PolicyAction.DENY
    assert hardline.provenance == "hardline floor"

    denied_path = policy.check(_spec(ToolEffect.READ, "read_file"), {"path": "prod.env"})
    assert denied_path.action is PolicyAction.DENY
    assert denied_path.provenance == "user deny-glob"


def test_free_profile_gates_shell_without_a_platform_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec §5: the free shell is free only behind a working platform sandbox.

    Without sandbox-exec/bwrap the preset must not keep ``shell_mode="on"``:
    an arbitrary command goes back to the operator's approval instead of
    running unwrapped on the host. The hardline floor and the provable reads
    are unaffected.
    """
    monkeypatch.delenv("LOOM_AGENT_SHELL", raising=False)
    policy = hitl_profile("free").policy(workspace=tmp_path, sandbox_available=False)

    assert policy.shell_mode == "ask"
    shell = policy.check(_spec(ToolEffect.SHELL, "bash"), {"command": "rm -rf ~"})
    assert shell.action is PolicyAction.ASK
    # run_tool is the same shell boundary: an allowlisted binary must not run
    # unwrapped either.
    tool = policy.check(
        _spec(ToolEffect.SHELL, "run_tool"),
        {"tool": "blastn", "args": ["-query", "reads.fa"]},
    )
    assert tool.action is PolicyAction.ASK
    # A provable read stays free: the wrapper is not what makes `ls` safe.
    assert (
        policy.check(_spec(ToolEffect.SHELL, "bash"), {"command": "ls"}).action
        is PolicyAction.ALLOW
    )
    # The hardline floor runs before any profile gate.
    hardline = policy.check(_spec(ToolEffect.SHELL, "bash"), {"command": "rm -rf /"})
    assert hardline.action is PolicyAction.DENY


def test_free_profile_keeps_unattended_shell_behind_the_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where sandbox-exec/bwrap works the preset keeps its no-question shell."""
    monkeypatch.delenv("LOOM_AGENT_SHELL", raising=False)
    policy = hitl_profile("free").policy(workspace=tmp_path, sandbox_available=True)

    assert policy.shell_mode == "on"
    assert (
        policy.check(_spec(ToolEffect.SHELL, "bash"), {"command": "rm -rf ~"}).action
        is PolicyAction.ALLOW
    )
    tool = policy.check(
        _spec(ToolEffect.SHELL, "run_tool"),
        {"tool": "blastn", "args": ["-query", "reads.fa"]},
    )
    assert tool.action is PolicyAction.ALLOW


def test_require_approval_flag_restores_run_plan_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOOM_AGENT_SHELL", raising=False)
    profile = hitl_profile("free", require_plan_approval=True)
    policy = profile.policy(workspace=tmp_path)

    assert profile.require_plan_approval is True
    assert "run_plan" in profile.ask_tools
    assert policy.check(_spec(ToolEffect.COMPUTE, "run_plan"), {}).action is PolicyAction.ASK
    # Only run_plan comes back: a read stays free.
    assert policy.check(_spec(ToolEffect.READ, "read_file"), {}).action is PolicyAction.ALLOW


def test_free_profile_repeated_action_warns_at_6_halts_at_12() -> None:
    free = HITL_PROFILES["free"]
    assert free.guardrails.repeated_action == GuardrailThresholds(warn_at=6, halt_at=12)

    guard = Guardrails.for_run(config=free.guardrails)
    verdicts = [guard.observe_action("same") for _ in range(12)]
    warns = [item for item in verdicts if item is not None and item.action is GuardrailAction.WARN]
    halts = [item for item in verdicts if item is not None and item.action is GuardrailAction.HALT]
    assert [item.count for item in warns] == [6]
    assert [item.count for item in halts] == [12]


def test_the_free_ladder_reaches_the_loop(tmp_path: Path) -> None:
    """The profile's thresholds are wired into the loop, not just declared."""
    calls = {"n": 0}

    def run(args: dict[str, int]) -> ToolResult:
        calls["n"] += 1
        return ToolResult(ok=True, output=f"ran {calls['n']}")

    registry = ToolRegistry()
    registry.register(
        ToolSpec(name="echo", description="test", effect=ToolEffect.READ, args_model=_Args, run=run)
    )

    def decide(observations: list[str]) -> ModelDecision:
        return ModelDecision(thought="again", tool="echo", arguments={"n": 1})

    result = run_loop(
        decide=decide,
        registry=registry,
        budget=Budget(),
        guardrails=HITL_PROFILES["free"].guardrails,
    )

    # The default ladder would stop at three repeats; the free one runs to 12
    # and warns once at 6 on the way.
    assert result.stop is AgentStop.LOOP
    assert result.steps == 12
    assert "the same action was repeated 12 times" in result.reason
    assert any(
        "repeated the same action; change the approach" in item for item in result.observations
    )


def test_disk_budget_counts_corpus_and_downloads() -> None:
    budget = DiskBudget(disk_budget_mb=10, download_limit_mb=5)

    assert budget.refuse("corpus", 3 * MB) is None
    budget.set_corpus_bytes(3 * MB)
    assert budget.refuse("download", 4 * MB) is None
    budget.add_download(4 * MB)

    assert budget.used_bytes == 7 * MB

    # A refused charge is not counted: the download cap is separate and smaller.
    over_download = budget.refuse("download", 2 * MB)
    assert over_download is not None
    assert "download" in over_download
    assert budget.used_bytes == 7 * MB

    # The session cap covers corpus and downloads together.
    total = DiskBudget(disk_budget_mb=5, download_limit_mb=5)
    total.set_corpus_bytes(4 * MB)
    assert total.refuse("download", 2 * MB) is not None

    # 0 means "no cap" for both.
    unlimited = DiskBudget(disk_budget_mb=0, download_limit_mb=0)
    assert unlimited.refuse("download", 10_000 * MB) is None


def test_free_profile_doubles_the_step_budget() -> None:
    free = HITL_PROFILES["free"]
    assert free.step_budget(500) == 1000
    # 0 is unlimited and stays unlimited (doubling it would be a cap).
    assert free.step_budget(0) == 0
    assert HITL_PROFILES["smart"].step_budget(500) == 500


def test_smart_profile_runs_on_containment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Auto asks nothing: the sandbox, the floor and the budgets bound it.

    The pilot asked for every shell command and every download, which turned
    an autonomous run into a queue of prompts. The hardline floor and the
    workspace bound are unchanged; an operator who wants the gate back sets
    LOOM_AGENT_ASK_EFFECTS=shell,network.
    """
    monkeypatch.delenv("LOOM_AGENT_SHELL", raising=False)
    policy = HITL_PROFILES["smart"].policy(workspace=tmp_path)

    assert policy.check(_spec(ToolEffect.READ, "read_file"), {}).action is PolicyAction.ALLOW
    assert (
        policy.check(_spec(ToolEffect.NETWORK, "download"), {"path": "in/x.fa"}).action
        is PolicyAction.ALLOW
    )
    assert (
        policy.check(_spec(ToolEffect.SHELL, "bash"), {"command": "python train.py"}).action
        is PolicyAction.ALLOW
    )
    # The floor still runs before the preset, and the workspace still bounds a
    # write: freedom inside the sandbox is not freedom outside it.
    assert (
        policy.check(_spec(ToolEffect.SHELL, "bash"), {"command": "rm -rf /"}).action
        is PolicyAction.DENY
    )
    assert (
        policy.check(_spec(ToolEffect.WRITE, "write_file"), {"path": "/etc/passwd"}).action
        is PolicyAction.DENY
    )


def test_smart_profile_honours_the_operator_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOOM_AGENT_SHELL", raising=False)
    profile = HITL_PROFILES["smart"]
    policy = profile.policy(workspace=tmp_path, ask_effects=frozenset({ToolEffect.NETWORK}))

    # A download asks again; a plain read stays free.
    assert (
        policy.check(_spec(ToolEffect.NETWORK, "download"), {"path": "in/x.fa"}).action
        is PolicyAction.ASK
    )
    assert policy.check(_spec(ToolEffect.READ, "read_file"), {}).action is PolicyAction.ALLOW


def test_manual_profile_pauses_after_each_step() -> None:
    assert HITL_PROFILES["manual"].pause_each_step is True
    assert HITL_PROFILES["smart"].pause_each_step is False
    assert HITL_PROFILES["free"].pause_each_step is False


def test_smart_keeps_the_default_ladder() -> None:
    assert HITL_PROFILES["smart"].guardrails == DEFAULT_GUARDRAILS
    assert HITL_PROFILES["manual"].guardrails == DEFAULT_GUARDRAILS


def test_every_profile_is_a_hitl_profile() -> None:
    assert set(HITL_PROFILES) == {"free", "smart", "manual"}
    assert all(isinstance(profile, HitlProfile) for profile in HITL_PROFILES.values())
    assert HITL_PROFILES["free"].ask_effects == frozenset()
    assert HITL_PROFILES["free"].ask_tools == frozenset()


def test_config_defaults_the_explore_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOM_EXPLORE_REQUIRE_APPROVAL", raising=False)
    monkeypatch.delenv("LOOM_AGENT_DISK_BUDGET_MB", raising=False)
    monkeypatch.delenv("LOOM_AGENT_DOWNLOAD_LIMIT_MB", raising=False)

    config = LoomConfig()

    # Explore asks nothing by default (spec §5.2); the caps are the containment.
    assert config.explore_requires_pipeline_approval is False
    assert config.disk_budget_mb == 2048
    assert config.download_limit_mb == 500
    assert config.to_dict()["disk_budget_mb"] == 2048
    assert config.to_dict()["download_limit_mb"] == 500


def test_env_restores_the_gate_and_tightens_the_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOM_EXPLORE_REQUIRE_APPROVAL", "true")
    monkeypatch.setenv("LOOM_AGENT_DISK_BUDGET_MB", "64")
    monkeypatch.setenv("LOOM_AGENT_DOWNLOAD_LIMIT_MB", "16")

    config = LoomConfig()
    profile = hitl_profile(
        "free",
        require_plan_approval=config.explore_requires_pipeline_approval,
        disk_budget_mb=config.disk_budget_mb,
        download_limit_mb=config.download_limit_mb,
    )

    assert profile.require_plan_approval is True
    assert "run_plan" in profile.ask_tools
    assert profile.disk_budget_mb == 64
    assert profile.download_limit_mb == 16
