"""Notebook kernels are isolated; a clean Restart & Run All is the proof.

Every notebook runs in its own sandbox kernel, so one experiment cannot see
another's variables (and a rerun cannot silently depend on state no cell
declares). run_python keeps its own scratch REPL. `notebook_verify` restarts a
kernel and runs every cell from the top: only that clean run is admissible
evidence for a hypothesis.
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
from loom.provenance.artifacts import ArtifactStore, LocalStore
from loom.server.store import SessionStore


class EchoArgs(ToolArgs):
    text: str


def make_env(
    env_root: Path,
    name: str = "env-test",
    *,
    python: bool = True,
    marker: str | None = None,
) -> Path:
    """A conda-shaped prefix: <env_root>/<name>/bin/python."""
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


def _kernel(
    tmp_path: Path,
    *,
    env_root: Path | None = None,
    corpus: SessionStore | None = None,
    artifacts: ArtifactStore | None = None,
):
    """One run_python tool plus a notebook factory that builds a kernel per notebook."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    policy = SandboxPolicy(read_roots=(tmp_path,), workspace=workspace)
    contexts: list[ExecutionContext] = []

    def factory() -> ExecutionContext:
        context = ExecutionContext(policy)
        contexts.append(context)
        return context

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
        env_root=env_root,
    )
    code.register(registry)
    notebook = NotebookTools(
        workspace=workspace,
        sandbox_factory=factory,
        prepare=code.prepare,
        env_root=env_root,
        corpus=corpus,
        artifacts=artifacts,
        session_id="s1",
    )
    return code, notebook, contexts, calls


def test_a_run_python_variable_is_not_visible_in_a_notebook_cell(tmp_path: Path) -> None:
    """Isolation: the scratch REPL is not the experiment's kernel."""
    code, notebook, _contexts, _calls = _kernel(tmp_path)
    try:
        assert code.run({"code": "scratch_value = 40"}).ok
        notebook.create({"path": "lab.ipynb"})
        notebook.edit({"path": "lab.ipynb", "op": "add", "source": "print(scratch_value + 2)"})

        result = notebook.run_notebook({"path": "lab.ipynb"})
    finally:
        code.close()
        notebook.close()

    assert not result.ok
    assert "not defined" in (result.error or "")


def test_a_notebook_variable_is_not_visible_in_run_python(tmp_path: Path) -> None:
    """Isolation the other way: a notebook cannot pollute the scratch REPL."""
    code, notebook, _contexts, _calls = _kernel(tmp_path)
    try:
        notebook.create({"path": "lab.ipynb"})
        notebook.edit({"path": "lab.ipynb", "op": "add", "source": "notebook_value = 7"})
        assert notebook.run_notebook({"path": "lab.ipynb"}).ok

        result = code.run({"code": "print(notebook_value * 6)"})
    finally:
        code.close()
        notebook.close()

    assert not result.ok
    assert "not defined" in (result.error or "")


def test_two_notebooks_do_not_share_a_namespace(tmp_path: Path) -> None:
    """Two experiments are two kernels: hypothesis 1 cannot mutate hypothesis 2."""
    _code, notebook, _contexts, _calls = _kernel(tmp_path)
    try:
        notebook.create({"path": "one.ipynb"})
        notebook.edit({"path": "one.ipynb", "op": "add", "source": "state = 'from-one'"})
        assert notebook.run_notebook({"path": "one.ipynb"}).ok

        notebook.create({"path": "two.ipynb"})
        notebook.edit({"path": "two.ipynb", "op": "add", "source": "print(state)"})
        result = notebook.run_notebook({"path": "two.ipynb"})
    finally:
        notebook.close()

    assert not result.ok
    assert "not defined" in (result.error or "")


def test_a_cell_calls_a_tool_without_a_prior_run_python(tmp_path: Path) -> None:
    """The bridge bootstrap runs before the first cell of every kernel."""
    code, notebook, _contexts, calls = _kernel(tmp_path)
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
    pytest.importorskip("matplotlib")
    code, notebook, _contexts, _calls = _kernel(tmp_path)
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
    assert from_code.images[0].path != from_notebook.images[0].path


def test_each_kernel_binds_its_own_environment(tmp_path: Path) -> None:
    """Isolation reaches the interpreter: two kernels may run two environments."""
    env_root = tmp_path / "envs"
    make_env(env_root, "env-a", marker="env-a")
    make_env(env_root, "env-b", marker="env-b")
    code, notebook, _contexts, _calls = _kernel(tmp_path, env_root=env_root)
    try:
        assert code.run({"code": "kept = 41", "env": "env-a"}).ok
        notebook.create({"path": "lab.ipynb"})
        notebook.edit({"path": "lab.ipynb", "op": "add", "source": "print('notebook kernel')"})
        result = notebook.run_notebook({"path": "lab.ipynb", "env": "env-b"})
    finally:
        code.close()
        notebook.close()

    assert result.ok, result.error
    assert "notebook kernel" in result.output


def test_closing_run_python_does_not_kill_the_notebook_kernel(tmp_path: Path) -> None:
    code, notebook, _contexts, _calls = _kernel(tmp_path)
    try:
        assert code.run({"code": "kept = 5"}).ok
        code.close()  # must not touch the notebook's kernel
        notebook.create({"path": "lab.ipynb"})
        notebook.edit({"path": "lab.ipynb", "op": "add", "source": "print(42)"})

        result = notebook.run_notebook({"path": "lab.ipynb"})
    finally:
        notebook.close()

    assert result.ok, result.error
    assert "42" in result.output


def test_notebook_verify_restarts_and_runs_all_cells(tmp_path: Path) -> None:
    """Restart & Run All: the counter restarts, and the run is marked clean."""
    _code, notebook, _contexts, _calls = _kernel(tmp_path)
    try:
        notebook.create({"path": "lab.ipynb"})
        notebook.edit(
            {
                "path": "lab.ipynb",
                "op": "add",
                "source": "counter = globals().get('counter', 0) + 1",
            }
        )
        notebook.edit({"path": "lab.ipynb", "op": "add", "source": "print(counter)"})

        first = notebook.verify({"path": "lab.ipynb"})
        second = notebook.verify({"path": "lab.ipynb"})
    finally:
        notebook.close()

    assert first.ok, first.error
    assert second.ok, second.error
    assert first.data["clean_run"] is True
    assert second.data["clean_run"] is True
    assert "1" in first.output and "1" in second.output  # the kernel really restarted


def test_a_clean_run_fails_when_a_cell_depends_on_stale_state(tmp_path: Path) -> None:
    """The proof has teeth: a cell using state from an edited-away cell fails."""
    _code, notebook, _contexts, _calls = _kernel(tmp_path)
    try:
        notebook.create({"path": "lab.ipynb"})
        notebook.edit({"path": "lab.ipynb", "op": "add", "source": "stale = 5"})
        notebook.edit({"path": "lab.ipynb", "op": "add", "source": "print(stale + 1)"})
        assert notebook.run_notebook({"path": "lab.ipynb"}).ok

        # The cell that defined the state is gone; only a clean run notices.
        notebook.edit({"path": "lab.ipynb", "op": "delete", "cell_index": 0})
        result = notebook.verify({"path": "lab.ipynb"})
    finally:
        notebook.close()

    assert not result.ok
    assert "not defined" in (result.error or "")
    assert result.data["clean_run"] is False


def test_a_plain_run_is_not_a_clean_run(tmp_path: Path) -> None:
    """Only Restart & Run All may claim reproducibility."""
    _code, notebook, _contexts, _calls = _kernel(tmp_path)
    try:
        notebook.create({"path": "lab.ipynb"})
        notebook.edit({"path": "lab.ipynb", "op": "add", "source": "print(1)"})
        result = notebook.run_notebook({"path": "lab.ipynb"})
    finally:
        notebook.close()

    assert result.ok
    assert result.data["clean_run"] is False


def test_a_run_with_a_failed_cell_attaches_no_evidence(tmp_path: Path) -> None:
    """A cell that raised is not evidence, even when earlier output exists."""
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("s1", source="interactive")
    _code, notebook, _contexts, _calls = _kernel(
        tmp_path, corpus=store, artifacts=LocalStore(tmp_path / "runs")
    )
    try:
        notebook.create({"path": "failed.ipynb"})
        notebook.edit({"path": "failed.ipynb", "op": "add", "source": "print('partial')\n1/0"})
        failed = notebook.run_notebook({"path": "failed.ipynb"})

        notebook.create({"path": "clean.ipynb"})
        notebook.edit({"path": "clean.ipynb", "op": "add", "source": "print('0.42')"})
        clean = notebook.run_notebook({"path": "clean.ipynb"})
    finally:
        notebook.close()
        store.close()

    assert not failed.ok
    assert failed.data["clean_run"] is False
    # The tool result contract stays: the attachment fields are present and
    # empty, not hidden behind an error.
    assert failed.data["attached"] == []
    assert failed.data["attach_error"] is None
    assert clean.ok
    assert len(clean.data["attached"]) == 2
