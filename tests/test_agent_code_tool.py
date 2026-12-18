"""The sandboxed Python tool: execution, persistence and the workspace boundary."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from loom.agent.policy import EffectPolicy
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.agent.tools.code import CodeTools
from loom.core.sandbox import SandboxPolicy


def make_tools(tmp_path: Path, *, env_root: Path | None = None) -> CodeTools:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    tools = CodeTools(
        policy=SandboxPolicy(read_roots=(tmp_path,), workspace=workspace),
        workspace=workspace,
        env_root=env_root,
    )
    registry = ToolRegistry()
    tools.register(registry)
    assert registry.get("run_python").effect.value == "compute"
    return tools


def make_env(
    env_root: Path,
    name: str = "env-test",
    *,
    python: bool = True,
    marker: str | None = None,
) -> Path:
    """A conda-shaped prefix: <env_root>/<name>/bin/python.

    A real prefix has its own python; a test cannot install one, so the binary
    is a wrapper that hands over to this interpreter. marker is exported by
    that wrapper: it is how a kernel test tells two prefixes apart when both
    end up in the same interpreter.
    """
    env_dir = env_root / name
    (env_dir / "bin").mkdir(parents=True)
    if python:
        binary = env_dir / "bin" / "python"
        if marker is None:
            binary.symlink_to(sys.executable)
        else:
            binary.write_text(
                f'#!/bin/sh\nLOOM_TEST_KERNEL_ENV={marker} exec {sys.executable} "$@"\n',
                encoding="utf-8",
            )
            binary.chmod(0o755)
    return env_dir


pytestmark = pytest.mark.slow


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


def test_a_plot_comes_back_as_an_image(tmp_path: Path) -> None:
    """The model sees the figure, not just the sentence "1 plot(s)".

    run_python saved the PNG and reported a count; an agent cannot look at a
    count. The result carries the file it may be shown, and the artifact path
    still points at the same bytes.
    """
    pytest.importorskip("matplotlib")
    tools = make_tools(tmp_path)
    code = (
        "import matplotlib\nmatplotlib.use('Agg')\n"
        "import matplotlib.pyplot as plt\n"
        "plt.figure()\nplt.plot([1, 2], [1, 4])\nplt.show()\n"
    )
    try:
        result = tools.run({"code": code})
    finally:
        tools.close()

    assert result.ok, result.error
    assert len(result.images) == 1
    image = result.images[0]
    assert image.media_type == "image/png"
    assert not Path(image.path).is_absolute()
    written = tmp_path / "workspace" / image.path
    assert written.is_file()
    assert written.read_bytes().startswith(b"\x89PNG")
    assert (image.width or 0) > 0 and (image.height or 0) > 0
    assert result.artifacts == (image.path,)
    assert "1 plot(s)" in result.summary


def test_a_run_without_plots_has_no_images(tmp_path: Path) -> None:
    """Backward compatibility: images is empty unless a figure was drawn."""
    tools = make_tools(tmp_path)
    try:
        result = tools.run({"code": "print('no figure here')"})
    finally:
        tools.close()
    assert result.ok
    assert result.images == ()


# -- env=<name>: the kernel runs on an ensure_environment prefix ------------


def test_env_runs_the_kernel_on_the_environment_python(tmp_path: Path) -> None:
    env_root = tmp_path / "envs"
    env_dir = make_env(env_root, marker="env-test")
    tools = make_tools(tmp_path, env_root=env_root)
    try:
        result = tools.run(
            {
                "code": "import os\nprint(os.environ.get('LOOM_TEST_KERNEL_ENV'))",
                "env": "env-test",
            }
        )
        bound = tools.execution_context().interpreter
    finally:
        tools.close()

    assert result.ok, result.error
    # The kernel was started on the prefix's python, and that process is the
    # one that answered (the marker comes from its wrapper).
    assert bound == (env_dir / "bin" / "python").resolve()
    assert "env-test" in result.output


def test_an_environment_without_python_is_refused(tmp_path: Path) -> None:
    """No silent fallback to the base interpreter: the packages would be gone."""
    env_root = tmp_path / "envs"
    make_env(env_root, "env-empty", python=False)
    tools = make_tools(tmp_path, env_root=env_root)
    try:
        result = tools.run({"code": "print(1)", "env": "env-empty"})
    finally:
        tools.close()

    assert not result.ok
    assert result.error_code == "environment_has_no_python"
    assert "no python" in (result.error or "")


def test_an_unknown_environment_is_refused(tmp_path: Path) -> None:
    env_root = tmp_path / "envs"
    env_root.mkdir()
    tools = make_tools(tmp_path, env_root=env_root)
    try:
        result = tools.run({"code": "print(1)", "env": "env-nope"})
    finally:
        tools.close()

    assert not result.ok
    assert result.error_code == "environment_not_found"
    assert "env-nope" in (result.error or "")


def test_env_without_an_environment_root_says_so(tmp_path: Path) -> None:
    tools = make_tools(tmp_path)
    try:
        result = tools.run({"code": "print(1)", "env": "env-test"})
    finally:
        tools.close()

    assert not result.ok
    assert "no environment root" in (result.error or "")


def test_a_second_environment_never_restarts_the_kernel(tmp_path: Path) -> None:
    """One kernel per session: switching env would drop every variable.

    The refusal names the kernel that is up, and the namespace it protects is
    still there afterwards — that is the whole point of refusing.
    """
    env_root = tmp_path / "envs"
    make_env(env_root, "env-a", marker="env-a")
    make_env(env_root, "env-b", marker="env-b")
    tools = make_tools(tmp_path, env_root=env_root)
    try:
        assert tools.run({"code": "kept = 41", "env": "env-a"}).ok
        refused = tools.run({"code": "print(1)", "env": "env-b"})
        kept = tools.run({"code": "print(kept + 1)"})
    finally:
        tools.close()

    assert not refused.ok
    assert refused.error_code == "environment_kernel_conflict"
    assert "env-a" in (refused.error or "")
    assert kept.ok, kept.error
    assert "42" in kept.output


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


def test_two_code_tools_in_one_workspace_keep_their_own_channel(tmp_path: Path) -> None:
    """Two kernels side by side must not share the PTC request/reply FIFOs.

    The channel used to be workspace/.loom-ptc for every CodeTools, so a second
    kernel wrote into the first one's files and closing one tool deleted the
    other's channel.
    """
    first = make_ptc_tools(tmp_path)
    second = make_ptc_tools(tmp_path)
    workspace = tmp_path / "workspace"
    try:
        a = first.run({"code": "print(tools.echo(text='a'))"})
        b = second.run({"code": "print(tools.echo(text='b'))"})
        channels = [path for path in (workspace / ".loom-ptc").iterdir() if path.is_dir()]
        assert len(channels) == 2, "each CodeTools owns a channel directory"
        first.close()  # removes only its own channel
        after = second.run({"code": "print(tools.echo(text='c'))"})
    finally:
        second.close()

    assert a.ok and "echo:a" in a.output
    assert b.ok and "echo:b" in b.output
    assert after.ok, after.error
    assert "echo:c" in after.output
    assert not any((workspace / ".loom-ptc").glob("*")), "a closed tool leaves no channel"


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
