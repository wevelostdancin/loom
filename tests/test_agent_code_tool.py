"""The sandboxed Python tool: execution, persistence and the workspace boundary."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from loom.agent.policy import EffectPolicy
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.agent.tools.code import CodeTools
from loom.core.sandbox import SandboxPolicy


def make_tools(tmp_path: Path) -> CodeTools:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    tools = CodeTools(
        policy=SandboxPolicy(read_roots=(tmp_path,), workspace=workspace),
        workspace=workspace,
    )
    registry = ToolRegistry()
    tools.register(registry)
    assert registry.get("run_python").effect.value == "compute"
    return tools


def test_run_python_returns_stdout(tmp_path: Path) -> None:
    tools = make_tools(tmp_path)
    try:
        result = tools.run({"code": "print(2 + 2)"})
    finally:
        tools.close()
    assert result.ok
    assert "4" in result.output


def test_variables_persist_between_calls(tmp_path: Path) -> None:
    tools = make_tools(tmp_path)
    try:
        assert tools.run({"code": "x = 41"}).ok
        result = tools.run({"code": "print(x + 1)"})
    finally:
        tools.close()
    assert result.ok and "42" in result.output


def test_writes_are_confined_to_the_workspace(tmp_path: Path) -> None:
    tools = make_tools(tmp_path)
    try:
        inside = tools.run({"code": "open('note.txt', 'w').write('ok')"})
        outside = tools.run({"code": f"open({str(tmp_path / 'escape.txt')!r}, 'w').write('no')"})
    finally:
        tools.close()
    assert inside.ok
    assert (tmp_path / "workspace" / "note.txt").read_text() == "ok"
    assert not outside.ok
    assert not (tmp_path / "escape.txt").exists()


def test_two_calls_never_overwrite_each_others_plots(tmp_path: Path) -> None:
    """I5: plot-{index} must not reset per call — a ToolResult reference is frozen."""
    pytest.importorskip("matplotlib")
    tools = make_tools(tmp_path)
    code = (
        "import matplotlib\nmatplotlib.use('Agg')\n"
        "import matplotlib.pyplot as plt\n"
        "plt.figure()\nplt.plot({data})\nplt.show()\n"
    )
    try:
        first = tools.run({"code": code.format(data="[1, 2], [1, 4]")})
        second = tools.run({"code": code.format(data="[1, 2, 3], [1, 4, 9]")})
    finally:
        tools.close()
    assert first.ok and second.ok
    assert first.artifacts and second.artifacts
    assert set(first.artifacts).isdisjoint(second.artifacts)
    for name in first.artifacts + second.artifacts:
        assert (tmp_path / "workspace" / name).exists(), name


def test_empty_code_is_rejected(tmp_path: Path) -> None:
    tools = make_tools(tmp_path)
    try:
        result = tools.run({"code": "   "})
    finally:
        tools.close()
    assert not result.ok and "required" in (result.error or "")


# -- programmatic tool calling: tools.* from inside the sandbox ----------------


class _EchoArgs(ToolArgs):
    text: str = ""


class _WriteArgs(ToolArgs):
    path: str


def make_ptc_tools(
    tmp_path: Path,
    *,
    effect_policy: EffectPolicy | None = None,
    on_tool_call: Callable[..., None] | None = None,
) -> CodeTools:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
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
            args_model=_WriteArgs,
            run=lambda args: ToolResult(ok=True, output="written"),
        )
    )
    return CodeTools(
        policy=SandboxPolicy(read_roots=(tmp_path,), workspace=workspace),
        workspace=workspace,
        registry=registry,
        effect_policy=effect_policy,
        on_tool_call=on_tool_call,
    )


def test_sandbox_code_calls_a_registered_tool(tmp_path: Path) -> None:
    tools = make_ptc_tools(tmp_path)
    try:
        seeded = tools.run({"code": "x = 40"})
        result = tools.run({"code": "print(tools.echo(text=str(x + 2)))"})
    finally:
        tools.close()
    assert seeded.ok and result.ok
    assert "echo:42" in result.output


def test_sandbox_tool_call_denied_by_policy(tmp_path: Path) -> None:
    tools = make_ptc_tools(tmp_path, effect_policy=EffectPolicy(workspace=tmp_path / "workspace"))
    code = (
        "try:\n"
        "    tools.write(path='/etc/passwd')\n"
        "except ToolCallError as exc:\n"
        "    print('DENIED:', exc)\n"
    )
    try:
        result = tools.run({"code": code})
    finally:
        tools.close()
    assert result.ok
    assert "DENIED: write: denied by policy" in result.output


def test_sandbox_tool_call_budget_exceeded(tmp_path: Path) -> None:
    tools = make_ptc_tools(tmp_path)
    code = (
        "count = 0\n"
        "for _ in range(60):\n"
        "    try:\n"
        "        tools.echo(text='x')\n"
        "        count += 1\n"
        "    except ToolCallError as exc:\n"
        "        print('LIMIT after', count, ':', exc)\n"
        "        break\n"
    )
    try:
        result = tools.run({"code": code})
    finally:
        tools.close()
    assert result.ok
    assert "LIMIT after 50" in result.output
    assert "budget" in result.output


def test_sandbox_tool_calls_reach_the_journal_callback(tmp_path: Path) -> None:
    events: list[Any] = []
    tools = make_ptc_tools(tmp_path, on_tool_call=lambda *args: events.append(args))
    try:
        result = tools.run({"code": "tools.echo(text='hi')"})
    finally:
        tools.close()
    assert result.ok
    assert events == [("echo", {"text": "hi"}, "echo:hi", True)]


def test_sandbox_timeout_still_kills_the_worker(tmp_path: Path) -> None:
    tools = make_ptc_tools(tmp_path)
    try:
        slow = tools.run({"code": "while True:\n    pass", "timeout_s": 5})
        after = tools.run({"code": "print('alive', tools.echo(text=str(1 + 1)))"})
    finally:
        tools.close()
    assert not slow.ok and "timed out" in (slow.error or "")
    # A restarted worker re-connects the tool bridge on its first call.
    assert after.ok and "alive echo:2" in after.output
