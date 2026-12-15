# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
"""Session runner: the composition root of the orchestration/agent/manifest mixins.

The service used to be one 5k-line class. It is now three mixins (orchestration,
agent driver, manifest driver) composed here; every public and test-visible name
is re-exported from this module so existing imports keep working.
"""

from __future__ import annotations

import os
import socket
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from loom.agent.jobs import JobRegistry
from loom.agent.transcript import (
    MessageSink,
    TranscriptEntry,
)
from loom.core.config import LoomConfig
from loom.core.execution import ExecutionContext
from loom.events import EventBus
from loom.execution.container_runtime import ContainerRuntime
from loom.execution.executor import StepRunner
from loom.execution.ledger import new_boot_id
from loom.server.agent_driver import AgentMixin
from loom.server.manifest_driver import ManifestMixin
from loom.server.orchestration import OrchestrationMixin

# Names other modules and tests import from this module. The mixins own them,
# but the historical import path is part of the contract: re-export explicitly
# so ruff does not prune them as unused.
from loom.server.runner_common import (  # noqa: F401
    _AGENT_SYSTEM_PROMPT,
    _DIALOG_HEADROOM,
    _EXPLORE_SYSTEM_PROMPT,
    _SUBAGENT_SYSTEM_PROMPT,
    _TRACE_INTERVAL_S,
    STATE_FACT,
    STEERABLE_STATUSES,
    SessionAbort,
    _agent_mode_of,
    _DeltaBuffer,
    _grant_scope,
    _hitl_profile_of,
    _resolve_manifest_inputs,
    _stored_download_bytes,
    _TracedStepRunner,
    hitl_profile_name,
)
from loom.store import (
    SessionStore,
)


class SessionRunnerService(ManifestMixin, AgentMixin, OrchestrationMixin):
    """See loom.server.runner_common._RunnerBase for the composition contract."""

    def __init__(
        self,
        store: SessionStore,
        config: LoomConfig,
        *,
        llm: Any = None,
        execute_fn: Callable[[str, int], Any] | None = None,
        step_runner: StepRunner | None = None,
        max_workers: int | None = None,
        events: EventBus | None = None,
        trace_interval_s: float = _TRACE_INTERVAL_S,
    ) -> None:
        self.store = store
        self.config = config
        self.events = events or EventBus(store)
        self._trace_interval_s = trace_interval_s
        self._injected_llm = llm
        self._injected_execute_fn = execute_fn
        self._injected_step_runner = step_runner
        # A drive owns one worker for its whole lifetime, and a Nextflow step
        # keeps it for hours: the pool must cover the compute concurrency PLUS
        # the conversations that would otherwise queue behind a long run.
        workers = (
            max_workers
            if max_workers is not None
            else max(2, int(config.nextflow.max_concurrent_runs) + _DIALOG_HEADROOM)
        )
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="loom-session")
        self._futures: dict[str, Future] = {}
        self._step_log: dict[str, list[str]] = {}
        # Per-session Python execution contexts (audit №2): isolated REPL
        # namespace + plots per session; dropped on terminal status.
        self._exec_contexts: dict[str, ExecutionContext] = {}
        # WP7 (§9.1 batch cancel): session_id → run_id of the live Nextflow
        # process (set by the traced runner wrapper, popped when it returns);
        # sessions cancelled while their drive is still draining.
        self._active_run_ids: dict[str, str] = {}
        self._cancelled: set[str] = set()
        # T5.2: per-session lock making approve/reject/start atomic
        # (check → clear → update_status → _submit); the guard protects the
        # registry itself. Locks are dropped at a terminal status.
        self._session_locks: dict[str, threading.Lock] = {}
        self._session_locks_guard = threading.Lock()
        # Streaming answers are coalesced (spec §1.1): one ephemeral live frame
        # per window instead of one per provider chunk, and no SQLite row at
        # all — the settled assistant message is the durable record.
        self._delta_buffers: dict[str, _DeltaBuffer] = {}
        self._delta_lock = threading.Lock()
        # Plan ownership (spec §4.5): every RunRecord this process writes is
        # attributed to this instance and this boot. Task 8 replaces the pair
        # with the execution lease; Task 6a only needs the attribution.
        self._owner_instance_id = f"{socket.gethostname()}:{os.getpid()}"
        self._boot_id = new_boot_id()
        # The live transcript view and its sink of the drive in progress, keyed
        # by session. _build_decider is the seam the session tests replace with a
        # scripted model, so the real decider receives the transcript here
        # instead of through a signature those tests already pin.
        self._transcripts: dict[str, tuple[list[TranscriptEntry], MessageSink]] = {}
        # Sessions a thread of THIS process is driving right now. The execution
        # lease separates processes; this set separates threads of one process
        # (two threads share the same owner and boot identity).
        self._driving: set[str] = set()
        self._driving_guard = threading.Lock()
        # Task 5 flow control (spec §1.2): the operator pause the loop honors at
        # the next step boundary. The steer queue needs no process-local mutex:
        # its read-modify-write is one serialized store transaction (C2).
        self._pause_requested: set[str] = set()
        # Task 6a (spec §2.5): process-local background jobs; a finished job
        # journals itself and pings the Inbox through the on_done hook, and the
        # on_finished hook wakes the owning session (async compute, no polling).
        # The durable log_dir keeps every job log and the jobs.json manifest
        # under the artifact root, so a restart can still explain the jobs.
        self._jobs = JobRegistry(
            on_done=self._on_job_done,
            on_finished=self._on_job_finished,
            log_dir=Path(self.config.artifact_root) / "jobs",
        )
        #: Host pipeline capability, probed lazily (a prompt build must not
        #: open a socket every turn).
        self._runtime_capability: ContainerRuntime | None = None
