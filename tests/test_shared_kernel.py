"""One kernel per session: run_python and the notebook share a namespace.

The notebook is the durable record of an experiment, but it used to run in its
own sandbox: a dataframe loaded in run_python was invisible to a cell, and a
cell could not call tools.<name>() at all. These tests pin the shared kernel:
variables cross both ways and the PTC bridge is installed before the first
cell, even when run_python never ran.
"""

from __future__ import annotations

from pathlib import Path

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


def _kernel(tmp_path: Path):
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
    )
    code.register(registry)
    notebook = NotebookTools(
        workspace=workspace,
        sandbox_factory=lambda: context,
        prepare=code.prepare,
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
