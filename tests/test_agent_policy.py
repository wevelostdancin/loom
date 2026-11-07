"""Effect policy: floors, deny/allow globs and approval gates."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.agent.budget import Budget
from loom.agent.loop import ModelDecision, run_loop
from loom.agent.policy import ApprovalRequired, EffectPolicy, PolicyAction
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec


class _Args(ToolArgs):
    path: str = "."
    command: str = ""


def _spec(effect: ToolEffect, name: str = "tool") -> ToolSpec:
    return ToolSpec(
        name=name,
        description="test",
        effect=effect,
        args_model=_Args,
        run=lambda args: ToolResult(ok=True, output="ran"),
    )


def test_reads_and_compute_are_allowed(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path)

    for effect in (ToolEffect.READ, ToolEffect.COMPUTE):
        decision = policy.check(_spec(effect), {})
        assert decision.action is PolicyAction.ALLOW


def test_a_write_inside_the_workspace_is_allowed_by_default(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path)

    decision = policy.check(_spec(ToolEffect.WRITE), {"path": "notes/report.md"})

    assert decision.action is PolicyAction.ALLOW
    assert "workspace" in decision.provenance


def test_an_absolute_or_escaping_write_is_a_hardline_deny(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path)

    for path in ("/etc/passwd", "../outside.txt"):
        decision = policy.check(_spec(ToolEffect.WRITE), {"path": path})
        assert decision.action is PolicyAction.DENY
        assert decision.risk == "high"


def test_a_deny_glob_wins_over_an_allow_glob(tmp_path: Path) -> None:
    policy = EffectPolicy(
        workspace=tmp_path,
        deny_globs=("*.env",),
        allow_globs=("*.env", "notes/*"),
        ask_effects=frozenset(),
    )

    denied = policy.check(_spec(ToolEffect.WRITE), {"path": "prod.env"})
    allowed = policy.check(_spec(ToolEffect.WRITE), {"path": "notes/report.md"})

    assert denied.action is PolicyAction.DENY
    assert "deny list" in denied.findings[0]
    assert allowed.action is PolicyAction.ALLOW


def test_a_database_search_is_free_but_a_download_asks(tmp_path: Path) -> None:
    from loom.agent.tools.network import NetworkTools

    registry = ToolRegistry()
    NetworkTools(workspace=tmp_path).register(registry)
    policy = EffectPolicy(workspace=tmp_path)

    search = policy.check(registry.get("ncbi"), {"action": "search", "term": "CRISPR"})
    download = policy.check(
        registry.get("download"),
        {"source": "uniprot", "identifier": "P38398", "path": "brca1.fa"},
    )

    assert search.action is PolicyAction.ALLOW
    assert download.action is PolicyAction.ASK
    assert "network" in download.findings[0]


def test_a_deny_glob_refuses_a_path_on_any_effect(tmp_path: Path) -> None:
    from loom.agent.tools.network import NetworkTools

    registry = ToolRegistry()
    NetworkTools(workspace=tmp_path).register(registry)
    policy = EffectPolicy(workspace=tmp_path, deny_globs=("*.fa",))

    download = policy.check(
        registry.get("download"),
        {"source": "uniprot", "identifier": "P38398", "path": "brca1.fa"},
    )
    read = policy.check(_spec(ToolEffect.READ), {"path": "brca1.fa"})

    assert download.action is PolicyAction.DENY
    assert "deny list" in download.findings[0]
    assert read.action is PolicyAction.DENY


def test_a_write_can_be_configured_to_ask(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path, ask_effects=frozenset({ToolEffect.WRITE}))

    decision = policy.check(_spec(ToolEffect.WRITE), {"path": "report.md"})

    assert decision.action is PolicyAction.ASK
    assert decision.risk == "medium"


def test_a_hardline_shell_command_is_denied_even_when_shell_asks(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path)

    decision = policy.check(_spec(ToolEffect.SHELL), {"command": "rm -rf /"})

    assert decision.action is PolicyAction.DENY
    assert "hardline" in decision.provenance


def test_the_hardline_floor_denies_every_form_of_wiping_root(tmp_path: Path) -> None:
    commands = (
        "rm -rf /",
        "rm -rf /*",
        "rm -r -f /",
        "rm -f -r /",
        "rm -fr /",
        "rm --recursive --force /",
        "rm --force --recursive /",
        "rm -r --force /",
        "find / -delete",
        "find / -exec rm -rf {} +",
        # Trailing arguments and compound commands must not hide the wipe.
        "rm -rf /; echo x",
        "rm -rf /* && true",
        "rm -rf / --no-preserve-root",
    )

    for shell_mode in ("off", "ask", "on"):
        policy = EffectPolicy(workspace=tmp_path, shell_mode=shell_mode)
        for command in commands:
            decision = policy.check(_spec(ToolEffect.SHELL), {"command": command})
            assert decision.action is PolicyAction.DENY, (shell_mode, command)
            assert "hardline" in decision.provenance, (shell_mode, command)


def test_a_local_recursive_rm_is_not_hardline(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path, shell_mode="on")

    for command in ("rm -rf ./build", "rm -rf /dev/shm/tmp", "rm -rf dir/ sub"):
        decision = policy.check(_spec(ToolEffect.SHELL), {"command": command})
        assert decision.action is PolicyAction.ALLOW, command
        assert "hardline" not in decision.provenance, command


def test_an_ordinary_shell_command_asks(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path)

    decision = policy.check(_spec(ToolEffect.SHELL), {"command": "ls -la"})

    assert decision.action is PolicyAction.ASK
    assert decision.risk == "high"


def test_the_loop_denies_without_running_the_tool(tmp_path: Path) -> None:
    ran: list[bool] = []
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="write_file",
            description="write",
            effect=ToolEffect.WRITE,
            args_model=_Args,
            run=lambda args: ran.append(True) or ToolResult(ok=True, output="wrote"),
        )
    )
    decisions = iter(
        [
            ModelDecision(
                thought="write",
                tool="write_file",
                arguments={"path": "/etc/passwd"},
                tool_call_id="call_1",
            ),
            ModelDecision(thought="done", final="finished"),
        ]
    )
    journal: list[dict] = []

    run = run_loop(
        decide=lambda observations: next(decisions),
        registry=registry,
        budget=Budget(max_steps=5),
        journal=journal.append,
        policy=EffectPolicy(workspace=tmp_path),
        on_message=lambda group: None,
    )

    assert run.stop.value == "final"
    assert ran == []
    denied = next(row for row in journal if row.get("error_code") == "effect_denied")
    assert "denied by policy" in denied["observation"]


def test_the_loop_raises_approval_required_for_an_ask(tmp_path: Path) -> None:
    ran: list[bool] = []
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="write_file",
            description="write",
            effect=ToolEffect.WRITE,
            args_model=_Args,
            run=lambda args: ran.append(True) or ToolResult(ok=True, output="wrote"),
        )
    )
    decision = ModelDecision(
        thought="write",
        tool="write_file",
        arguments={"path": "report.md"},
        tool_call_id="call_1",
    )
    seen: list[dict] = []

    def approve(decided, verdict):
        seen.append({"tool": decided.tool, "risk": verdict.risk})
        return {"call_id": decided.tool_call_id, "tool": decided.tool}

    with pytest.raises(ApprovalRequired) as raised:
        run_loop(
            decide=lambda observations: decision,
            registry=registry,
            budget=Budget(max_steps=5),
            policy=EffectPolicy(workspace=tmp_path, ask_effects=frozenset({ToolEffect.WRITE})),
            on_approval=approve,
        )

    assert raised.value.payload["tool"] == "write_file"
    assert seen == [{"tool": "write_file", "risk": "medium"}]
    assert ran == []
