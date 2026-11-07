"""PTC bridge: tools.* calls made from sandbox code are dispatched on the host.

Host-side unit tests: name and kwargs validation through the args model, the
effect policy (deny raises, ask raises), the per-run call budget and the
on_tool_call sub-step callback. The FIFO transport itself is covered end to end
through the real sandbox in test_agent_code_tool.py.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from loom.agent.policy import EffectPolicy
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.execution.ptc_bridge import PTCCallError, ToolBridge


class _EchoArgs(ToolArgs):
    text: str = ""


class _PathArgs(ToolArgs):
    path: str


class _CommandArgs(ToolArgs):
    command: str


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="echo",
            description="echo text",
            effect=ToolEffect.COMPUTE,
            args_model=_EchoArgs,
            run=lambda args: ToolResult(ok=True, output=f"echo:{args['text']}"),
        )
    )
    registry.register(
        ToolSpec(
            name="write",
            description="write a file",
            effect=ToolEffect.WRITE,
            args_model=_PathArgs,
            run=lambda args: ToolResult(ok=True, output="written"),
        )
    )
    registry.register(
        ToolSpec(
            name="shell",
            description="run a command",
            effect=ToolEffect.SHELL,
            args_model=_CommandArgs,
            run=lambda args: ToolResult(ok=True, output="ran"),
        )
    )
    return registry


def _bridge(tmp_path: Path, **kwargs: Any) -> ToolBridge:
    return ToolBridge(directory=tmp_path, registry=_registry(), **kwargs)


def test_call_returns_the_observation(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path)

    assert bridge.call("echo", {"text": "hi"}) == "echo:hi"


def test_unknown_tool_is_refused(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path)

    with pytest.raises(PTCCallError, match="unknown tool"):
        bridge.call("nope", {})


def test_arguments_are_validated_by_the_args_model(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path)

    with pytest.raises(PTCCallError, match="invalid arguments"):
        bridge.call("echo", {"text": 5})


def test_policy_deny_raises_with_the_deny_text(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path, effect_policy=EffectPolicy(workspace=tmp_path))

    with pytest.raises(PTCCallError, match="denied by policy"):
        bridge.call("write", {"path": "/etc/passwd"})


def test_policy_ask_raises_requires_approval(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path, effect_policy=EffectPolicy(workspace=tmp_path))

    with pytest.raises(PTCCallError, match="requires approval"):
        bridge.call("shell", {"command": "mkdir build"})


def test_call_budget_bounds_one_run(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path, max_calls=2)

    assert bridge.call("echo", {"text": "1"}) == "echo:1"
    assert bridge.call("echo", {"text": "2"}) == "echo:2"
    with pytest.raises(PTCCallError, match="budget"):
        bridge.call("echo", {"text": "3"})
    bridge.begin_run()

    assert bridge.call("echo", {"text": "4"}) == "echo:4"


def test_on_tool_call_reports_the_true_outcome(tmp_path: Path) -> None:
    """I2: the callback must carry ok, not leave the journal to guess."""
    events: list[tuple[str, bool]] = []
    bridge = _bridge(
        tmp_path,
        effect_policy=EffectPolicy(workspace=tmp_path),
        on_tool_call=lambda tool, arguments, observation, ok: events.append((tool, ok)),
    )

    bridge.call("echo", {"text": "hi"})
    with pytest.raises(PTCCallError):
        bridge.call("write", {"path": "/etc/passwd"})

    assert events == [("echo", True), ("write", False)]


def test_on_tool_call_observes_every_call(tmp_path: Path) -> None:
    events: list[tuple[str, dict[str, Any], str, bool]] = []
    bridge = _bridge(
        tmp_path,
        effect_policy=EffectPolicy(workspace=tmp_path),
        on_tool_call=lambda tool, arguments, observation, ok: events.append(
            (tool, dict(arguments), observation, ok)
        ),
    )

    bridge.call("echo", {"text": "hi"})
    with pytest.raises(PTCCallError):
        bridge.call("write", {"path": "/etc/passwd"})

    assert events == [
        ("echo", {"text": "hi"}, "echo:hi", True),
        (
            "write",
            {"path": "/etc/passwd"},
            "write: denied by policy: path escapes the workspace: /etc/passwd",
            False,
        ),
    ]
