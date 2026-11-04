"""The real Nextflow worker behind the agent's ``run_pipeline`` tool (§6).

:class:`loom.agent.launcher.ThreadedLauncher` runs an injected callable; until
now only tests passed one, so the production agent had file tools only
(backlog item "Лаунчер в продакшене не создаётся"). This module is that
callable: it resolves the pipeline from the registry, calls
:func:`loom.runner.nextflow.run_pipeline`, waits for the process and remembers
the exit code, a log/result tail and a cancellation request.

The status/logs shape is the :class:`~loom.agent.launcher.RunState` the
:class:`~loom.agent.tools.pipeline.PipelineTools` already poll, so the tool
layer is unchanged. ``cancel`` uses the runner's process-group SIGTERM
(escalating to SIGKILL), exactly like the session cancel path.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from loom.agent.launcher import ThreadedLauncher
from loom.core.config import LoomConfig
from loom.registry.index import RegistryIndex
from loom.registry.loader import PipelineSpec
from loom.runner import nextflow
from loom.runner.nextflow import PipelineRunRequest, RunHandle

__all__ = ["NextflowLauncher", "build_pipeline_launcher"]

logger = logging.getLogger(__name__)

#: Characters of ``runner.log`` kept for ``read_logs``.
_MAX_LOG_CHARS = 20_000
#: Cap for one published result file appended to the log tail.
_MAX_RESULT_CHARS = 4_000
#: Result files (by extension) whose text is appended: the agent interprets
#: numbers from the tool result, not from a filesystem it cannot read.
_RESULT_SUFFIXES = frozenset({".tsv", ".csv", ".json", ".txt", ".md"})
_MAX_RESULT_FILES = 12

#: (request, nextflow config, *, run_id, work_dir, resume) -> RunHandle
Runner = Callable[..., RunHandle]

#: Nextflow writes ANSI colouring and backspaces into a redirected log; the
#: model reads that text, so the escape noise is removed here.
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x08")


class NextflowLauncher(ThreadedLauncher):
    """``ThreadedLauncher`` whose worker is a real ``nextflow run`` (§6).

    Args:
        config: Loom configuration: the registry path and the Nextflow
            settings (binary, profile, work dir) of this deployment.
        registry_path: Registry directory override (tests).
        work_root: Parent of the per-run work dirs; defaults to
            ``<nextflow work dir>/agent`` so agent runs never collide with
            graph-path runs.
        runner: Launch function; defaults to
            :func:`loom.runner.nextflow.run_pipeline` (tests inject a fake
            nextflow subprocess).

    """

    def __init__(
        self,
        config: LoomConfig,
        *,
        registry_path: str | Path | None = None,
        work_root: str | Path | None = None,
        runner: Runner | None = None,
    ) -> None:
        self.config = config
        self._registry_path = str(registry_path or config.registry_path)
        self._work_root = Path(work_root or Path(config.nextflow.work_dir) / "agent")
        self._runner: Runner = runner or nextflow.run_pipeline
        #: Live handles keyed by run id; a cancel needs the process group.
        self._handles: dict[str, RunHandle] = {}
        #: Runs whose cancellation was requested before their thread finished.
        self._cancelled: set[str] = set()
        super().__init__(self._run_once)

    @property
    def work_root(self) -> Path:
        """Parent directory of the runs this launcher started."""
        return self._work_root

    def spec(self, pipeline: str) -> PipelineSpec:
        """Resolve a runnable pipeline by name.

        Raises:
            KeyError: Unknown pipeline.
            ValueError: The pipeline is a draft.

        """
        return RegistryIndex(self._registry_path).require_runnable(pipeline)

    def launch(self, pipeline: str, params: Mapping[str, Any], inputs: Mapping[str, str]) -> str:
        """Resolve the pipeline (fail fast) and start its Nextflow run in the background."""
        self.spec(pipeline)  # unknown name/draft is a launch error, not a failed run
        return super().launch(pipeline, params, inputs)

    def cancel(self, run_id: str) -> None:
        """SIGTERM the run's process group; a finished or unknown run is a no-op."""
        with self._lock:
            state = self._runs.get(run_id)
            if state is None or state.status != "running":
                return
            self._cancelled.add(run_id)
            handle = self._handles.get(run_id)
        logger.info("agent run %s: cancellation requested", run_id)
        if handle is not None:
            nextflow.cancel(handle)

    # -- worker ---------------------------------------------------------------

    def _run_once(
        self, run_id: str, pipeline: str, params: Mapping[str, Any], inputs: Mapping[str, str]
    ) -> tuple[int, str]:
        """Launch, wait and collect the logs of one run (runs on the driver thread)."""
        spec = self.spec(pipeline)
        work_dir = self._work_root / run_id
        request = PipelineRunRequest(
            pipeline=spec,
            params=dict(params),
            inputs=dict(inputs),
            reference=None,
            session_id="agent",
        )
        handle = self._runner(
            request,
            self.config.nextflow,
            run_id=run_id,
            work_dir=work_dir,
            resume=False,
        )
        with self._lock:
            self._handles[run_id] = handle
            early_cancel = run_id in self._cancelled
        if early_cancel:
            # The cancel arrived between launch() and the process spawn.
            nextflow.cancel(handle)
        try:
            exit_code = nextflow.wait(handle)
            return exit_code, self._logs(work_dir, spec)
        finally:
            with self._lock:
                self._handles.pop(run_id, None)

    def _drive(
        self, run_id: str, pipeline: str, params: dict[str, Any], inputs: dict[str, str]
    ) -> None:
        """Record the terminal state, honouring a cancellation request."""
        try:
            exit_code, logs = self._worker(run_id, pipeline, params, inputs)
        except Exception as exc:  # a runner crash is a failed run, not a thread leak
            with self._lock:
                state = self._runs.get(run_id)
                if state is not None:
                    state.status = "failed"
                    state.error = str(exc)
            self._forget(run_id)
            return
        with self._lock:
            state = self._runs.get(run_id)
            if state is not None:
                state.exit_code = exit_code
                state.logs = logs
                cancelled = run_id in self._cancelled
                state.status = (
                    "cancelled" if cancelled else ("done" if exit_code == 0 else "failed")
                )
        self._forget(run_id)

    def _forget(self, run_id: str) -> None:
        with self._lock:
            self._cancelled.discard(run_id)
            self._handles.pop(run_id, None)

    def _logs(self, work_dir: Path, spec: PipelineSpec) -> str:
        """Log tail plus the published result files the agent has to interpret.

        The process stdout only carries Nextflow's progress lines: task output
        lives in the task work dir, unreachable from the agent workspace. The
        declared ``expected_outputs`` are therefore inlined here, so
        ``read_logs`` hands the loop the numbers its report needs.
        """
        # The agent needs the path that carries this run's outputs into the
        # next step: read_file cannot reach the launcher work root on its own.
        chunks: list[str] = [f"work dir: {work_dir}"]
        try:
            text = (work_dir / "runner.log").read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        chunks.append(_ANSI_RE.sub("", text)[-_MAX_LOG_CHARS:])
        for output in spec.expected_outputs:
            try:
                matches = sorted(work_dir.glob(output.path))
            except (OSError, ValueError):
                continue
            for path in matches[:_MAX_RESULT_FILES]:
                if not path.is_file() or path.suffix.lower() not in _RESULT_SUFFIXES:
                    continue
                try:
                    body = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                relative = path.relative_to(work_dir)
                chunks.append(f"--- {output.name}: {relative} ---\n{body[:_MAX_RESULT_CHARS]}")
        return "\n".join(chunk for chunk in chunks if chunk)


def build_pipeline_launcher(config: LoomConfig) -> NextflowLauncher:
    """The production launcher wired into the session service (§6)."""
    return NextflowLauncher(config)
