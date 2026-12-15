# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
"""Jupyter notebooks as the experiment journal (spec §7.1).

A notebook is the durable record of one experiment: the code that ran, what it
printed and the figures it drew, in the standard ``.ipynb`` a human opens in
JupyterLab and continues by hand. That is the "nothing is lost" contract for
compute (spec §8.4) — ``run_python`` stays for quick probes, a run worth
reporting belongs in a notebook.

Execution goes through nbclient, but its kernel is the Loom sandbox
(:mod:`loom.core.execution`): no network, no subprocesses, read-only data
roots, and a timeout that kills the process group. Kernel magics are refused
outright — ``%pip`` would install mid-session (the environment is
deterministic, spec §7.2) and ``%sh``/``!`` would leave the contour.
"""

from __future__ import annotations

import ast
import atexit
import base64
import binascii
import hashlib
import logging
import math
import re
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from queue import Empty
from typing import Any, Literal

import nbformat
from nbclient import NotebookClient
from pydantic import Field

from loom.agent.budget import Budget
from loom.agent.tools.base import (
    TOOL_ERROR,
    ImageRef,
    ToolArgs,
    ToolEffect,
    ToolRegistry,
    ToolResult,
    ToolSpec,
)
from loom.agent.tools.code import (
    ENVIRONMENT_KERNEL_CONFLICT,
    resolve_kernel_environment,
    write_plot,
)
from loom.core.execution import ExecutionContext, ExecutionResult, execute
from loom.corpus.service import attach_notebook_run
from loom.provenance.artifacts import ArtifactStore
from loom.store import SessionStore

__all__ = ["DEFAULT_CELL_TIMEOUT_S", "NotebookTools"]

logger = logging.getLogger(__name__)

#: Wall-clock cap of one notebook run (one cell or the whole notebook).
DEFAULT_CELL_TIMEOUT_S = 300.0

#: Overall cap on what one notebook_read echoes back, like files.read's 20k:
#: the read is one page, and the provider budget truncates and spills it.
MAX_READ_CHARS = 20_000

#: How much of a cell's source notebook_read echoes back. Equal to the read
#: page on purpose: a smaller per-cell cap is a second, hidden budget that cuts
#: data the read was asked to return.
MAX_SOURCE_CHARS = MAX_READ_CHARS

#: How much stdout notebook_run echoes into its own answer (the artifact has it
#: all). Equal to the read page for the same reason.
MAX_OUTPUT_CHARS = MAX_READ_CHARS

#: Notebook kernels kept alive at once (one sandbox worker each). A session
#: rarely needs more than a couple of notebooks open; the oldest is evicted.
MAX_OPEN_KERNELS = 3

#: How much of a cell's last expression value the notebook keeps. The sandbox
#: caps one execution's output at 10_000 characters, so this cut has to leave
#: room for the transport marker and the note inside that cap; a longer value
#: is cut here, and the note written into the record says so.
MAX_RESULT_CHARS = 8_000

#: Prefix the sandbox echoes before the repr of a cell's last expression; the
#: payload length follows it on the same line, so the value is delimited by
#: count and not by whatever the cell (or its stderr) writes after it.
_DISPLAY_MARKER = "__loom_execute_result_9f2c__:"

#: A sandbox failure leads with its own error line (the worker and the timeout
#: path both do); the core additionally flags any output *containing* "timed
#: out", which a cell's own value or print can trip by accident.
_FAILURE_PREFIXES = ("Error", "ERROR")

#: Kernel magic or shell escape at the start of a line (``%pip``, ``%%bash``, ``!ls``).
_MAGIC = re.compile(r"^\s*(%{1,2}[\w.]+|!\S+)", re.MULTILINE)


class _NotebookError(ValueError):
    """A notebook operation the tool answers as a result, never as a raise.

    ``code`` is the machine-readable reason when the failure has one (an
    environment that cannot run a kernel), so the caller sees more than text.
    """

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class NotebookCreateArgs(ToolArgs):
    """Create one notebook in the workspace."""

    path: str
    title: str | None = None


class NotebookReadArgs(ToolArgs):
    """Read a notebook, or one of its cells."""

    path: str
    cell: int | None = None


class NotebookEditArgs(ToolArgs):
    """One cell-level edit."""

    path: str
    op: Literal["add", "replace", "delete"]
    cell_index: int | None = None
    source: str = ""
    cell_type: Literal["code", "markdown"] | None = None


class NotebookRunArgs(ToolArgs):
    """Execute one code cell or every code cell of a notebook."""

    path: str
    cell_index: int | None = None
    fresh: bool = Field(
        default=False,
        description=(
            "Restart the notebook's kernel and run every code cell from the top "
            "(Restart & Run All) instead of continuing the live namespace. A "
            "notebook that only passes this clean run is reproducible evidence."
        ),
    )
    env: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description=(
            "Optional ensure_environment name: run the cells on that environment's python "
            "instead of the base interpreter. The session kernel is chosen once; a kernel "
            "already up on another interpreter is an error, not a silent restart."
        ),
    )


class NotebookVerifyArgs(ToolArgs):
    """A notebook to prove reproducible: restart the kernel and run all cells."""

    path: str
    env: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description=(
            "Optional ensure_environment name for the fresh kernel. The clean run "
            "starts on that environment's python, so the proof matches the environment "
            "the analysis claims."
        ),
    )


def _clip(text: str, limit: int) -> str:
    """Shorten ``text`` for a prompt-facing answer, saying so when it was cut."""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[... {len(text) - limit} more characters]"


def _message(msg_type: str, parent: str, content: Mapping[str, Any]) -> dict[str, Any]:
    """One IOPub/shell message in the shape nbclient and nbformat read."""
    return {
        "header": {"msg_type": msg_type, "msg_id": uuid.uuid4().hex},
        "msg_type": msg_type,
        "parent_header": {"msg_id": parent},
        "metadata": {},
        "content": dict(content),
        "buffers": [],
    }


def _png_payload(plot: str) -> str:
    """The base64 body of a captured ``data:image/png;base64,`` plot."""
    return plot.split(",", 1)[1] if plot.startswith("data:") and "," in plot else plot


def _error_fields(text: str) -> tuple[str, str, list[str]]:
    """Split a sandbox error into the (ename, evalue, traceback) nbformat wants."""
    lines = [line for line in text.splitlines() if line.strip()]
    first = lines[0] if lines else "Error"
    # The sandbox names a failure on its first line; a traceback line (or a
    # value quoted in one) mentioning "timed out" does not relabel the cell.
    if "timed out" in first:
        return "TimeoutError", first, lines
    body = first.removeprefix("Error: ").removeprefix("ERROR: ")
    name, _, value = body.partition(":")
    return (name.strip() or "Error"), (value.strip() or body), lines


def _budget_seconds(budget: Budget) -> float | None:
    """Seconds left on the session wall clock, or None when it is unlimited."""
    if budget.absolute_deadline_epoch is not None:
        return budget.absolute_deadline_epoch - time.time()
    if budget.max_wall_minutes > 0:
        return budget.max_wall_minutes * 60 - (time.monotonic() - budget.started_at)
    return None


@dataclass(frozen=True)
class _CellRun:
    """One cell's sandbox result and the value its last expression produced."""

    result: ExecutionResult
    execute_result: str | None = None
    #: The cell's stderr, which the sandbox appends after the whole stdout
    #: buffer; the marker payload is what tells it apart from the value.
    stderr: str = ""


def _wrap_for_display(code: str) -> str:
    """Hand the sandbox a cell whose last expression's value comes back.

    The worker exec()s what it is given, and exec() discards the value of an
    expression statement: ``df.head()`` on the last line would vanish from the
    record. This wrapper splits the cell the way IPython does — the statements
    run with exec(), the final expression with eval() — and echoes its repr
    behind a marker the tool turns into an ``execute_result`` output. Both
    compiled units keep the cell's own line numbers, so a traceback still
    points at the line the user wrote. A cell that is not plain Python is sent
    unchanged and fails exactly as before.

    The marker carries the payload length, so a warning the cell writes to
    stderr (the sandbox appends it after the whole stdout buffer) stays out of
    the value. The helper names are dropped in a ``finally``: a cell that
    raises must not leave ``__loom_*`` behind in the notebook's namespace.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code
    if not tree.body or not isinstance(tree.body[-1], ast.Expr):
        return code
    return (
        "\n".join(
            (
                "import ast as __loom_ast",
                f"__loom_source = {code!r}",
                "__loom_tree = __loom_ast.parse(__loom_source)",
                "__loom_last = __loom_tree.body.pop()",
                "try:",
                "    exec(compile(__loom_tree, '<cell>', 'exec'), globals())",
                "    __loom_value = eval(",
                "        compile(__loom_ast.Expression(__loom_last.value), '<cell>', 'eval'),",
                "        globals(),",
                "    )",
                "    __loom_text = None if __loom_value is None else repr(__loom_value)",
                f"    __loom_limit = {MAX_RESULT_CHARS}",
                "    if __loom_text is not None and len(__loom_text) > __loom_limit:",
                "        __loom_text = (",
                "            __loom_text[:__loom_limit]",
                "            + f'\\n[... notebook record cut at {__loom_limit} characters;'",
                "            f' {len(__loom_text) - __loom_limit} more were not recorded]'",
                "        )",
                "    if __loom_text is not None:",
                f"        print({_DISPLAY_MARKER!r} + str(len(__loom_text)))",
                "        print(__loom_text)",
                "finally:",
                "    for __loom_name in (",
                "        '__loom_ast', '__loom_source', '__loom_tree', '__loom_last',",
                "        '__loom_value', '__loom_text', '__loom_limit', '__loom_name',",
                "    ):",
                "        globals().pop(__loom_name, None)",
            )
        )
        + "\n"
    )


def _split_display(output: str) -> tuple[str, str | None, str]:
    """Split the sandbox output into (cell stdout, value, stderr).

    The sandbox appends a cell's stderr after the whole stdout buffer, so the
    length-prefixed marker is the boundary: what the cell printed before it is
    stdout, the counted payload is the value, and the rest is stderr.
    """
    index = output.rfind(_DISPLAY_MARKER)
    if index < 0:
        return output, None, ""
    header_end = output.find("\n", index)
    if header_end < 0:
        return output, None, ""
    try:
        length = int(output[index + len(_DISPLAY_MARKER) : header_end])
    except ValueError:
        return output, None, ""
    start = header_end + 1
    display = output[start : start + length]
    if not display:
        return output, None, ""
    stderr = output[start + length :].removeprefix("\n")
    return output[:index].rstrip("\n"), display, stderr


class _Channel:
    """A message queue shaped like a jupyter_client channel.

    nbclient only ever asks a channel for the next message (``get_msg``) and
    treats an empty queue as "nothing yet"; the sandbox has already finished
    the cell by then, so the queue is always filled before it is polled.
    """

    def __init__(self) -> None:
        self._messages: deque[dict[str, Any]] = deque()

    def put(self, message: Mapping[str, Any]) -> None:
        self._messages.append(dict(message))

    def get_msg(self, timeout: float | None = None) -> dict[str, Any]:
        """Return the next queued message (``queue.Empty`` when there is none)."""
        if not self._messages:
            raise Empty
        return self._messages.popleft()


class _SandboxKernelClient:
    """A kernel client whose kernel is the sandbox, not a subprocess.

    nbclient owns the notebook protocol (cell order, outputs, execution
    counts, error tolerance); this client only turns one cell into a sandbox
    execution and its result into the messages nbclient expects. No kernel
    process is ever started, so the sandbox contour holds for every cell.
    """

    allow_stdin = False

    def __init__(self, run: Callable[[str], _CellRun]) -> None:
        self._run = run
        self.shell_channel = _Channel()
        self.iopub_channel = _Channel()
        self._executions = 0
        self._closed = False

    # -- the jupyter_client surface nbclient uses ------------------------------

    def start_channels(self) -> None:
        """Nothing to connect: the messages are in-process queues."""

    def stop_channels(self) -> None:
        """Nothing to disconnect."""

    def wait_for_ready(self, timeout: float | None = None) -> None:
        """The sandbox is started lazily by the first cell, so it is "ready"."""

    def is_alive(self) -> bool:
        return not self._closed

    def stop(self) -> None:
        self._closed = True

    def kernel_info(self) -> str:
        """Answer the language question nbclient asks before the first cell."""
        msg_id = uuid.uuid4().hex
        self.shell_channel.put(
            _message(
                "kernel_info_reply",
                msg_id,
                {"status": "ok", "language_info": {"name": "python"}},
            )
        )
        return msg_id

    def execute(
        self,
        code: str,
        *,
        store_history: bool = True,
        stop_on_error: bool = True,
        allow_stdin: bool = False,
        user_expressions: Mapping[str, Any] | None = None,
        silent: bool = False,
    ) -> str:
        """Run one cell in the sandbox; queue its outputs and the reply."""
        msg_id = uuid.uuid4().hex
        self._executions += 1
        count = self._executions
        self.iopub_channel.put(
            _message("execute_input", msg_id, {"code": code, "execution_count": count})
        )
        cell = self._result(code)
        result = cell.result
        if result.output:
            self.iopub_channel.put(
                _message("stream", msg_id, {"name": "stdout", "text": result.output})
            )
        if cell.stderr:
            self.iopub_channel.put(
                _message("stream", msg_id, {"name": "stderr", "text": cell.stderr})
            )
        for plot in result.plots:
            self.iopub_channel.put(
                _message(
                    "display_data",
                    msg_id,
                    {"data": {"image/png": _png_payload(plot)}, "metadata": {}, "transient": {}},
                )
            )
        if cell.execute_result is not None:
            self.iopub_channel.put(
                _message(
                    "execute_result",
                    msg_id,
                    {
                        "data": {"text/plain": cell.execute_result},
                        "metadata": {},
                        "execution_count": count,
                    },
                )
            )
        reply: dict[str, Any]
        if result.error is not None:
            ename, evalue, traceback = _error_fields(result.error)
            self.iopub_channel.put(
                _message(
                    "error", msg_id, {"ename": ename, "evalue": evalue, "traceback": traceback}
                )
            )
            reply = {
                "status": "error",
                "ename": ename,
                "evalue": evalue,
                "traceback": traceback,
                "execution_count": count,
            }
        else:
            reply = {
                "status": "ok",
                "execution_count": count,
                "user_expressions": {},
                "payload": [],
            }
        self.iopub_channel.put(_message("status", msg_id, {"execution_state": "idle"}))
        self.shell_channel.put(_message("execute_reply", msg_id, reply))
        return msg_id

    def _result(self, code: str) -> _CellRun:
        """One cell's execution; a sandbox seam bug is a cell error, not a crash."""
        try:
            return self._run(code)
        except Exception as exc:  # the tool contract: never raise
            logger.exception("notebook cell execution failed")
            return _CellRun(ExecutionResult(output="", exit_code=1, error=f"Error: {exc}"))


class _SandboxKernelManager:
    """The kernel manager nbclient needs: the kernel is the client above."""

    def __init__(self, client: _SandboxKernelClient) -> None:
        self._client = client

    @property
    def has_kernel(self) -> bool:
        return True

    def client(self) -> _SandboxKernelClient:
        return self._client

    def start_kernel(self, **kwargs: Any) -> None:
        """Nothing to start: the sandbox starts with the first cell."""

    def is_alive(self) -> bool:
        return self._client.is_alive()

    def shutdown_kernel(self, now: bool = False, restart: bool = False) -> None:
        self._client.stop()

    def interrupt_kernel(self) -> None:
        self._client.stop()

    def cleanup_resources(self, restart: bool = False) -> None:
        """Nothing to release beyond the sandbox the tool owns."""


class NotebookTools:
    """notebook_create/edit/run/read bound to one session workspace.

    Args:
        registry: Registry to register the four tools into (a tool instance
            without a registry is usable directly, as the tests do).
        workspace: Session workspace; every notebook path resolves inside it.
        sandbox_factory: Builds the :class:`ExecutionContext` a notebook runs
            in. One context per notebook keeps its namespace, exactly as a
            JupyterLab session would.
        contexts: An existing per-notebook kernel map to adopt (a session keeps
            its kernels between turns); omitted means this tool owns them.
        artifacts: Artifact store the executed ``.ipynb`` is copied into.
        corpus: Store the run's Algorithm/ExperimentNote attachments land in.
        session_id: Session the artifacts and corpus entities belong to.
        budget: Session budget (or a callable returning it, because the budget
            is built after the registry); it shortens the per-run timeout.
        timeout_s: Wall-clock cap of one notebook run.

    """

    def __init__(
        self,
        registry: ToolRegistry | None = None,
        *,
        workspace: str | Path,
        sandbox_factory: Callable[[], ExecutionContext],
        artifacts: ArtifactStore | None = None,
        corpus: SessionStore | None = None,
        session_id: str = "",
        budget: Budget | Callable[[], Budget | None] | None = None,
        timeout_s: float = DEFAULT_CELL_TIMEOUT_S,
        prepare: Callable[[ExecutionContext], str | None] | None = None,
        env_root: str | Path | None = None,
        contexts: dict[Path, ExecutionContext] | None = None,
    ) -> None:
        self._workspace = Path(workspace).resolve()
        self._sandbox_factory = sandbox_factory
        # Where ensure_environment puts its prefixes; a notebook_run with
        # env=<name> runs its cells on that prefix's python.
        self._env_root = Path(env_root).expanduser() if env_root is not None else None
        # The session kernel's bootstrap (the PTC tools.* namespace). It runs
        # once, before the first cell, so a notebook can call tools.<name>()
        # without a run_python happening first.
        self._prepare = prepare
        #: Notebooks whose kernel already carries the tools.* bootstrap. One
        #: entry per kernel, because every notebook now has its own.
        self._prepared: set[Path] = set()
        self._prepare_error: str | None = None
        self._artifacts = artifacts
        self._corpus = corpus
        self._session_id = session_id
        self._budget = budget
        self._timeout_s = max(1.0, float(timeout_s))
        # A map handed in by the session keeps its kernels across drives; this
        # wrapper then only borrows them and never closes them on its own.
        self._owns_contexts = contexts is None
        self._contexts: dict[Path, ExecutionContext] = {} if contexts is None else contexts
        # Monotonic across runs: a saved figure is a frozen artifact too.
        self._figure_index = 0
        if registry is not None:
            self.register(registry)

    def register(self, registry: ToolRegistry) -> None:
        """Register the four notebook tools as COMPUTE (never policy-gated, §5.2)."""
        registry.register(
            ToolSpec(
                name="notebook_create",
                description=(
                    "Create a Jupyter notebook (.ipynb, nbformat 4) in the session workspace. "
                    "One experiment = one notebook: keep the code, its outputs and your notes "
                    "there instead of scattered run_python calls."
                ),
                effect=ToolEffect.COMPUTE,
                args_model=NotebookCreateArgs,
                run=self.create,
            )
        )
        registry.register(
            ToolSpec(
                name="notebook_read",
                description=(
                    "Read a notebook: every cell with its outputs, or one cell by index. "
                    "Use it to recall what an experiment did before continuing it."
                ),
                effect=ToolEffect.COMPUTE,
                args_model=NotebookReadArgs,
                run=self.read,
            )
        )
        registry.register(
            ToolSpec(
                name="notebook_edit",
                description=(
                    "Edit a notebook cell by cell: op add (at cell_index, else append), "
                    "replace or delete (both need cell_index). cell_index is the 0-based "
                    "position shown by notebook_read."
                ),
                effect=ToolEffect.COMPUTE,
                args_model=NotebookEditArgs,
                run=self.edit,
            )
        )
        registry.register(
            ToolSpec(
                name="notebook_run",
                description=(
                    "Execute one code cell (cell_index) or the whole notebook in the sandbox "
                    "and write stdout, tables and figures back into the .ipynb; the executed "
                    "notebook is stored as an artifact and attached to the corpus, and the "
                    "figures come back as images. Cells run on the base environment, or on "
                    "an ensure_environment prefix when env=<name> names one. Kernel magics "
                    "(%pip, %sh, !cmd) are disabled. fresh=true restarts the kernel and "
                    "runs every cell from the top (Restart & Run All)."
                ),
                effect=ToolEffect.COMPUTE,
                args_model=NotebookRunArgs,
                run=self.run_notebook,
            )
        )
        registry.register(
            ToolSpec(
                name="notebook_verify",
                description=(
                    "Prove a notebook is reproducible: restart its kernel and run every "
                    "code cell from the top (Restart & Run All). Only a notebook that "
                    "passes this clean run is admissible evidence for a hypothesis; a "
                    "cell that depended on state left by an earlier ad-hoc run fails here."
                ),
                effect=ToolEffect.COMPUTE,
                args_model=NotebookVerifyArgs,
                run=self.verify,
            )
        )

    # -- handlers --------------------------------------------------------------

    def create(self, args: Mapping[str, Any]) -> ToolResult:
        return self._guard(self._create, args)

    def read(self, args: Mapping[str, Any]) -> ToolResult:
        return self._guard(self._read, args)

    def edit(self, args: Mapping[str, Any]) -> ToolResult:
        return self._guard(self._edit, args)

    def run_notebook(self, args: Mapping[str, Any]) -> ToolResult:
        return self._guard(self._run, args)

    def verify(self, args: Mapping[str, Any]) -> ToolResult:
        """Restart & Run All: the reproducibility proof of one notebook."""
        forced = {**args, "fresh": True, "cell_index": None}
        return self._guard(self._run, forced)

    def close(self) -> None:
        """Stop the sandbox workers the notebooks kept alive.

        A context map owned by the session is not closed here: the session
        closes it at its terminal status, so a resumed turn still finds the
        variables its previous cells defined.
        """
        if not self._owns_contexts:
            return
        for context in self._contexts.values():
            context.close()
        self._contexts.clear()

    def _guard(
        self, handler: Callable[[Mapping[str, Any]], ToolResult], args: Mapping[str, Any]
    ) -> ToolResult:
        """Run one handler; a tool answers a failure as a result, never as a raise."""
        try:
            return handler(args)
        except _NotebookError as exc:
            return ToolResult(ok=False, error=str(exc), error_code=exc.code or TOOL_ERROR)
        except Exception as exc:  # the tool contract: never raise
            logger.exception("notebook tool failed")
            return ToolResult(ok=False, error=f"notebook tool failed: {exc}", error_code=TOOL_ERROR)

    def _create(self, args: Mapping[str, Any]) -> ToolResult:
        path = self._notebook_path(str(args.get("path") or ""))
        if path.exists():
            raise _NotebookError(f"{self._relative(path)} already exists; edit it instead")
        title = str(args.get("title") or "").strip()
        notebook = nbformat.v4.new_notebook()
        notebook.metadata["kernelspec"] = {
            "name": "python3",
            "display_name": "Python 3",
            "language": "python",
        }
        notebook.metadata["language_info"] = {"name": "python"}
        if title:
            notebook.cells.append(nbformat.v4.new_markdown_cell(f"# {title}"))
        self._write(path, notebook)
        relative = self._relative(path)
        return ToolResult(
            ok=True,
            output=f"created {relative} with {len(notebook.cells)} cell(s)",
            summary=f"notebook_create: {relative}",
            data={"path": relative, "cells": len(notebook.cells)},
        )

    def _read(self, args: Mapping[str, Any]) -> ToolResult:
        path = self._notebook_path(str(args.get("path") or ""))
        notebook = self._read_notebook(path)
        selected = args.get("cell")
        if selected is None:
            indexes = list(range(len(notebook.cells)))
        else:
            indexes = [int(selected)]
            if not 0 <= indexes[0] < len(notebook.cells):
                raise _NotebookError(
                    f"cell {indexes[0]} is out of range (0..{len(notebook.cells) - 1})"
                )
        relative = self._relative(path)
        header = f"{relative}: {len(notebook.cells)} cell(s), nbformat {notebook.nbformat}"
        lines = [header]
        used = len(header)
        shown = 0
        for position, index in enumerate(indexes):
            block = self._render_cell(index, notebook.cells[index])
            text = "\n".join(block)
            if used + 1 + len(text) > MAX_READ_CHARS:
                if position == 0:
                    # One huge cell still needs an answer: clip it and say so.
                    lines.append(_clip(text, max(1, MAX_READ_CHARS - used - 1)))
                    shown = 1
                break
            lines.extend(block)
            used += 1 + len(text)
            shown += 1
        if shown < len(indexes):
            lines.append(
                f"... {len(indexes) - shown} more cell(s) not shown (a notebook_read is "
                f"capped at {MAX_READ_CHARS} characters; read one cell with cell=<index>)"
            )
        return ToolResult(
            ok=True,
            output="\n".join(lines),
            summary=f"notebook_read: {relative}, {len(indexes)} cell(s)",
            data={"path": relative, "cells": len(notebook.cells)},
        )

    def _edit(self, args: Mapping[str, Any]) -> ToolResult:
        path = self._notebook_path(str(args.get("path") or ""))
        notebook = self._read_notebook(path)
        op = str(args.get("op") or "")
        source = str(args.get("source") or "")
        cell_type = args.get("cell_type")
        index = args.get("cell_index")
        if op == "add":
            position = len(notebook.cells) if index is None else int(index)
            if not 0 <= position <= len(notebook.cells):
                raise _NotebookError(
                    f"cell_index {position} is out of range (0..{len(notebook.cells)})"
                )
            notebook.cells.insert(position, self._new_cell(str(cell_type or "code"), source))
        elif op in {"replace", "delete"}:
            if index is None:
                raise _NotebookError(f"op {op!r} needs cell_index")
            position = int(index)
            if not 0 <= position < len(notebook.cells):
                raise _NotebookError(
                    f"cell_index {position} is out of range (0..{len(notebook.cells) - 1})"
                )
            if op == "replace":
                current = str(notebook.cells[position].cell_type)
                notebook.cells[position] = self._new_cell(str(cell_type or current), source)
            else:
                del notebook.cells[position]
        else:
            raise _NotebookError(f"unknown op {op!r}: expected add, replace or delete")
        self._write(path, notebook)
        relative = self._relative(path)
        return ToolResult(
            ok=True,
            output=f"{op} → {relative} has {len(notebook.cells)} cell(s)",
            summary=f"notebook_edit: {op} {relative}",
            data={"path": relative, "cells": len(notebook.cells)},
        )

    def _run(self, args: Mapping[str, Any]) -> ToolResult:
        path = self._notebook_path(str(args.get("path") or ""))
        notebook = self._read_notebook(path)
        fresh = bool(args.get("fresh"))
        if fresh:
            # Restart & Run All: the previous namespace is discarded, so the run
            # can only succeed when the notebook is self-contained from cell 0.
            self._reset_context(path)
            selected = None
        else:
            selected = args.get("cell_index")
        if selected is None:
            indexes = [
                index for index, cell in enumerate(notebook.cells) if cell.cell_type == "code"
            ]
        else:
            position = int(selected)
            if not 0 <= position < len(notebook.cells):
                raise _NotebookError(
                    f"cell_index {position} is out of range (0..{len(notebook.cells) - 1})"
                )
            if notebook.cells[position].cell_type != "code":
                raise _NotebookError(f"cell {position} is markdown; only code cells execute")
            indexes = [position]
        relative = self._relative(path)
        if not indexes:
            return ToolResult(
                ok=True,
                output=f"{relative} has no code cells to run",
                summary=f"notebook_run: {relative}, nothing to run",
                data={"path": relative, "cells": 0},
            )
        self._reject_magics(notebook, indexes)

        context = self._context(path, args.get("env"))
        timeout_s = self._timeout()
        # One run, one deadline: every cell gets what is left of it, so a
        # notebook of N cells cannot burn N times the session's wall clock.
        deadline = time.monotonic() + timeout_s
        client = _SandboxKernelClient(lambda code: self._execute_cell(context, code, deadline))
        notebook_client = NotebookClient(
            notebook,
            # Deliberately not a jupyter_client KernelManager: this manager
            # never starts a kernel, it hands nbclient the sandbox-backed client.
            km=_SandboxKernelManager(client),  # type: ignore[arg-type]
            timeout=int(timeout_s) + 5,
            allow_errors=True,
            # Timing metadata would make the same experiment byte-different
            # on every run; the notebook is a record, not a stopwatch.
            record_timing=False,
        )
        try:
            with notebook_client.setup_kernel():
                for index in indexes:
                    notebook_client.execute_cell(notebook.cells[index], index)
        finally:
            # nbclient registers the cleanup for interpreter exit; this drive
            # owns the sandbox, and a stale registration would run at shutdown.
            atexit.unregister(notebook_client._cleanup_kernel)
            client.stop()

        run_id = f"nb-{uuid.uuid4().hex[:12]}"
        errors = self._outputs(notebook, indexes, "error")
        clean_run = fresh and not errors
        # The notebook itself says whether it ever passed a clean run: a reader
        # who opens the .ipynb (in JupyterLab or in the SPA viewer) must be able
        # to tell evidence from a scratch run without consulting the corpus.
        # Only deterministic fields land here: a timestamp would make the same
        # experiment byte-different on every run.
        notebook.metadata["loom"] = {
            "schema": 1,
            "clean_run": bool(clean_run),
            "cells": len(indexes),
        }
        self._write(path, notebook)
        artifact_key, digest = self._store_artifact(path)
        stdout = "\n".join(
            str(output.get("text") or "") for output in self._outputs(notebook, indexes, "stream")
        ).strip()
        results = len(self._outputs(notebook, indexes, "execute_result"))
        figures = len(self._outputs(notebook, indexes, "display_data"))
        images = self._save_figures(notebook, indexes)
        attached: tuple[str, ...] = ()
        attach_error: str | None = None
        # Only a run that produced an observation without a failure is
        # evidence: a cell that raised leaves a partial record whose numbers a
        # stale kernel may have produced, so it never reaches the corpus.
        if not errors and (stdout or results or figures):
            attached, attach_error = self._attach(
                run_id=run_id,
                relative=relative,
                artifact_key=artifact_key,
                digest=digest,
                text=self._note_text(
                    relative, indexes, stdout, results, figures, errors, clean_run=clean_run
                ),
            )
        lines = [
            f"ran {len(indexes)} code cell(s) of {relative} (run {run_id})"
            + (" — clean run: restart & run all" if clean_run else "")
        ]
        if stdout:
            lines.append(_clip(stdout, MAX_OUTPUT_CHARS))
        if results:
            lines.append(f"{results} cell result(s) written into the notebook")
        if figures:
            lines.append(f"{figures} figure(s) written into the notebook")
        if errors:
            lines.append(f"{len(errors)} cell(s) failed")
        if attach_error:
            # §8.4: a run whose record could not reach the corpus says so
            # instead of looking like a run that had nothing to attach.
            lines.append(f"corpus attachment failed: {attach_error}")
        first_error = str(errors[0].get("evalue") or "") if errors else None
        return ToolResult(
            ok=not errors,
            output="\n".join(lines),
            error=first_error,
            error_code=TOOL_ERROR if errors else None,
            summary=(
                f"notebook_run: {relative}, {len(indexes)} cell(s),"
                f" {len(attached)} corpus attachment(s)"
                + ("; corpus attachment failed" if attach_error else "")
            ),
            data={
                "path": relative,
                "run_id": run_id,
                "cells": len(indexes),
                "artifact": artifact_key,
                "sha256": digest,
                "attached": list(attached),
                "attach_error": attach_error,
                "clean_run": clean_run,
            },
            artifacts=(artifact_key,),
            images=images,
            run_id=run_id,
        )

    # -- execution -------------------------------------------------------------

    def _execute_cell(self, context: ExecutionContext, code: str, deadline: float) -> _CellRun:
        """One cell in the notebook's persistent sandbox namespace.

        The cell is granted the run's remaining wall clock, never the whole cap
        again; past the deadline it does not start at all and the notebook
        records why.
        """
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _CellRun(
                ExecutionResult(
                    output="",
                    exit_code=1,
                    error=(
                        "Error: the notebook run timed out before this cell could start "
                        "(the run deadline was reached)"
                    ),
                )
            )
        timeout_s = math.ceil(max(1.0, min(self._timeout_s, remaining)))
        # Figures belong to the cell that drew them, not to the next one.
        context.plots.clear()
        result = execute(_wrap_for_display(code), timeout_s=timeout_s, context=context)
        # A timeout is a worker status, not a word in the cell's own output: the
        # core also flags any output containing "timed out", so a cell printing
        # that phrase (or returning it in a value) must not become an error.
        # A real failure leads with the sandbox's own error line.
        if result.error is not None and not result.output.lstrip().startswith(_FAILURE_PREFIXES):
            # The core set the poison from that same substring; a cell that did
            # not time out keeps its namespace, so the next cell must not reset.
            context.poisoned = False
            result = replace(result, exit_code=0, error=None)
        if result.error is not None:
            return _CellRun(result)
        output, display, stderr = _split_display(result.output)
        if display is not None:
            result = replace(result, output=output)
        return _CellRun(result, display, stderr)

    def _save_figures(self, notebook: Any, indexes: list[int]) -> tuple[ImageRef, ...]:
        """The PNG figures this run drew, as files the model can be shown.

        The notebook keeps them inline (that is the durable record); the model
        needs a file it can look at, so each figure is also written into
        <workspace>/plots. A notebook that drew nothing returns no images.
        """
        images: list[ImageRef] = []
        for index in indexes:
            for output in notebook.cells[index].get("outputs") or []:
                if output.get("output_type") != "display_data":
                    continue
                data = output.get("data") or {}
                payload_text = data.get("image/png")
                if not payload_text:
                    continue
                try:
                    payload = base64.b64decode(_png_payload(str(payload_text)), validate=True)
                except (binascii.Error, ValueError):
                    continue
                image, self._figure_index = write_plot(
                    self._workspace, "figure", self._figure_index + 1, payload
                )
                images.append(image)
        return tuple(images)

    def _context(self, path: Path, env: object = None) -> ExecutionContext:
        """The notebook's kernel, bound to env=<name> before its first cell.

        The binding comes before the bootstrap: that bootstrap is code the
        kernel runs, and it would start the worker on the wrong interpreter.
        """
        context = self._contexts.get(path)
        created = context is None
        if context is None:
            context = self._sandbox_factory()
            self._contexts[path] = context
            self._evict_kernels()
        python, error_code, error = resolve_kernel_environment(self._env_root, env)
        if error is not None:
            if created:
                # Nothing ran on it: do not keep a kernel the run refused.
                self._contexts.pop(path, None)
            raise _NotebookError(f"notebook_run: {error}", code=error_code)
        if python is not None:
            conflict = context.bind_interpreter(python, label=str(env or "").strip())
            if conflict is not None:
                if created:
                    self._contexts.pop(path, None)
                raise _NotebookError(f"notebook_run: {conflict}", code=ENVIRONMENT_KERNEL_CONFLICT)
        # Also for an adopted kernel: a new drive installs a new PTC bridge,
        # and the bootstrap it left in the kernel points at the old channel.
        self._ensure_prepared(path, context)
        if self._prepare_error is not None:
            raise _NotebookError(
                f"the tool bridge is unavailable in the notebook kernel: {self._prepare_error}"
            )
        return context

    def _ensure_prepared(self, path: Path, context: ExecutionContext) -> None:
        """Install the tools.* bootstrap into this notebook's kernel.

        Once per kernel, before its first cell: a cell must be able to call
        tools.<name>() even when run_python never ran. The bridge itself is
        shared (Python executions are serialized by the global exec lock, so
        two kernels are never inside a tools.* call at the same time), but the
        namespace it is installed into belongs to this notebook alone.
        """
        if path in self._prepared or self._prepare is None:
            return
        self._prepared.add(path)
        self._prepare_error = self._prepare(context)

    def _reset_context(self, path: Path) -> None:
        """Drop one notebook's kernel (Restart & Run All)."""
        context = self._contexts.pop(path, None)
        self._prepared.discard(path)
        if context is not None:
            context.close()

    def _evict_kernels(self) -> None:
        """Keep at most MAX_OPEN_KERNELS notebook workers alive.

        Every kernel is a separate Python process with the scientific stack
        preloaded; a session that opens a dozen notebooks must not hold a dozen
        of them. The oldest is closed first, and the next run of that notebook
        simply starts a fresh one.
        """
        while len(self._contexts) > MAX_OPEN_KERNELS:
            oldest = next(iter(self._contexts))
            context = self._contexts.pop(oldest)
            self._prepared.discard(oldest)
            try:
                context.close()
            except Exception:  # a dead worker must not block the new one
                logger.debug("notebook %s: evicted kernel did not close", oldest)

    def _timeout(self) -> float:
        """The configured cap, shortened to what is left of the session budget."""
        budget = self._budget() if callable(self._budget) else self._budget
        timeout = self._timeout_s
        if budget is not None:
            remaining = _budget_seconds(budget)
            if remaining is not None:
                timeout = min(timeout, remaining)
        return max(1.0, timeout)

    def _reject_magics(self, notebook: Any, indexes: list[int]) -> None:
        """Refuse kernel magics before anything runs (no %pip, no %sh/!)."""
        for index in indexes:
            match = _MAGIC.search(str(notebook.cells[index].source))
            if match:
                raise _NotebookError(
                    f"notebook cell {index} uses the kernel magic {match.group(1)!r}: magics "
                    "are disabled in the sandboxed notebook (no %pip installs, no %sh or "
                    "! shell escapes); write plain Python instead"
                )

    def _outputs(self, notebook: Any, indexes: list[int], kind: str) -> list[Any]:
        """Outputs of one type across the cells this run executed."""
        return [
            output
            for index in indexes
            for output in notebook.cells[index].get("outputs") or ()
            if output.get("output_type") == kind
        ]

    def _note_text(
        self,
        relative: str,
        indexes: list[int],
        stdout: str,
        results: int,
        figures: int,
        errors: list[Any],
        *,
        clean_run: bool = False,
    ) -> str:
        """What the run observed, as the experiment note's text."""
        parts = [f"notebook {relative}: ran {len(indexes)} code cell(s)"]
        if clean_run:
            parts.append("clean run (restart & run all)")
        if stdout:
            parts.append(f"stdout: {_clip(stdout, 1_200)}")
        if results:
            parts.append(f"{results} cell result(s)")
        if figures:
            parts.append(f"{figures} figure(s)")
        if errors:
            parts.append(f"errors: {_clip(str(errors[0].get('evalue') or ''), 300)}")
        return "; ".join(parts)

    def _attach(
        self,
        *,
        run_id: str,
        relative: str,
        artifact_key: str,
        digest: str,
        text: str,
    ) -> tuple[tuple[str, ...], str | None]:
        """Attach Algorithm + ExperimentNote; report a miss instead of hiding it."""
        if self._corpus is None or self._artifacts is None:
            return (), None
        try:
            attached = attach_notebook_run(
                self._corpus,
                session_id=self._session_id,
                notebook=relative,
                artifact_path=artifact_key,
                sha256=digest,
                run_id=run_id,
                text=text,
            )
        except Exception as exc:  # a corpus miss costs the attachment, not the run
            logger.exception("notebook run %s: corpus attachment failed", run_id)
            return (), _clip(f"{type(exc).__name__}: {exc}", 300)
        return attached, None

    # -- files -----------------------------------------------------------------

    def _notebook_path(self, raw: str) -> Path:
        """Resolve a workspace-relative notebook path (``.ipynb`` appended)."""
        if not raw.strip():
            raise _NotebookError("path is required")
        candidate = Path(raw.strip())
        if not candidate.suffix:
            candidate = candidate.with_suffix(".ipynb")
        if candidate.suffix != ".ipynb":
            raise _NotebookError(f"notebook path must end with .ipynb, got {raw!r}")
        if candidate.is_absolute() or ".." in candidate.parts:
            raise _NotebookError(f"notebook path must stay inside the workspace: {raw!r}")
        path = (self._workspace / candidate).resolve()
        if not path.is_relative_to(self._workspace):
            raise _NotebookError(f"notebook path escapes the workspace: {raw!r}")
        return path

    def _relative(self, path: Path) -> str:
        try:
            return path.relative_to(self._workspace).as_posix()
        except ValueError:
            return path.as_posix()

    def _read_notebook(self, path: Path) -> Any:
        if not path.is_file():
            raise _NotebookError(f"{self._relative(path)} does not exist")
        try:
            return nbformat.read(path, as_version=4)
        except Exception as exc:  # a bad file is a result, not a crash
            raise _NotebookError(f"{self._relative(path)} is not a valid .ipynb: {exc}") from exc

    def _write(self, path: Path, notebook: Any) -> None:
        nbformat.validate(notebook)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(nbformat.writes(notebook, version=4), encoding="utf-8")

    def _store_artifact(self, path: Path) -> tuple[str, str]:
        """Copy the executed notebook into the artifacts; return (key, sha256)."""
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if self._artifacts is None:
            return path.as_posix(), digest
        key = self._artifacts.put_bytes(self._session_id, f"notebooks/{self._relative(path)}", data)
        return key, digest

    @staticmethod
    def _new_cell(cell_type: str, source: str) -> Any:
        if cell_type == "markdown":
            return nbformat.v4.new_markdown_cell(source)
        if cell_type == "code":
            return nbformat.v4.new_code_cell(source)
        raise _NotebookError(f"unknown cell_type {cell_type!r}: expected code or markdown")

    def _render_cell(self, index: int, cell: Any) -> list[str]:
        """One cell as prompt-facing text: source, then its outputs."""
        header = f"[{index}] {cell.cell_type}"
        if cell.cell_type == "code" and cell.get("execution_count") is not None:
            header += f" (execution {cell.execution_count})"
        source = _clip(str(cell.source), MAX_SOURCE_CHARS)
        lines = [header + ":"]
        lines.extend(f"    {line}" for line in (source.splitlines() or [""]))
        for output in cell.get("outputs") or ():
            lines.extend(self._render_output(output))
        return lines

    @staticmethod
    def _render_output(output: Mapping[str, Any]) -> list[str]:
        kind = output.get("output_type")
        if kind == "stream":
            text = _clip(str(output.get("text") or ""), MAX_OUTPUT_CHARS)
            return [f"  out: {line}" for line in (text.splitlines() or [""])]
        if kind in {"display_data", "execute_result"}:
            data = output.get("data") or {}
            if "image/png" in data:
                return [f"  image/png ({len(str(data['image/png']))} base64 chars)"]
            mime = next(iter(data), "output")
            text = str(data.get("text/plain") or "")
            return [f"  {mime}: {_clip(text, MAX_OUTPUT_CHARS)}"] if text else [f"  {mime}"]
        if kind == "error":
            return [f"  error: {output.get('ename')}: {output.get('evalue')}"]
        return [f"  {kind}"]
