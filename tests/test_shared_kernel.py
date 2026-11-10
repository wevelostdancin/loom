"""One kernel per session: run_python and the notebook share a namespace.

The notebook is the durable record of an experiment, but it used to run in its
own sandbox: a dataframe loaded in run_python was invisible to a cell, and a
cell could not call tools.<name>() at all. These tests pin the shared kernel:
variables cross both ways and the PTC bridge is installed before the first
cell, even when run_python never ran.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from loom.agent.tools.base import (
    ToolArgs,
    ToolDispatcher,
    ToolEffect,
    ToolRegistry,
    ToolResult,
    ToolSpec,
)
from loom.agent.tools.code import CodeTools
from loom.agent.tools.notebook import NotebookTools
from loom.core.execution import ExecutionContext
from loom.core.sandbox import SandboxPolicy


class EchoArgs(ToolArgs):
    text: str


def make_env(
    env_root: Path,
    name: str = "env-test",
    *,
    python: bool = True,
    marker: str | None = None,
) -> Path:
    """A conda-shaped prefix: <env_root>/<name>/bin/python.

    A real prefix has its own python; a test cannot install one, so the binary
    is a wrapper that hands over to this interpreter and exports marker, which
    is how a test sees which prefix started the one session kernel.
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


def _kernel(tmp_path: Path, *, env_root: Path | None = None):
    """One shared context, one run_python tool and one notebook kernel."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    policy = SandboxPolicy(read_roots=(tmp_path,), workspace=workspace)
    context = ExecutionContext(policy)
    calls: list[str] = []

    def echo(args):
        calls.append(str(args.get("text") or ""))
        return ToolResult(ok=True, output=f"echo:{args.get('text')}")

    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="echo",
            description="Echo a string",
            effect=ToolEffect.READ,
            args_model=EchoArgs,
            run=echo,
        )
    )
    code = CodeTools(
        policy=policy,
        workspace=workspace,
        registry=registry,
        dispatcher=ToolDispatcher(),
        context=context,
        env_root=env_root,
    )
    code.register(registry)
    notebook = NotebookTools(
        workspace=workspace,
        sandbox_factory=lambda: context,
        prepare=code.prepare,
        env_root=env_root,
    )
    return code, notebook, context, calls


def test_a_run_python_variable_is_visible_in_a_notebook_cell(tmp_path: Path) -> None:
    code, notebook, _context, _calls = _kernel(tmp_path)
    try:
        assert code.run({"code": "shared_value = 40"}).ok
        notebook.create({"path": "lab.ipynb"})
        notebook.edit({"path": "lab.ipynb", "op": "add", "source": "print(shared_value + 2)"})

        result = notebook.run_notebook({"path": "lab.ipynb"})
    finally:
        code.close()
        notebook.close()

    assert result.ok, result.error
    assert "42" in result.output


def test_a_notebook_variable_is_visible_in_run_python(tmp_path: Path) -> None:
    code, notebook, _context, _calls = _kernel(tmp_path)
    try:
        notebook.create({"path": "lab.ipynb"})
        notebook.edit({"path": "lab.ipynb", "op": "add", "source": "notebook_value = 7"})
        assert notebook.run_notebook({"path": "lab.ipynb"}).ok

        result = code.run({"code": "print(notebook_value * 6)"})
    finally:
        code.close()
        notebook.close()

    assert result.ok, result.error
    assert "42" in result.output


def test_a_cell_calls_a_tool_without_a_prior_run_python(tmp_path: Path) -> None:
    """The bridge bootstrap runs before the first cell, not on first run_python."""
    code, notebook, _context, calls = _kernel(tmp_path)
    try:
        notebook.create({"path": "lab.ipynb"})
        notebook.edit({"path": "lab.ipynb", "op": "add", "source": "tools.echo(text='from-cell')"})

        result = notebook.run_notebook({"path": "lab.ipynb"})
    finally:
        code.close()
        notebook.close()

    assert result.ok, result.error
    assert calls == ["from-cell"]


def test_a_plot_from_either_tool_is_an_image_in_the_result(tmp_path: Path) -> None:
    """Both tools draw on the one kernel, and both report the figure as a file."""
    pytest.importorskip("matplotlib")
    code, notebook, _context, _calls = _kernel(tmp_path)
    drawing = (
        "import matplotlib\nmatplotlib.use('Agg')\n"
        "import matplotlib.pyplot as plt\nplt.figure()\nplt.plot([1, 2], [1, 4])\nplt.show()"
    )
    try:
        from_code = code.run({"code": drawing})
        notebook.create({"path": "lab.ipynb"})
        notebook.edit({"path": "lab.ipynb", "op": "add", "source": drawing})
        from_notebook = notebook.run_notebook({"path": "lab.ipynb"})
    finally:
        code.close()
        notebook.close()

    for result in (from_code, from_notebook):
        assert result.ok, result.error
        assert len(result.images) == 1
        image = result.images[0]
        assert image.media_type == "image/png"
        assert (tmp_path / "workspace" / image.path).is_file()
        assert (image.width or 0) > 0 and (image.height or 0) > 0
    # Two draws, two frozen files: the second result never overwrote the first.
    assert from_code.images[0].path != from_notebook.images[0].path


def test_env_belongs_to_the_one_kernel_both_tools_share(tmp_path: Path) -> None:
    """The kernel is the session's: run_python picks the env, the notebook inherits it.

    A second, different env is refused from the notebook too — restarting there
    would silently drop the variables run_python defined.
    """
    env_root = tmp_path / "envs"
    make_env(env_root, "env-a", marker="env-a")
    make_env(env_root, "env-b", marker="env-b")
    code, notebook, _context, _calls = _kernel(tmp_path, env_root=env_root)
    try:
        assert code.run({"code": "kept = 41", "env": "env-a"}).ok
        notebook.create({"path": "lab.ipynb"})
        notebook.edit({"path": "lab.ipynb", "op": "add", "source": "print(kept + 1)"})
        refused = notebook.run_notebook({"path": "lab.ipynb", "env": "env-b"})
        inherited = notebook.run_notebook({"path": "lab.ipynb"})
    finally:
        code.close()
        notebook.close()

    assert not refused.ok
    assert refused.error_code == "environment_kernel_conflict"
    assert inherited.ok, inherited.error
    assert "42" in inherited.output


def test_closing_run_python_does_not_kill_the_session_kernel(tmp_path: Path) -> None:
    """A shared context belongs to the session, not to one tool."""
    code, notebook, context, _calls = _kernel(tmp_path)
    try:
        assert code.run({"code": "kept = 5"}).ok
        code.close()  # must not close the shared context
        notebook.create({"path": "lab.ipynb"})
        notebook.edit({"path": "lab.ipynb", "op": "add", "source": "print(kept + 37)"})

        result = notebook.run_notebook({"path": "lab.ipynb"})
    finally:
        notebook.close()
        context.close()

    assert result.ok, result.error
    assert "42" in result.output
