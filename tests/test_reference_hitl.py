"""WS3: an unpinned reference pauses for manual review instead of erroring.

A pipeline run whose reference ``sha256`` is still ``PLACEHOLDER`` raises a
``ValueError`` from ``check_reference`` (loom/runner/params.py). The run node
must convert exactly that failure into a ``manual_review`` HITL pause — the
session reaches ``waiting_hitl`` with the surfaced message and no ``error``
event — while every other ``ValueError`` still propagates.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from langchain_core.messages import AIMessage

from loom.core.config import LoomConfig, NextflowConfig
from loom.registry.loader import AnalysisSpec
from loom.registry.references import PLACEHOLDER_SHA256, ReferenceEntry
from loom.runner.params import check_reference
from loom.server.runner_service import RunResult, SessionRunnerService, make_stage_nodes
from loom.server.store import SessionStore
from tests.conftest import FakeLLM
from tests.test_healing import make_pipeline_spec
from tests.test_runner_service import ANALYSIS_YAML, wait_for_status

#: Exact message the run node must surface for an unpinned reference.
UNPINNED_MESSAGE = "reference unpinned — заполните sha256 или выберите agent-only путь"


def make_placeholder_reference() -> ReferenceEntry:
    """Reference entry whose ``sha256`` is still the PLACEHOLDER stub."""
    return ReferenceEntry(
        organism="Oryza_sativa",
        assembly="IRGSP-1.0",
        source="Ensembl Plants",
        source_release="release 59",
        sha256=PLACEHOLDER_SHA256,
        annotation_quality="high",
    )


class ReferenceCheckingRunner:
    """Runner that applies the real reference policy, then succeeds.

    ``check_reference`` raises the genuine unpinned-reference ``ValueError``
    for a PLACEHOLDER sha256 — exactly the failure the run node must convert.
    """

    def __call__(self, request, nextflow_config, *, run_id, work_dir, resume) -> RunResult:
        check_reference(request.pipeline, request.reference)
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        return RunResult(run_id=run_id, work_dir=work_dir, exit_code=0)


def _state(tmp_path: Path) -> dict:
    return {
        "messages": [],
        "run_id": "r1",
        "work_dir": str(tmp_path / "r1"),
        "interventions": None,
    }


def test_run_node_pauses_for_manual_review_on_unpinned_reference(tmp_path: Path) -> None:
    """The run node converts the unpinned-reference ValueError into a pause."""
    analysis = AnalysisSpec.model_validate(yaml.safe_load(ANALYSIS_YAML))
    nodes = make_stage_nodes(
        analysis,
        make_pipeline_spec(),
        make_placeholder_reference(),
        NextflowConfig(work_dir=str(tmp_path)),
        ReferenceCheckingRunner(),
        "sess-ref-unpinned",
    )

    result = nodes.run_pipeline_fn(_state(tmp_path))

    assert result["hitl_pending"]["type"] == "manual_review"
    assert result["hitl_pending"]["content"]["message"] == UNPINNED_MESSAGE


def test_run_node_reraises_unrelated_value_error(tmp_path: Path) -> None:
    """A non-reference ValueError from the runner is NOT swallowed."""
    analysis = AnalysisSpec.model_validate(yaml.safe_load(ANALYSIS_YAML))

    def failing_runner(request, nextflow_config, *, run_id, work_dir, resume) -> RunResult:
        raise ValueError("parameter 'contrast': expected str, got int")

    nodes = make_stage_nodes(
        analysis,
        make_pipeline_spec(),
        make_placeholder_reference(),
        NextflowConfig(work_dir=str(tmp_path)),
        failing_runner,
        "sess-ref-other",
    )

    with pytest.raises(ValueError, match="expected str"):
        nodes.run_pipeline_fn(_state(tmp_path))


def test_run_node_refuses_duplicate_launch_when_a_run_is_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live Nextflow in the work dir must never get a second launcher (13.1)."""
    from loom.app import session_graph

    monkeypatch.setattr(session_graph, "detect_run_state", lambda _work_dir: "live")
    analysis = AnalysisSpec.model_validate(yaml.safe_load(ANALYSIS_YAML))
    calls: list[dict] = []

    def runner(request, nextflow_config, *, run_id, work_dir, resume) -> RunResult:
        calls.append({"run_id": run_id, "resume": resume})
        raise AssertionError("a duplicate launch must never happen")

    nodes = make_stage_nodes(
        analysis,
        make_pipeline_spec(),
        None,
        NextflowConfig(work_dir=str(tmp_path)),
        runner,
        "sess-live",
    )

    with pytest.raises(RuntimeError, match="already running"):
        nodes.run_pipeline_fn(_state(tmp_path))
    assert calls == []


def test_session_reaches_waiting_hitl_without_error_event(tmp_path: Path) -> None:
    """End-to-end: PLACEHOLDER sha256 → waiting_hitl (manual_review), no error."""
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    store = SessionStore(config.db_path)
    llm = FakeLLM([AIMessage(content="<solution>done</solution>")])
    service = SessionRunnerService(store, config, llm=llm, runner_fn=ReferenceCheckingRunner())
    analysis = AnalysisSpec.model_validate(yaml.safe_load(ANALYSIS_YAML))
    session_id = "sess-ref-unpinned"
    store.create_session(session_id, source="interactive", analysis_yaml=ANALYSIS_YAML)

    service.start_session(session_id, analysis)
    assert wait_for_status(store, session_id, {"waiting_hitl"}) == "waiting_hitl"

    pending = store.get_pending(session_id)
    assert pending is not None
    assert pending["type"] == "manual_review"
    content = json.loads(pending["content"])
    assert content["message"] == UNPINNED_MESSAGE

    error_events = [event for event in service.events.replay(session_id) if event.kind == "error"]
    assert error_events == []
