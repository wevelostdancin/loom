"""Queue worker — polling dispatcher over the durable queue table (WP7, §9.2).

The worker drains the ``queue`` table (§11) FIFO within a priority class:
interactive sessions (priority 0) before batch sessions (priority 10) —
a lower number means higher priority. A session is dispatched only while fewer
than ``nextflow.max_concurrent_runs`` (LoomConfig, §9.2) *analysis* sessions
run (one carrying an analysis.yaml — the compute slots) and the total number of
running sessions stays below that limit plus the dialog headroom a conversation
reserves. The counts are derived from the ``sessions`` table (status
``running``), so slots are freed as soon as the runner service flips the
terminal status (``done``/``failed``) or the session parks in
``waiting_hitl`` (§4).

HITL inside a batch session: if ``hitl.approve_*`` are all ``false`` in the
analysis.yaml, the run is fully autonomous; otherwise the session stops in
``waiting_hitl`` and stays there until a human resumes it.

Failure policy: a queued session that cannot be started (missing/invalid
analysis.yaml, pipeline or reference not in the registries) is marked
``failed`` and NOT re-enqueued — the single automatic retry is the WP4
self-healing loop inside the run itself (§9.2: 1 automatic retry, then
``failed``).

Stop policy: ``worker_loop`` exits between dispatch attempts when the stop
event is set. Sessions still in the queue remain queued and ``pending`` —
nothing is lost; they are picked up on the next server start (§13.1 resume).

Threading: all store access is serialized by ``SessionStore._lock``; the
worker is designed for a single thread per process (the one started by
``loom serve``, §9.2).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING

import yaml
from pydantic import ValidationError

from loom.core.config import DIALOG_HEADROOM, LoomConfig
from loom.registry.loader import AnalysisSpec

if TYPE_CHECKING:
    # Annotation only: the queue must not import the server package (the
    # worker drives whatever object the caller injects, and the only thing it
    # reads is the injected instance). 2026-11-12 audit: queue -> server was
    # the one layer inversion in the package graph.
    from loom.server.runner_service import SessionRunnerService
from loom.store import SessionStore

__all__ = [
    "BATCH_PRIORITY",
    "DEFAULT_INTERVAL_S",
    "INTERACTIVE_PRIORITY",
    "run_once",
    "start_worker_thread",
    "worker_loop",
]

logger = logging.getLogger(__name__)

#: Interactive sessions are prioritized over batch (§9: 0 < 10).
INTERACTIVE_PRIORITY = 0
BATCH_PRIORITY = 10

#: Default polling interval of the worker loop (§9.2: short polling).
DEFAULT_INTERVAL_S = 1.0

#: How often the worker sweeps HITL gates nobody answered (seconds). The sweep
#: is one status query plus the expired rows, so a few seconds is plenty; the
#: timeout it enforces is measured in minutes.
APPROVAL_SWEEP_INTERVAL_S = 5.0

#: How often the worker retries sessions left ``running`` by a dead process
#: (seconds). The startup recovery runs once, while the dead process's execution
#: lease is still live (EXECUTION_LEASE_TTL_S = 300), so it cannot adopt them;
#: this tick is what makes the recovery happen at all. It only looks at
#: sessions with no lease or an expired one, so a live drive is never touched.
RECOVERY_SWEEP_INTERVAL_S = 30.0


def _max_concurrent_runs(config: LoomConfig) -> int:
    """Parallel-run limit from the config, floored at 1 (§9.2)."""
    return max(1, config.nextflow.max_concurrent_runs)


def _running_sessions(store: SessionStore) -> tuple[int, int]:
    """The (analysis, total) sessions currently ``running`` (§9.2).

    Only an analysis session (a non-empty analysis.yaml) takes a compute slot:
    a chat session runs the agent path and occupies the dialog headroom the
    runner pool already reserves, so counting it against
    ``max_concurrent_runs`` would let two conversations block a third.
    """
    running = store.list_sessions(status="running")
    analysis = sum(1 for session in running if str(session.get("analysis_yaml") or "").strip())
    return analysis, len(running)


def run_once(store: SessionStore, service: SessionRunnerService, config: LoomConfig) -> bool:
    """Make one dispatch attempt: start the next queued session if a slot is free.

    Args:
        store: Durable session store (queue + sessions tables, §11).
        service: Session runner service that executes session graphs (WP2).
        config: Loom configuration (``nextflow.max_concurrent_runs``, §9.2).

    Returns:
        ``True`` if a queue entry was consumed (dispatched, skipped or marked
        failed), ``False`` if there was nothing to do (empty queue or no free
        slot). Useful for tests: deterministic single steps, no sleeping.

    :meth:`SessionStore.dequeue` atomically claims the entry — it removes the
    queue row and flips the session to ``running`` in one transaction, so the
    status read below is the claim result, not a guess. A queue row whose
    session is missing or no longer ``running`` (e.g. cancelled while queued,
    or a duplicated stale entry) is dropped without launching anything. A
    session that cannot be started is marked ``failed`` and not re-enqueued
    (§9.2).

    """
    limit = _max_concurrent_runs(config)
    analysis_running, total_running = _running_sessions(store)
    if analysis_running >= limit or total_running >= limit + DIALOG_HEADROOM:
        return False
    session_id = store.dequeue()
    if session_id is None:
        return False
    session = store.get_session(session_id)
    if session is None or session["status"] != "running":
        logger.warning(
            "queue: dropping stale entry %s (status=%s)",
            session_id,
            None if session is None else session["status"],
        )
        return True
    stored_yaml = session.get("analysis_yaml")
    if not stored_yaml:
        # T11.6: a text-only session (task_text, no analysis.yaml) runs the
        # agent path — start_session resolves the minimal spec and the
        # agent picks the pipeline from the registry. Without
        # task_text there is nothing to run.
        if not session.get("task_text"):
            logger.error(
                "queue: session %s has no analysis_yaml and no task_text — marking failed",
                session_id,
            )
            store.update_status(session_id, "failed")
            return True
        try:
            service.start_session(session_id)
        except (ValueError, KeyError) as exc:
            logger.error("queue: cannot start session %s: %s", session_id, exc)
            store.update_status(session_id, "failed")
        return True
    try:
        analysis = AnalysisSpec.model_validate(yaml.safe_load(stored_yaml))
    except (yaml.YAMLError, ValidationError) as exc:
        logger.error("queue: session %s has invalid analysis_yaml: %s", session_id, exc)
        store.update_status(session_id, "failed")
        return True
    try:
        service.start_session(session_id, analysis)
    except (ValueError, KeyError) as exc:
        # Fail fast (§2.5): pipeline/reference missing from the registries
        # (ValueError / KeyError), agent path without task_text — the
        # single automatic retry already happened inside the run (WP4
        # self-healing), so no re-enqueue (§9.2).
        logger.error("queue: cannot start session %s: %s", session_id, exc)
        store.update_status(session_id, "failed")
    return True


def _recover_running_sessions(service: SessionRunnerService) -> None:
    """Re-drive sessions left ``running`` by a previous process (startup hook).

    :meth:`SessionStore.dequeue` commits ``pending → running`` before the
    worker launches the graph. If the process dies in that window, the queue
    row is gone and nothing would ever re-drive the session — each crash would
    permanently consume a concurrency slot. The API lifespan already calls
    :meth:`SessionRunnerService.resume_running_sessions`; the worker must do
    the same so a bare ``loom worker`` recovers too.

    Recovery is best-effort: a service without the hook (test doubles) is
    skipped, and any failure is logged and swallowed so a broken recovery
    never prevents the worker from draining the queue.
    """
    resume = getattr(service, "resume_running_sessions", None)
    if not callable(resume):
        logger.debug("queue worker: service has no resume_running_sessions hook — skipping")
        return
    try:
        resumed = resume()
    except Exception:
        logger.exception("queue worker: startup recovery failed — continuing")
        return
    if resumed:
        logger.info(
            "queue worker: re-drove %d running session(s) from a previous process: %s",
            len(resumed),
            resumed,
        )
    else:
        logger.debug("queue worker: no running sessions to re-drive")


def _expire_stale_pending(service: SessionRunnerService) -> None:
    """Close the HITL gates the operator left past the timeout (best-effort).

    A gate nobody answers would otherwise park its session in ``waiting_hitl``
    forever. A service without the hook (test doubles) is skipped and any
    failure is logged and swallowed: an expired gate must never stop the queue.
    """
    expire = getattr(service, "expire_stale_pending", None)
    if not callable(expire):
        logger.debug("queue worker: service has no expire_stale_pending hook — skipping")
        return
    try:
        expired = expire()
    except Exception:
        logger.exception("queue worker: approval-timeout sweep failed — continuing")
        return
    if expired:
        logger.warning("queue worker: expired %d stale HITL gate(s): %s", len(expired), expired)


def _sweep_stalled_sessions(service: SessionRunnerService) -> None:
    """Re-drive sessions whose execution lease lapsed (P1-2, best-effort).

    A process killed between its lease claim and the terminal status leaves the
    session ``running`` with a lease that outlives it. The startup recovery runs
    once, immediately -- while that lease is still live -- so without this retry
    the session would stay ``running`` forever (no terminal status, a permanently
    occupied concurrency slot, a blocked delete). A live lease of any owner is
    never touched: the store query only returns lapsed ones.

    A service without the hook (test doubles) is skipped and any failure is logged
    and swallowed: a broken recovery must never stop the queue.
    """
    sweep = getattr(service, "sweep_stalled_sessions", None)
    if not callable(sweep):
        logger.debug("queue worker: service has no sweep_stalled_sessions hook — skipping")
        return
    try:
        resumed = sweep()
    except Exception:
        logger.exception("queue worker: recovery sweep failed — continuing")
        return
    if resumed:
        logger.info("queue worker: re-drove %d stalled session(s): %s", len(resumed), resumed)


def worker_loop(
    store: SessionStore,
    service: SessionRunnerService,
    config: LoomConfig,
    *,
    stop_event: threading.Event | None = None,
    interval_s: float = DEFAULT_INTERVAL_S,
) -> None:
    """Poll the queue and dispatch sessions until the stop event is set (§9.2).

    Args:
        store: Durable session store (§11).
        service: Session runner service (WP2).
        config: Loom configuration (§9.2).
        stop_event: Set to stop the loop; ``None`` → an internal event that
            never fires (the loop runs until the process dies).
        interval_s: Sleep between idle polls; a dispatch attempt that consumed
            a queue entry does not sleep (drain as fast as slots allow).

    Before the first poll, sessions left ``running`` by a previous process
    (crash after the atomic claim, before dispatch) are re-driven via the same
    recovery the API lifespan uses. Recovery never raises (log + continue).

    That startup pass cannot adopt a session whose dead process still holds its
    execution lease (the lease lives for EXECUTION_LEASE_TTL_S after the crash),
    so the loop also retries every RECOVERY_SWEEP_INTERVAL_S. The first retry is
    one interval after the startup pass, not immediately: both would submit a
    drive for the same session and the later submit would replace the future of
    the drive already running.

    Completion is handled by the runner service itself: it flips the session
    status to ``done``/``failed`` (or parks it in ``waiting_hitl``, §4), which
    frees a concurrency slot on the next poll. A dispatch error is logged and
    the loop continues — a transient store failure must not kill the worker
    (background-thread policy: log + keep serving; the failed iteration is
    terminated).

    """
    _recover_running_sessions(service)
    stop = stop_event if stop_event is not None else threading.Event()
    # The first iteration sweeps immediately (a restart must not leave a stale
    # gate behind for another interval), then at most every few seconds.
    next_sweep = 0.0
    # The recovery retry starts one interval later: the startup pass above just
    # ran, and a second submit for the same session would replace its future.
    next_recovery = time.monotonic() + RECOVERY_SWEEP_INTERVAL_S
    while not stop.is_set():
        if time.monotonic() >= next_sweep:
            _expire_stale_pending(service)
            next_sweep = time.monotonic() + APPROVAL_SWEEP_INTERVAL_S
        if time.monotonic() >= next_recovery:
            _sweep_stalled_sessions(service)
            next_recovery = time.monotonic() + RECOVERY_SWEEP_INTERVAL_S
        try:
            dispatched = run_once(store, service, config)
        except Exception:
            logger.exception("queue worker: dispatch attempt failed — continuing")
            dispatched = False
        if not dispatched:
            stop.wait(interval_s)


def start_worker_thread(
    store: SessionStore,
    service: SessionRunnerService,
    config: LoomConfig,
    *,
    interval_s: float = DEFAULT_INTERVAL_S,
) -> tuple[threading.Thread, threading.Event]:
    """Start the queue worker in a daemon thread (``loom serve``, §9.2).

    Args:
        store: Durable session store (§11).
        service: Session runner service (WP2).
        config: Loom configuration (§9.2).
        interval_s: Polling interval for idle cycles.

    Returns:
        ``(thread, stop_event)`` — set the event and ``join`` the thread on
        shutdown; queued sessions stay queued (§13.1 resume on next start).

    """
    stop_event = threading.Event()
    thread = threading.Thread(
        target=worker_loop,
        args=(store, service, config),
        kwargs={"stop_event": stop_event, "interval_s": interval_s},
        name="loom-queue-worker",
        daemon=True,
    )
    thread.start()
    return thread, stop_event
