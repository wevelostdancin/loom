"""Structured PTC output, tools.parallel and session grants (frontier audit A3/A5)."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.agent.policy import EffectPolicy
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.execution.ptc_bridge import PTCCallError, ToolBridge


class _EchoArgs(ToolArgs):
    text: str = ""


class _CommandArgs(ToolArgs):
    command: str


def _registry() -> ToolRegistry:
    registry = ToolRegistry()

    def echo(args):
        return ToolResult(ok=True, output=f"echo:{args['text']}", data={"text": args["text"]})

    def boom(args):
        return ToolResult(ok=False, error="boom")

    registry.register(
        ToolSpec(
            name="echo",
            description="echo",
            effect=ToolEffect.COMPUTE,
            args_model=_EchoArgs,
            run=echo,
        )
    )
    registry.register(
        ToolSpec(
            name="boom",
            description="boom",
            effect=ToolEffect.COMPUTE,
            args_model=_EchoArgs,
            run=boom,
        )
    )
    registry.register(
        ToolSpec(
            name="shell",
            description="run",
            effect=ToolEffect.SHELL,
            args_model=_CommandArgs,
            run=lambda args: ToolResult(ok=True, output="ran"),
        )
    )
    return registry


def test_call_result_carries_the_structured_data(tmp_path: Path) -> None:
    bridge = ToolBridge(directory=tmp_path, registry=_registry())

    result = bridge.call_result("echo", {"text": "hi"})

    assert result.output == "echo:hi"
    assert result.data == {"text": "hi"}


def test_reply_includes_data_for_the_sandbox(tmp_path: Path) -> None:
    bridge = ToolBridge(directory=tmp_path, registry=_registry())

    reply = bridge._reply({"id": "1", "tool": "echo", "arguments": {"text": "hi"}})

    assert reply["ok"] is True
    assert reply["data"] == {"text": "hi"}


def test_parallel_keeps_order_and_isolates_failures(tmp_path: Path) -> None:
    bridge = ToolBridge(directory=tmp_path, registry=_registry())

    reply = bridge._reply(
        {
            "id": "2",
            "parallel": [
                {"tool": "echo", "arguments": {"text": "a"}},
                {"tool": "boom", "arguments": {"text": "b"}},
                {"tool": "echo", "arguments": {"text": "c"}},
            ],
        }
    )

    assert reply["ok"] is True
    results = reply["results"]
    assert [item["ok"] for item in results] == [True, False, True]
    assert results[0]["observation"] == "echo:a"
    assert results[2]["observation"] == "echo:c"


def test_a_session_grant_allows_an_ask_tool_inside_ptc(tmp_path: Path) -> None:
    policy = EffectPolicy(
        workspace=tmp_path,
        shell_mode="ask",
        grants=lambda tool, arguments: True,
    )
    bridge = ToolBridge(directory=tmp_path, registry=_registry(), effect_policy=policy)

    assert bridge.call("shell", {"command": "mkdir build"}) == "ran"


def test_an_ungranted_ask_tool_explains_how_to_grant_it(tmp_path: Path) -> None:
    policy = EffectPolicy(workspace=tmp_path, shell_mode="ask")
    bridge = ToolBridge(directory=tmp_path, registry=_registry(), effect_policy=policy)

    with pytest.raises(PTCCallError, match="call shell directly"):
        bridge.call("shell", {"command": "mkdir build"})
