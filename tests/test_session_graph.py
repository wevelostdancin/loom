"""Hard-configuration failures of the planned path.

An empty pipeline registry is a configuration error (typo'd
``--registry-path``, a container without ``pipelines/``), not a "no pipeline
fits" verdict: an explicit manifest naming a pipeline that is not there fails
the session with an actionable message, before any launch.
"""

from __future__ import annotations

import time

import pytest
from langchain_core.messages import AIMessage

from loom.core.config import LoomConfig
from loom.queue.worker import run_once
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore
from tests.conftest import FakeLLM
from tests.support.fake_step_runner import FakeStepRunner

#: A manifest naming a pipeline that the empty registry cannot resolve.
MANIFEST = (
    "schema_version: 1\npipeline: rnaseq-de-rice\nsession: s\n"
    "inputs: {}\nparameters: {}\nfollow_up: null\n"
)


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


def make_service(tmp_path):
    registry_dir = tmp_path / "pipelines"
    registry_dir.mkdir()
    config = LoomConfig(db_path=str(tmp_path / "loom.db"), registry_path=str(registry_dir))
    store = SessionStore(config.db_path)
    runner = FakeStepRunner(trace=True)
    service = SessionRunnerService(
        store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>unused</solution>")]),
        step_runner=runner,
    )
    return config, store, service, runner


def test_an_unknown_pipeline_is_an_actionable_error(tmp_path) -> None:
    """The registry miss names the pipeline and the registry root to check."""
    _config, store, service, _runner = make_service(tmp_path)
    store.create_session("sess-empty-registry", source="interactive", analysis_yaml=MANIFEST)

    with pytest.raises(ValueError, match="check LOOM_REGISTRY_PATH") as excinfo:
        service.start_session("sess-empty-registry")

    assert "rnaseq-de-rice" in str(excinfo.value)


def test_the_worker_marks_the_session_failed_without_a_launch(tmp_path) -> None:
    """The queue path turns the configuration error into a failed session."""
    config, store, service, runner = make_service(tmp_path)
    store.create_session("sess-empty-registry", source="interactive", analysis_yaml=MANIFEST)
    store.enqueue("sess-empty-registry", 0)

    assert run_once(store, service, config) is True

    assert wait_for_status(store, "sess-empty-registry", {"failed"}) == "failed"
    assert store.get_pending("sess-empty-registry") is None  # no HITL pause either
    assert runner.calls == []
