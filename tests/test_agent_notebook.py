"""Jupyter notebooks as the experiment journal (spec §7.1).

A notebook is the durable record of one experiment: the code that ran, what it
printed and the figures it drew, in the standard ``.ipynb`` a human opens in
JupyterLab. Execution goes through the Loom sandbox, so a notebook never gains
a kernel process, a network or a writable path outside the session workspace.
"""

from __future__ import annotations

import hashlib
import sys
import time
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any, cast

import nbformat
import pytest

from loom.agent.budget import Budget
from loom.agent.output import apply_output_budget
from loom.agent.tools.base import ToolRegistry
from loom.agent.tools.notebook import MAX_READ_CHARS, NotebookTools
from loom.core.execution import ExecutionContext
from loom.core.sandbox import SandboxPolicy, SandboxResponse
from loom.corpus.store import SqliteCorpusStore
from loom.provenance.artifacts import LocalStore
from loom.server.store import SessionStore


@pytest.fixture()
def store(tmp_path: Path) -> Generator[SessionStore, None, None]:
    session_store = SessionStore(str(tmp_path / "loom.db"))
    session_store.create_session("s1", source="interactive")
    yield session_store
    session_store.close()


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
    is how a kernel test sees which prefix started the kernel.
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


def make_tools(
    tmp_path: Path,
    *,
    store: SessionStore | None = None,
    timeout_s: float = 60,
    factory: Callable[[], ExecutionContext] | None = None,
    env_root: Path | None = None,
) -> NotebookTools:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)

    def default_factory() -> ExecutionContext:
        return ExecutionContext(SandboxPolicy(read_roots=(tmp_path,), workspace=workspace))

    registry = ToolRegistry()
    tools = NotebookTools(
        registry,
        workspace=workspace,
        sandbox_factory=factory or default_factory,
        artifacts=LocalStore(tmp_path / "runs"),
        corpus=store,
        session_id="s1",
        budget=Budget(max_wall_minutes=10),
        timeout_s=timeout_s,
        env_root=env_root,
    )
    assert {name: registry.get(name).effect.value for name in registry.all()} == {
        "notebook_create": "compute",
        "notebook_read": "compute",
        "notebook_edit": "compute",
        "notebook_run": "compute",
        "notebook_verify": "compute",
    }
    return tools


def notebook_path(tmp_path: Path) -> Path:
    return tmp_path / "workspace" / "lab.ipynb"


def test_create_and_read_notebook_is_valid_ipynb(tmp_path: Path, store: SessionStore) -> None:
    tools = make_tools(tmp_path, store=store)

    created = tools.create({"path": "lab.ipynb", "title": "Drought experiment"})

    assert created.ok, created.error
    # nbformat.read parses the file or raises: this is the JupyterLab contract.
    nb = nbformat.read(notebook_path(tmp_path), as_version=4)
    nbformat.validate(nb)
    assert nb.nbformat == 4
    assert nb.cells[0].cell_type == "markdown"
    assert "Drought experiment" in nb.cells[0].source
    assert nb.metadata["kernelspec"]["name"] == "python3"

    read = tools.read({"path": "lab.ipynb"})
    assert read.ok, read.error
    assert "Drought experiment" in read.output
    assert "markdown" in read.output

    one_cell = tools.read({"path": "lab.ipynb", "cell": 0})
    assert one_cell.ok, one_cell.error
    assert "[0] markdown" in one_cell.output
    assert not tools.read({"path": "lab.ipynb", "cell": 5}).ok


def test_edit_cell_operations(tmp_path: Path, store: SessionStore) -> None:
    tools = make_tools(tmp_path, store=store)
    tools.create({"path": "lab.ipynb"})

    added = tools.edit(
        {"path": "lab.ipynb", "op": "add", "source": "print('hello')", "cell_type": "code"}
    )
    assert added.ok, added.error
    assert tools.edit({"path": "lab.ipynb", "op": "add", "cell_index": 0, "source": "# intro"}).ok
    replaced = tools.edit(
        {"path": "lab.ipynb", "op": "replace", "cell_index": 1, "source": "print('bye')"}
    )
    assert replaced.ok, replaced.error
    deleted = tools.edit({"path": "lab.ipynb", "op": "delete", "cell_index": 0})
    assert deleted.ok, deleted.error

    nb = nbformat.read(notebook_path(tmp_path), as_version=4)
    assert [cell.source for cell in nb.cells] == ["print('bye')"]

    # An edit that cannot be placed is a result, never a traceback.
    assert not tools.edit({"path": "lab.ipynb", "op": "replace"}).ok
    assert not tools.edit({"path": "lab.ipynb", "op": "delete", "cell_index": 9}).ok
    assert not tools.edit({"path": "missing.ipynb", "op": "add", "source": "x"}).ok


def test_paths_never_escape_the_workspace(tmp_path: Path, store: SessionStore) -> None:
    tools = make_tools(tmp_path, store=store)

    escape = tools.create({"path": "../escape.ipynb"})
    absolute = tools.create({"path": str(tmp_path / "absolute.ipynb")})

    assert not escape.ok
    assert not absolute.ok
    assert not (tmp_path / "escape.ipynb").exists()
    assert not (tmp_path / "absolute.ipynb").exists()


def test_run_executes_cells_and_stores_outputs(tmp_path: Path, store: SessionStore) -> None:
    artifacts = LocalStore(tmp_path / "runs")
    tools = make_tools(tmp_path, store=store)
    tools.create({"path": "lab.ipynb"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "print('value', 2 + 2)"})

    result = tools.run_notebook({"path": "lab.ipynb"})

    assert result.ok, result.error
    assert result.run_id
    assert result.artifacts
    assert "value 4" in result.output
    # Backward compatibility: a run that drew nothing has no images.
    assert result.images == ()

    nb = nbformat.read(notebook_path(tmp_path), as_version=4)
    outputs = nb.cells[0].outputs
    assert any(output.output_type == "stream" and "value 4" in output.text for output in outputs)
    assert nb.cells[0].execution_count == 1
    # print() returns None: a None value is never an execute_result (as in Jupyter).
    assert all(output.output_type != "execute_result" for output in outputs)

    # The executed notebook is the artifact: the same bytes a human opens.
    stored = artifacts.read_bytes(result.artifacts[0])
    assert b"value 4" in stored
    assert hashlib.sha256(stored).hexdigest() == result.data["sha256"]


def test_run_timeout_kills_process_group(tmp_path: Path, store: SessionStore) -> None:
    contexts: list[ExecutionContext] = []
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)

    def factory() -> ExecutionContext:
        context = ExecutionContext(SandboxPolicy(read_roots=(tmp_path,), workspace=workspace))
        contexts.append(context)
        return context

    tools = make_tools(tmp_path, store=store, timeout_s=1, factory=factory)
    tools.create({"path": "lab.ipynb"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "import time\ntime.sleep(30)"})

    result = tools.run_notebook({"path": "lab.ipynb"})

    assert not result.ok
    assert "timed out" in (result.error or "").lower()
    # The sandbox worker was killed, not left spinning: the context is
    # poisoned so the next execution starts a fresh worker.
    assert contexts and contexts[0].poisoned

    nb = nbformat.read(notebook_path(tmp_path), as_version=4)
    assert any(output.output_type == "error" for output in nb.cells[0].outputs)


def test_run_attaches_algorithm_and_experiment_note(tmp_path: Path, store: SessionStore) -> None:
    tools = make_tools(tmp_path, store=store)
    tools.create({"path": "lab.ipynb"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "print('corr', 0.42)"})

    result = tools.run_notebook({"path": "lab.ipynb"})

    assert result.ok, result.error
    corpus = SqliteCorpusStore(store)
    entities = corpus.by_session("s1")
    kinds = [entity.kind for entity in entities]
    assert "algorithm" in kinds
    assert "experiment_note" in kinds

    algorithm = next(entity for entity in entities if entity.kind == "algorithm")
    assert algorithm.payload["artifact_path"] == result.artifacts[0]
    assert algorithm.payload["sha256"] == result.data["sha256"]
    assert algorithm.payload["session_id"] == "s1"

    note = next(entity for entity in entities if entity.kind == "experiment_note")
    assert note.payload["run_id"] == result.run_id
    assert note.payload["artifact_path"] == result.artifacts[0]


def test_run_single_cell_keeps_the_namespace(tmp_path: Path, store: SessionStore) -> None:
    tools = make_tools(tmp_path, store=store)
    tools.create({"path": "lab.ipynb"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "value = 40"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "print(value + 2)"})

    assert tools.run_notebook({"path": "lab.ipynb", "cell_index": 0}).ok
    second = tools.run_notebook({"path": "lab.ipynb", "cell_index": 1})

    assert second.ok, second.error
    assert "42" in second.output
    nb = nbformat.read(notebook_path(tmp_path), as_version=4)
    assert nb.cells[0].outputs == []
    assert any(
        output.output_type == "stream" and "42" in output.text for output in nb.cells[1].outputs
    )


def test_run_saves_figures_as_display_data(tmp_path: Path, store: SessionStore) -> None:
    pytest.importorskip("matplotlib")
    tools = make_tools(tmp_path, store=store)
    tools.create({"path": "lab.ipynb"})
    tools.edit(
        {
            "path": "lab.ipynb",
            "op": "add",
            "source": (
                "import matplotlib\nmatplotlib.use('Agg')\n"
                "import matplotlib.pyplot as plt\n"
                "plt.plot([1, 2], [1, 4])\nplt.show()"
            ),
        }
    )

    result = tools.run_notebook({"path": "lab.ipynb"})

    assert result.ok, result.error
    nb = nbformat.read(notebook_path(tmp_path), as_version=4)
    images = [
        output
        for output in nb.cells[0].outputs
        if output.output_type == "display_data" and "image/png" in output.data
    ]
    assert images
    read = tools.read({"path": "lab.ipynb"})
    assert "image/png" in read.output

    # The record keeps the figure inline; the model needs a file it can look
    # at, so the same run reports the saved image next to the notebook.
    assert len(result.images) == 1
    image = result.images[0]
    assert image.media_type == "image/png"
    assert not Path(image.path).is_absolute()
    written = tmp_path / "workspace" / image.path
    assert written.is_file()
    assert written.read_bytes().startswith(b"\x89PNG")
    assert (image.width or 0) > 0 and (image.height or 0) > 0


def test_magics_sh_and_pip_disabled(tmp_path: Path, store: SessionStore) -> None:
    tools = make_tools(tmp_path, store=store)
    tools.create({"path": "lab.ipynb"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "%pip install pandas"})

    for source in ("%pip install pandas", "%%bash\necho escape", "!ls /"):
        tools.edit({"path": "lab.ipynb", "op": "replace", "cell_index": 0, "source": source})
        result = tools.run_notebook({"path": "lab.ipynb"})
        assert not result.ok
        assert "magic" in (result.error or "").lower()
        assert source.split()[0] in (result.error or "")

    # Nothing ran: the notebook still carries no outputs.
    nb = nbformat.read(notebook_path(tmp_path), as_version=4)
    assert all(not cell.get("outputs") for cell in nb.cells)


def test_read_caps_the_whole_answer(tmp_path: Path, store: SessionStore) -> None:
    tools = make_tools(tmp_path, store=store)
    tools.create({"path": "lab.ipynb"})
    source = "print('" + "x" * 1_500 + "')"
    for _ in range(20):
        assert tools.edit({"path": "lab.ipynb", "op": "add", "source": source}).ok

    read = tools.read({"path": "lab.ipynb"})

    assert read.ok, read.error
    # Per-cell clipping alone would pour 20 cells into the model's context.
    assert len(read.output) <= MAX_READ_CHARS + 300
    assert "more cell(s) not shown" in read.output
    assert read.data["cells"] == 20
    # The cap never hides a cell the caller asked for by index.
    one = tools.read({"path": "lab.ipynb", "cell": 19})
    assert one.ok and "xxxx" in one.output


class _RecordingSandbox:
    """A stand-in sandbox that records the timeout each cell was granted."""

    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.timeouts: list[int] = []

    def run(self, code: str, timeout_s: float = 600) -> SandboxResponse:
        self.timeouts.append(int(timeout_s))
        time.sleep(self.delay)
        return SandboxResponse(output="", plots=[], exit_code=0)

    def close(self) -> None:
        pass


class _RecordingContext(ExecutionContext):
    """An execution context whose kernel is :class:`_RecordingSandbox`."""

    def __init__(self, sandbox: _RecordingSandbox) -> None:
        super().__init__(SandboxPolicy())
        self._recording = sandbox

    def sandbox(self) -> Any:
        return self._recording


def test_run_deadline_is_shared_by_every_cell(tmp_path: Path, store: SessionStore) -> None:
    sandbox = _RecordingSandbox(delay=1.5)
    tools = make_tools(
        tmp_path, store=store, timeout_s=2, factory=lambda: _RecordingContext(sandbox)
    )
    tools.create({"path": "lab.ipynb"})
    for _ in range(3):
        assert tools.edit({"path": "lab.ipynb", "op": "add", "source": "print('tick')"}).ok

    started = time.monotonic()
    result = tools.run_notebook({"path": "lab.ipynb"})
    elapsed = time.monotonic() - started

    # Three cells must not each receive the whole two-second cap: the first
    # gets the cap, the second only what is left, the third never starts.
    assert sandbox.timeouts == [2, 1]
    assert elapsed < 4.5
    assert not result.ok
    nb = nbformat.read(notebook_path(tmp_path), as_version=4)
    assert any(output.output_type == "error" for output in nb.cells[2].outputs)


def test_run_saves_execute_result(tmp_path: Path, store: SessionStore) -> None:
    tools = make_tools(tmp_path, store=store)
    tools.create({"path": "lab.ipynb"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "{'answer': 42}"})

    result = tools.run_notebook({"path": "lab.ipynb"})

    assert result.ok, result.error
    nb = nbformat.read(notebook_path(tmp_path), as_version=4)
    results = [output for output in nb.cells[0].outputs if output.output_type == "execute_result"]
    assert results
    assert "42" in results[0].data["text/plain"]
    assert results[0].execution_count == 1
    # The transport marker is not part of the record.
    assert "__loom" not in results[0].data["text/plain"]
    assert "__loom" not in result.output
    assert "1 cell result(s)" in result.output
    assert "42" in tools.read({"path": "lab.ipynb"}).output

    # A run whose only output is the value still hangs the corpus record.
    kinds = {entity.kind for entity in SqliteCorpusStore(store).by_session("s1")}
    assert {"algorithm", "experiment_note"} <= kinds


def test_corpus_attachment_failure_is_reported(tmp_path: Path, store: SessionStore) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    tools = NotebookTools(
        ToolRegistry(),
        workspace=workspace,
        sandbox_factory=lambda: ExecutionContext(
            SandboxPolicy(read_roots=(tmp_path,), workspace=workspace)
        ),
        artifacts=LocalStore(tmp_path / "runs"),
        corpus=cast(SessionStore, object()),
        session_id="s1",
        budget=Budget(max_wall_minutes=10),
        timeout_s=60,
    )
    tools.create({"path": "lab.ipynb"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "print('kept', 1)"})

    result = tools.run_notebook({"path": "lab.ipynb"})

    # The run itself succeeded and its notebook is stored; what failed is the
    # corpus link, and §8.4 says that is never silent.
    assert result.ok, result.error
    assert result.artifacts
    assert "corpus attachment failed" in result.output
    assert "corpus attachment failed" in result.summary
    assert result.data["attach_error"]
    assert result.data["attached"] == []


def test_a_cell_value_and_stderr_land_in_separate_outputs(
    tmp_path: Path, store: SessionStore
) -> None:
    tools = make_tools(tmp_path, store=store)
    tools.create({"path": "lab.ipynb"})
    tools.edit(
        {
            "path": "lab.ipynb",
            "op": "add",
            "source": "import sys\nsys.stderr.write('W: a warning\\n')\n{'answer': 42}",
        }
    )

    result = tools.run_notebook({"path": "lab.ipynb"})

    assert result.ok, result.error
    nb = nbformat.read(notebook_path(tmp_path), as_version=4)
    outputs = nb.cells[0].outputs
    results = [output for output in outputs if output.output_type == "execute_result"]
    assert results
    # The marker bounds the value and nothing else: the warning is not part
    # of the result, and the record carries no transport marker.
    assert results[0].data["text/plain"] == "{'answer': 42}"
    stderr = [
        output
        for output in outputs
        if output.output_type == "stream" and output.get("name") == "stderr"
    ]
    assert stderr and "W: a warning" in stderr[0].text
    stdout = [
        output
        for output in outputs
        if output.output_type == "stream" and output.get("name") == "stdout"
    ]
    assert all("W: a warning" not in output.text for output in stdout)
    assert "__loom" not in results[0].data["text/plain"]
    # The warning is still visible to whoever reads the run back.
    assert "W: a warning" in tools.read({"path": "lab.ipynb"}).output


def test_a_value_that_mentions_a_timeout_is_not_an_error(
    tmp_path: Path, store: SessionStore
) -> None:
    tools = make_tools(tmp_path, store=store)
    tools.create({"path": "lab.ipynb"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "{'status': 'the job timed out'}"})

    result = tools.run_notebook({"path": "lab.ipynb"})

    # A timeout is a worker status, not a word in the cell's own data.
    assert result.ok, result.error
    nb = nbformat.read(notebook_path(tmp_path), as_version=4)
    outputs = nb.cells[0].outputs
    assert all(output.output_type != "error" for output in outputs)
    results = [output for output in outputs if output.output_type == "execute_result"]
    assert results
    assert results[0].data["text/plain"] == "{'status': 'the job timed out'}"
    assert "__loom" not in results[0].data["text/plain"]

    # The same holds for a cell whose output is only a printed line.
    tools.edit(
        {"path": "lab.ipynb", "op": "replace", "cell_index": 0, "source": "print('timed out')"}
    )
    printed = tools.run_notebook({"path": "lab.ipynb"})

    assert printed.ok, printed.error
    nb = nbformat.read(notebook_path(tmp_path), as_version=4)
    assert all(output.output_type != "error" for output in nb.cells[0].outputs)
    assert any(
        output.output_type == "stream" and "timed out" in output.text
        for output in nb.cells[0].outputs
    )


def test_a_printed_timeout_phrase_keeps_the_namespace(tmp_path: Path, store: SessionStore) -> None:
    tools = make_tools(tmp_path, store=store)
    tools.create({"path": "lab.ipynb"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "value = 41"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "print('the job timed out')"})
    assert tools.run_notebook({"path": "lab.ipynb", "cell_index": 0}).ok

    mentioned = tools.run_notebook({"path": "lab.ipynb", "cell_index": 1})

    assert mentioned.ok, mentioned.error
    # Clearing the false verdict must clear the poison the core set from the
    # same substring: the next cell still sees the notebook's namespace
    # instead of a silently reset one.
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "print(value + 1)"})
    kept = tools.run_notebook({"path": "lab.ipynb", "cell_index": 2})

    assert kept.ok, kept.error
    assert "42" in kept.output


def test_a_real_timeout_is_still_a_timeout(tmp_path: Path, store: SessionStore) -> None:
    tools = make_tools(tmp_path, store=store, timeout_s=1)
    tools.create({"path": "lab.ipynb"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "import time\ntime.sleep(30)"})

    result = tools.run_notebook({"path": "lab.ipynb"})

    assert not result.ok
    nb = nbformat.read(notebook_path(tmp_path), as_version=4)
    errors = [output for output in nb.cells[0].outputs if output.output_type == "error"]
    assert errors
    assert errors[0].ename == "TimeoutError"


# -- env=<name>: the notebook kernel on an ensure_environment prefix ----------


def test_run_env_uses_the_environment_python(tmp_path: Path, store: SessionStore) -> None:
    env_root = tmp_path / "envs"
    make_env(env_root, marker="env-test")
    tools = make_tools(tmp_path, store=store, env_root=env_root)
    tools.create({"path": "lab.ipynb"})
    tools.edit(
        {
            "path": "lab.ipynb",
            "op": "add",
            "source": "import os\nprint(os.environ.get('LOOM_TEST_KERNEL_ENV'))",
        }
    )

    result = tools.run_notebook({"path": "lab.ipynb", "env": "env-test"})

    assert result.ok, result.error
    assert "env-test" in result.output


def test_run_env_without_python_is_refused(tmp_path: Path, store: SessionStore) -> None:
    """An environment without a python never silently runs on the base one."""
    env_root = tmp_path / "envs"
    make_env(env_root, "env-empty", python=False)
    tools = make_tools(tmp_path, store=store, env_root=env_root)
    tools.create({"path": "lab.ipynb"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "print('never')"})

    result = tools.run_notebook({"path": "lab.ipynb", "env": "env-empty"})

    assert not result.ok
    assert result.error_code == "environment_has_no_python"
    assert "no python" in (result.error or "")
    # Nothing ran: the notebook carries no outputs.
    nb = nbformat.read(notebook_path(tmp_path), as_version=4)
    assert all(not cell.get("outputs") for cell in nb.cells)


def test_run_env_without_an_environment_root_says_so(tmp_path: Path, store: SessionStore) -> None:
    tools = make_tools(tmp_path, store=store)
    tools.create({"path": "lab.ipynb"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "print('never')"})

    result = tools.run_notebook({"path": "lab.ipynb", "env": "env-test"})

    assert not result.ok
    assert "no environment root" in (result.error or "")


def test_a_second_environment_never_restarts_the_notebook_kernel(
    tmp_path: Path, store: SessionStore
) -> None:
    """One kernel per notebook: env is chosen once, and the cells keep their names."""
    env_root = tmp_path / "envs"
    make_env(env_root, "env-a", marker="env-a")
    make_env(env_root, "env-b", marker="env-b")
    tools = make_tools(tmp_path, store=store, env_root=env_root)
    tools.create({"path": "lab.ipynb"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "kept = 41"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "print(kept + 1)"})

    assert tools.run_notebook({"path": "lab.ipynb", "cell_index": 0, "env": "env-a"}).ok
    refused = tools.run_notebook({"path": "lab.ipynb", "cell_index": 1, "env": "env-b"})
    kept = tools.run_notebook({"path": "lab.ipynb", "cell_index": 1})

    assert not refused.ok
    assert refused.error_code == "environment_kernel_conflict"
    assert "env-a" in (refused.error or "")
    assert kept.ok, kept.error
    assert "42" in kept.output


def test_a_failed_cell_leaves_no_helper_names_in_the_namespace(
    tmp_path: Path, store: SessionStore
) -> None:
    tools = make_tools(tmp_path, store=store)
    tools.create({"path": "lab.ipynb"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "value = 1\n1 / 0"})

    failed = tools.run_notebook({"path": "lab.ipynb", "cell_index": 0})

    assert not failed.ok
    # A cell with a trailing non-expression statement is sent to the sandbox
    # unwrapped, so it sees the namespace exactly as the failing cell left it.
    tools.edit(
        {
            "path": "lab.ipynb",
            "op": "add",
            "source": (
                "leaked = sorted(name for name in globals() if name.startswith('__loom'))\n"
                "assert not leaked, leaked"
            ),
        }
    )
    checked = tools.run_notebook({"path": "lab.ipynb", "cell_index": 1})

    assert checked.ok, checked.error
    nb = nbformat.read(notebook_path(tmp_path), as_version=4)
    assert all(output.output_type != "error" for output in nb.cells[1].outputs)


# -- the tool never slices its own output; the provider budget truncates ------


def test_a_cell_output_over_the_old_cap_arrives_whole_and_the_budget_spills_it(
    tmp_path: Path, store: SessionStore
) -> None:
    tools = make_tools(tmp_path, store=store)
    tools.create({"path": "lab.ipynb"})
    block = "A" * 9_000
    for _ in range(2):
        assert tools.edit({"path": "lab.ipynb", "op": "add", "source": f"print('{block}')"}).ok
    assert tools.run_notebook({"path": "lab.ipynb"}).ok

    read = tools.read({"path": "lab.ipynb"})

    assert read.ok
    # Over the old 4_000-char echo cap, both outputs are shown whole: the read
    # page is the only tool-side bound, and the provider budget is the next.
    assert read.output.count(block) == 2
    seen: list[str] = []
    budgeted = apply_output_budget(
        read, "notebook_read", spill=lambda tool, body: seen.append(body) or "ref"
    )
    assert seen == [read.output]
    assert len(budgeted.summary) < len(read.output)
    assert budgeted.full_output == "ref"


def test_a_cell_source_over_the_old_cap_is_read_whole(tmp_path: Path, store: SessionStore) -> None:
    tools = make_tools(tmp_path, store=store)
    tools.create({"path": "lab.ipynb"})
    comment = "# " + "y" * 9_000
    assert tools.edit({"path": "lab.ipynb", "op": "add", "source": comment}).ok

    read = tools.read({"path": "lab.ipynb"})

    assert read.ok
    assert "y" * 9_000 in read.output


def test_a_pathological_cell_value_says_the_record_was_cut(
    tmp_path: Path, store: SessionStore
) -> None:
    """A value longer than the sandbox can carry is cut, and the record says so."""
    tools = make_tools(tmp_path, store=store)
    tools.create({"path": "lab.ipynb"})
    tools.edit({"path": "lab.ipynb", "op": "add", "source": "'x' * 9_000"})
    assert tools.run_notebook({"path": "lab.ipynb"}).ok

    nb = nbformat.read(notebook_path(tmp_path), as_version=4)
    results = [output for output in nb.cells[0].outputs if output.output_type == "execute_result"]
    text = results[0].data["text/plain"]

    # The record itself was cut (the sandbox caps one cell at 10_000 chars);
    # the note says so instead of the cut passing for the whole value.
    assert len(text) > 8_000
    assert "notebook record cut at 8000 characters" in text
    assert "more were not recorded" in text
    assert len(text) < 10_000
