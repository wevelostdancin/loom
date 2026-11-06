"""WS3: an unpinned reference pauses for manual review instead of erroring.

A pipeline run whose reference `sha256` is still `PLACEHOLDER` raises a
`ValueError` from `check_reference` (loom/runner/params.py). The run node
must convert exactly that failure into a `manual_review` HITL pause — the
session reaches `waiting_hitl` with the surfaced message and no `error`
event — while every other `ValueError` still propagates.

Task 6b: the node checks the reference policy itself, before the plan is
executed, so an unpinned reference never reaches the executor (the compiler
seals the plan; the runner would refuse it).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from langchain_core.messages import AIMessage

from loom.app.session_graph import make_stage_nodes
from loom.core.config import LoomConfig, NextflowConfig
from loom.execution.executor import StepExecution
from loom.execution.models import PlanLimits, RunState
from loom.execution.service import PlanService
from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec
from loom.registry.references import PLACEHOLDER_SHA256, ReferenceEntry
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore
from tests.conftest import FakeLLM
from tests.test_healing import HEAL_ANALYSIS, healing_registry
from tests.test_runner_service import wait_for_status

#: Exact message the run node must surface for an unpinned reference.
UNPINNED_MESSAGE = "reference unpinned — заполните sha256 или выберите agent-only путь"


def make_placeholder_reference() -> ReferenceEntry:
    """Reference entry whose `sha256` is still the PLACEHOLDER stub."""
    return ReferenceEntry(
        organism="Oryza_sativa",
        assembly="IRGSP-1.0",
        source="Ensembl Plants",
        source_release="release 59",
        sha256=PLACEHOLDER_SHA256,
        annotation_quality="high",
    )


def make_pinned_reference() -> ReferenceEntry:
    """A reference whose sha256 is pinned (the policy passes)."""
    return ReferenceEntry(
        organism="Oryza_sativa",
        assembly="IRGSP-1.0",
        source="Ensembl Plants",
        source_release="release 59",
        sha256="a" * 64,
        annotation_quality="high",
    )


def reference_requiring_registry(tmp_path: Path) -> RegistryIndex:
    """The healing pipeline, but one that requires a reference."""
    registry = healing_registry(tmp_path)
    manifest = registry.path / "rnaseq-de-rice" / "pipeline.yaml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace(
            "reference_required: false", "reference_required: true"
        ),
        encoding="utf-8",
    )
    return RegistryIndex(registry.path)


class LaunchRecordingRunner:
    """StepRunner that must never be called in the pause tests."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def run(self, step, inputs, token, *, run_id, work_dir) -> StepExecution:
        self.calls.append({"run_id": run_id, "work_dir": str(work_dir)})
        return StepExecution(
            state=RunState.SUCCEEDED, exit_code=0, work_dir=Path(work_dir), pid=4242
        )


def reference_nodes(tmp_path: Path, runner, *, session: str, reference=None, service=None):
    registry = reference_requiring_registry(tmp_path)
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session(session, source="interactive")
    plan_service = service or PlanService(
        store,
        registry,
        session_id=session,
        workspace=data,
        read_roots=(data, registry.path),
        limits=PlanLimits(max_parallel=1, memory_budget_gb=64.0),
        step_runner=runner,
        base_work_dir=tmp_path / "work",
        owner_instance_id="owner-ref",
        boot_id="boot-ref",
    )
    analysis = AnalysisSpec.model_validate(yaml.safe_load(HEAL_ANALYSIS))
    nodes = make_stage_nodes(
        analysis,
        registry.require_runnable("rnaseq-de-rice"),
        reference,
        NextflowConfig(work_dir=str(tmp_path / "work")),
        session,
        registry=registry,
        plan_service=plan_service,
    )
    state = nodes.prepare_run_fn({"messages": [], "params": {}, "error_count": 0})
    return nodes, state, plan_service


def test_run_node_pauses_for_manual_review_on_unpinned_reference(tmp_path: Path) -> None:
    """The run node converts the unpinned-reference failure into a pause."""
    runner = LaunchRecordingRunner()
    nodes, state, _service = reference_nodes(
        tmp_path, runner, session="sess-ref-unpinned", reference=make_placeholder_reference()
    )

    result = nodes.run_pipeline_fn(state)

    assert result["hitl_pending"]["type"] == "manual_review"
    assert result["hitl_pending"]["content"]["message"] == UNPINNED_MESSAGE
    assert runner.calls == []  # the policy pause happens before any launch


def test_run_node_reraises_unrelated_value_error(tmp_path: Path) -> None:
    """A non-reference ValueError from the execution path is NOT swallowed."""
    nodes, state, service = reference_nodes(
        tmp_path,
        LaunchRecordingRunner(),
        session="sess-ref-other",
        reference=make_pinned_reference(),
    )

    def raising_load(plan_id, revision):
        raise ValueError("parameter 'contrast': expected str, got int")

    service.load = raising_load  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="expected str"):
        nodes.run_pipeline_fn(state)


def test_run_node_does_not_relaunch_an_interrupted_run(tmp_path: Path) -> None:
    """An open run (a live/unknown process) yields interrupted/HITL, never a launch.

    The legacy node raised RuntimeError on a live `nextflow.pid`. Task 6b makes
    the restart an explicit pause: the write-ahead RunRecord is the evidence,
    and Task 8 owns adoption, so no second process is ever started.
    """
    from loom.execution.ledger import RunLedger

    runner = LaunchRecordingRunner()
    nodes, state, service = reference_nodes(
        tmp_path, runner, session="sess-live", reference=make_pinned_reference()
    )
    plan = service.active()
    assert plan is not None
    old_boot = RunLedger(service.store, owner_instance_id="owner-old", boot_id="boot-old")
    old_boot.prepare(plan, plan.steps[0], 1, tmp_path / "work" / "old")

    result = nodes.run_pipeline_fn(state)

    assert runner.calls == []
    assert result["hitl_pending"]["content"]["reason"] == "run_interrupted"


def test_session_reaches_waiting_hitl_without_error_event(tmp_path: Path) -> None:
    """End-to-end: PLACEHOLDER sha256 → waiting_hitl (manual_review), no error."""
    registry = reference_requiring_registry(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        registry_path=str(registry.path),
        artifact_root=str(tmp_path / "runs"),
        data_roots=[str(data)],
        nextflow=NextflowConfig(work_dir=str(tmp_path / "work")),
        explore_requires_pipeline_approval=False,
    )
    store = SessionStore(config.db_path)
    llm = FakeLLM([AIMessage(content="<solution>done</solution>")])
    runner = LaunchRecordingRunner()
    service = SessionRunnerService(store, config, llm=llm, step_runner=runner)
    # The reference registry next to the manifest is the one the service reads.
    (tmp_path / "references.yaml").write_text(
        yaml.safe_dump(
            [
                {
                    "organism": "Oryza_sativa",
                    "assembly": "IRGSP-1.0",
                    "source": "Ensembl Plants",
                    "source_release": "release 59",
                    "sha256": PLACEHOLDER_SHA256,
                    "annotation_quality": "high",
                }
            ]
        ),
        encoding="utf-8",
    )
    analysis_yaml = HEAL_ANALYSIS.replace(
        "parameters: {}",
        "parameters: {}\nreference:\n"
        "  organism: Oryza_sativa\n"
        "  assembly: IRGSP-1.0\n"
        "  source: Ensembl Plants\n"
        '  source_release: "release 59"',
    )
    analysis = AnalysisSpec.model_validate(yaml.safe_load(analysis_yaml))
    session_id = "sess-ref-unpinned"
    store.create_session(
        session_id,
        source="interactive",
        analysis_yaml=analysis_yaml,
        data_dir=str(data),
        manifest_dir=str(tmp_path),
    )

    service.start_session(session_id, analysis)
    assert wait_for_status(store, session_id, {"waiting_hitl"}) == "waiting_hitl"

    pending = store.get_pending(session_id)
    assert pending is not None
    assert pending["type"] == "manual_review"
    content = json.loads(pending["content"])
    assert content["message"] == UNPINNED_MESSAGE
    assert runner.calls == []

    error_events = [event for event in service.events.replay(session_id) if event.kind == "error"]
    assert error_events == []
