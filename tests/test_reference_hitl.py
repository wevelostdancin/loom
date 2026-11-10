"""WS3: an unpinned reference pauses for manual review instead of erroring.

A pipeline run whose reference `sha256` is still `PLACEHOLDER` raises a
`ValueError` from `check_reference` (loom/runner/params.py). The manifest
runtime must convert exactly that failure into a `manual_review` pause — the
session reaches `waiting_hitl` with the surfaced message and no `error`
event — while every other `ValueError` still fails the session.

The policy is checked before the plan is executed, so an unpinned reference
never reaches the executor (the compiler seals the plan; the runner would
refuse it).
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml
from langchain_core.messages import AIMessage

from loom.core.config import LoomConfig, NextflowConfig
from loom.execution.executor import StepExecution
from loom.execution.ledger import RunLedger
from loom.execution.models import RunState
from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec
from loom.registry.references import PLACEHOLDER_SHA256
from loom.server.runner_service import STATE_FACT, SessionRunnerService
from loom.server.store import SessionStore
from tests.conftest import FakeLLM
from tests.test_healing import HEAL_ANALYSIS, healing_registry
from tests.test_runner_service import wait_for_status

#: Exact message the runtime must surface for an unpinned reference.
UNPINNED_MESSAGE = "reference unpinned — заполните sha256 или выберите agent-only путь"


def write_references(tmp_path: Path, sha256: str) -> Path:
    """The reference registry next to the manifest (one Oryza entry)."""
    path = tmp_path / "references.yaml"
    path.write_text(
        yaml.safe_dump(
            [
                {
                    "organism": "Oryza_sativa",
                    "assembly": "IRGSP-1.0",
                    "source": "Ensembl Plants",
                    "source_release": "release 59",
                    "sha256": sha256,
                    "annotation_quality": "high",
                }
            ]
        ),
        encoding="utf-8",
    )
    return path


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


def analysis_yaml() -> str:
    """The healing manifest plus the 4-key reference identity."""
    return HEAL_ANALYSIS.replace(
        "parameters: {}",
        "parameters: {}\nreference:\n"
        "  organism: Oryza_sativa\n"
        "  assembly: IRGSP-1.0\n"
        "  source: Ensembl Plants\n"
        '  source_release: "release 59"',
    )


class LaunchRecordingRunner:
    """StepRunner that must never be called in the pause tests."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def run(self, step, inputs, token, *, run_id, work_dir) -> StepExecution:
        self.calls.append({"run_id": run_id, "work_dir": str(work_dir)})
        return StepExecution(
            state=RunState.SUCCEEDED, exit_code=0, work_dir=Path(work_dir), pid=4242
        )


def make_service(tmp_path: Path, *, sha256: str = "a" * 64):
    """A session service whose manifest resolves an unpinned/pinned reference."""
    registry = reference_requiring_registry(tmp_path)
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    references = write_references(tmp_path, sha256)
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        registry_path=str(registry.path),
        references_path=str(references),
        artifact_root=str(tmp_path / "runs"),
        data_roots=[str(data)],
        nextflow=NextflowConfig(work_dir=str(tmp_path / "work")),
        explore_requires_pipeline_approval=False,
    )
    store = SessionStore(config.db_path)
    runner = LaunchRecordingRunner()
    service = SessionRunnerService(
        store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>done</solution>")]),
        step_runner=runner,
    )
    return config, store, service, runner, data


def start_session(
    tmp_path: Path,
    *,
    sha256: str = "a" * 64,
    session_id: str = "sess-ref-unpinned",
):
    """Create and drive one manifest session; the manifest dir owns the registry."""
    config, store, service, runner, data = make_service(tmp_path, sha256=sha256)
    manifest = analysis_yaml()
    analysis = AnalysisSpec.model_validate(yaml.safe_load(manifest))
    store.create_session(
        session_id,
        source="interactive",
        analysis_yaml=manifest,
        data_dir=str(data),
        manifest_dir=str(tmp_path),
    )
    service.start_session(session_id, analysis)
    return config, store, service, runner, session_id


def test_the_manifest_pauses_for_manual_review_on_unpinned_reference(tmp_path: Path) -> None:
    """The unpinned-reference failure becomes a pause, not a failed session."""
    _config, store, service, runner, session_id = start_session(tmp_path, sha256=PLACEHOLDER_SHA256)

    assert wait_for_status(store, session_id, {"waiting_hitl", "failed"}) == "waiting_hitl"
    pending = store.get_pending(session_id)
    assert pending is not None
    assert pending["type"] == "manual_review"
    assert json.loads(pending["content"])["message"] == UNPINNED_MESSAGE
    assert runner.calls == []  # the policy pause happens before any launch
    assert [event for event in service.events.replay(session_id) if event.kind == "error"] == []


def test_an_unrelated_value_error_fails_the_session(tmp_path: Path, monkeypatch) -> None:
    """A non-reference ValueError from the execution path is NOT a HITL pause."""
    _config, store, service, runner, session_id = start_session(
        tmp_path, session_id="sess-ref-other"
    )

    def raising_load(self, plan_id, revision):
        raise ValueError("parameter 'contrast': expected str, got int")

    monkeypatch.setattr("loom.execution.service.PlanService.load", raising_load)

    assert wait_for_status(store, session_id, {"waiting_hitl", "failed"}) == "failed"
    assert store.get_pending(session_id) is None
    assert runner.calls == []
    errors = [event.payload for event in service.events.replay(session_id) if event.kind == "error"]
    assert errors and "expected str" in str(errors[-1])


def test_the_manifest_does_not_relaunch_an_interrupted_run(tmp_path: Path) -> None:
    """An open run (a live/unknown process) yields interrupted/HITL, never a launch.

    The write-ahead RunRecord is the evidence and recovery owns adoption, so no
    second process is ever started. The manifest path is driven directly here:
    recovery itself is covered by the restart tests of the session service.
    """
    _config, store, service, runner, data = make_service(tmp_path)
    session_id = "sess-live"
    manifest = analysis_yaml()
    store.create_session(
        session_id,
        source="interactive",
        analysis_yaml=manifest,
        data_dir=str(data),
        manifest_dir=str(tmp_path),
    )
    plan_service = service.recovery_plan_service(session_id)
    plan = plan_service.compile_single("rnaseq-de-rice", inputs={}, params={})
    plan_service.save(plan)
    run_id = "sess-live-20260101T000000-deadbeef"
    store.set_fact(
        session_id,
        STATE_FACT,
        {
            "phase": "prepared",
            "pipeline": "rnaseq-de-rice",
            "params": {},
            "run_id": run_id,
            "work_dir": str(tmp_path / "work" / run_id),
            "active_plan": {"plan_id": plan.plan_id, "revision": plan.revision},
        },
    )
    old_boot = RunLedger(store, owner_instance_id="owner-old", boot_id="boot-old")
    old_boot.prepare(plan, plan.steps[0], 1, tmp_path / "work" / "old")
    store.update_status(session_id, "running")

    service._run_manifest(session_id, store.get_session(session_id), "resume", None, None)

    assert runner.calls == []
    pending = store.get_pending(session_id)
    assert pending is not None
    assert pending["type"] == "manual_review"
    content = json.loads(pending["content"])
    assert content["reason"] == "run_interrupted"


def test_session_reaches_waiting_hitl_without_error_event(tmp_path: Path) -> None:
    """End-to-end: PLACEHOLDER sha256 -> waiting_hitl (manual_review), no error."""
    _config, store, service, runner, session_id = start_session(
        tmp_path, sha256=PLACEHOLDER_SHA256, session_id="sess-ref-unpinned"
    )
    assert wait_for_status(store, session_id, {"waiting_hitl"}) == "waiting_hitl"

    pending = store.get_pending(session_id)
    assert pending is not None
    assert pending["type"] == "manual_review"
    content = json.loads(pending["content"])
    assert content["message"] == UNPINNED_MESSAGE
    assert runner.calls == []

    error_events = [event for event in service.events.replay(session_id) if event.kind == "error"]
    assert error_events == []
