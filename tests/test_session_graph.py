"""Session graph hard-configuration failures (WP1 selector path).

An empty pipeline registry is a configuration error (typo'd
``--registry-path``, a container without ``pipelines/``), not a "no pipeline
fits" verdict: the session must end ``failed`` with an actionable message
instead of silently answering via the code-executing agent path.
"""

from __future__ import annotations

import time

from langchain_core.messages import AIMessage

from loom.core.config import LoomConfig
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore
from tests.conftest import FakeLLM
from tests.support.fake_step_runner import FakeStepRunner
from tests.test_runner_service import executed_nodes

#: Exact actionable message required for the empty-registry configuration error.
EMPTY_REGISTRY_MESSAGE = "pipeline registry is empty — check LOOM_REGISTRY_PATH"


def wait_for_status(
    store: SessionStore, session_id: str, statuses: set[str], timeout: float = 10.0
) -> str:
    """Poll the store until the session reaches one of ``statuses``."""
    deadline = time.time() + timeout
    status = ""
    while time.time() < deadline:
        status = store.get_session(session_id)["status"]
        if status in statuses:
            return status
        time.sleep(0.05)
    raise AssertionError(f"status did not reach {statuses}: last={status!r}")


def test_empty_registry_fails_session_with_actionable_message(tmp_path) -> None:
    """Empty registry → ``failed`` + actionable error, never an agent answer."""
    registry_dir = tmp_path / "pipelines"
    registry_dir.mkdir()
    config = LoomConfig(db_path=str(tmp_path / "loom.db"), registry_path=str(registry_dir))
    store = SessionStore(config.db_path)
    # The classifier must never be reached: a hard configuration error is
    # detected before any LLM call.
    llm = FakeLLM([AIMessage(content='{"pipeline": null, "rationale": "unused"}')])
    runner = FakeStepRunner(trace=True)
    service = SessionRunnerService(store, config, llm=llm, step_runner=runner)
    session_id = "sess-empty-registry"
    # Text-only session → the selector path (analysis.pipeline is None).
    store.create_session(session_id, source="interactive", task_text="compute mean and std")

    service.start_session(session_id)

    assert wait_for_status(store, session_id, {"failed"}) == "failed"
    errors = [event for event in service.events.replay(session_id) if event.kind == "error"]
    assert errors, "the configuration error must be published as an error event"
    assert EMPTY_REGISTRY_MESSAGE in errors[-1].payload["error"]
    assert store.get_pending(session_id) is None  # no HITL pause either
    steps = executed_nodes(service, session_id)
    assert "generate" not in steps  # no agent-only answer
    assert "run_pipeline" not in steps
    assert llm.calls == []  # hard configuration error → no classification call
    assert runner.calls == []
