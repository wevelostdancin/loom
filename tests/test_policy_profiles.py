"""Autonomy profiles (smart/manual): gates, ladder and pause policy (spec §5)."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.agent.guardrails import DEFAULT_GUARDRAILS
from loom.agent.policy import HITL_PROFILES, HitlProfile, PolicyAction
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolResult, ToolSpec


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


def test_smart_keeps_the_default_ladder() -> None:
    assert HITL_PROFILES["smart"].guardrails == DEFAULT_GUARDRAILS
    assert HITL_PROFILES["manual"].guardrails == DEFAULT_GUARDRAILS


def test_every_profile_is_a_hitl_profile() -> None:
    assert set(HITL_PROFILES) == {"smart", "manual"}
    assert all(isinstance(profile, HitlProfile) for profile in HITL_PROFILES.values())
    assert HITL_PROFILES["smart"].ask_effects == frozenset()
    assert HITL_PROFILES["smart"].ask_tools == frozenset()
