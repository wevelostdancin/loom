"""WP4 tests: the OOM strategy, the intervention log, healing loop limits.

Covers plan §2 WP4 acceptance: a memory kill selects the only deterministic
strategy; an unrecognised (semantic) failure selects none and the structured
payload says ``unknown`` honestly; OOM raises resources (before/after in the
Intervention); intervention limit (2) → agent retry → waiting_hitl
(manual_review); InterventionType classification; integration — a failing
session logs interventions into the state and publishes ``intervention``
events on the SSE stream.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from loom import events as events_module
from loom.core.config import LoomConfig, NextflowConfig
from loom.execution.ledger import RunLedger
from loom.execution.service import PlanService
from loom.healing.interventions import Intervention, InterventionType
from loom.healing.strategies import (
    DEFAULT_STRATEGIES,
    FailureContext,
    OOMStrategy,
    build_failure_context,
    build_failure_observation,
    build_failure_payload,
    match_strategy,
)
from loom.registry.loader import AnalysisSpec, PipelineSpec
from loom.runner.nextflow import PipelineRunRequest
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService
from loom.store import SessionStore
from tests.conftest import FakeLLM
from tests.test_runner_service import wait_for_status

#: Safety deadline for the SSE stream test: the session under test finishes
#: in well under a second, so anything beyond this means the stream would
#: hang — fail fast instead (heartbeats keep chunks flowing, so the deadline
#: is always checked).
_SSE_TIMEOUT_S = 30.0

# --- fixtures -----------------------------------------------------------------


def make_pipeline_spec(resources: dict | None = None) -> PipelineSpec:
    """Minimal in-memory pipeline.yaml spec (rnaseq-de-rice shape)."""
    data: dict = {
        "schema_version": 1,
        "name": "rnaseq-de-rice",
        "version": "1.0.0",
        "description": "test pipeline",
        "analysis_type": "rnaseq_de",
        "organism_scope": ["Oryza_sativa"],
        "input_types": ["fastq"],
        "reference_required": True,
        "nextflow": {"pipeline": "nf-core/rnaseq", "revision": "3.14.0"},
        "thresholds": {"overlap_de_genes": 0.8},
        "expected_outputs": [{"name": "de_table", "path": "results/de.tsv", "format": "tsv"}],
    }
    if resources is not None:
        data["resources"] = resources
    return PipelineSpec.model_validate(data)


def make_request(resources: dict | None = None) -> PipelineRunRequest:
    """Run request with an optional resources block."""
    return PipelineRunRequest(
        pipeline=make_pipeline_spec(resources),
        params={"contrast": "stress_vs_control"},
        inputs={"fastq_dir": "/data/raw/"},
        reference=None,
        session_id="sess-heal",
    )


def make_failure(
    exit_code: int | None = None, tail: str = "", trace: list | None = None
) -> FailureContext:
    return FailureContext(exit_code=exit_code, stderr_tail=tail, trace_events=trace or [])


#: A trace row the failure context parses (the healed node reads trace.txt).
TRACE_TSV = (
    "task_id\tprocess\ttag\tstatus\t%cpu\tpeak_rss_mib\ttime\n"
    "1\tNFCORE_RNASEQ:FASTQC\tsample\tFAILED\t0.0\t512 MB\t0:00:10\n"
)


# --- strategy selection ---------------------------------------------------------


class TestStrategySelection:
    @pytest.mark.parametrize(
        ("exit_code", "tail"),
        [
            (137, ""),  # SIGKILL after the OOM killer
            (104, ""),  # Nextflow's own kill of a task over its resource limit
            (1, "Killed"),
            (1, "process killed by OOM killer"),
            (1, "Cannot allocate memory"),
            (1, "java.lang.OutOfMemoryError: Java heap space"),
        ],
    )
    def test_oom_patterns(self, exit_code: int, tail: str) -> None:
        assert isinstance(match_strategy(make_failure(exit_code, tail)), OOMStrategy)

    @pytest.mark.parametrize(
        "tail",
        [
            # Semantic classes: a log tail does not prove the fix, so the agent
            # reads the structured failure and decides (T10b).
            "Reference not found: /refs/genome.fa",
            "bwa index not found",
            "Sequence name 'chr1' not found in the sequence dictionary",
            "too few reads after trimming",
            "version mismatch: tool 1.2 vs workflow 2.0",
            # The T4 false positive the bare word "index" once produced.
            "column index out of range",
            "some random failure",
        ],
    )
    def test_semantic_failures_match_no_strategy(self, tail: str) -> None:
        assert match_strategy(make_failure(1, tail)) is None

    def test_unrecognised_failure_matches_nothing(self) -> None:
        assert match_strategy(make_failure(None, "")) is None

    def test_default_strategies_order(self) -> None:
        assert [type(strategy) for strategy in DEFAULT_STRATEGIES] == [OOMStrategy]


# --- strategies: apply() ----------------------------------------------------------


class TestOOMStrategy:
    def test_apply_doubles_resources_without_mutating_input(self) -> None:
        request = make_request({"cpus": 8, "memory_gb": 32})
        healed = OOMStrategy().apply(request)

        assert healed.pipeline.resources.cpus == 8
        assert healed.pipeline.resources.memory_gb == 64
        # The input request is never mutated (WP4 contract).
        assert request.pipeline.resources.cpus == 8
        assert request.pipeline.resources.memory_gb == 32

    def test_apply_caps_memory_at_max(self) -> None:
        healed = OOMStrategy().apply(make_request({"cpus": 2, "memory_gb": 48}))
        assert healed.pipeline.resources.cpus == 2
        assert healed.pipeline.resources.memory_gb == 64

    def test_apply_without_resources_sets_baseline(self) -> None:
        healed = OOMStrategy().apply(make_request(None))
        assert healed.pipeline.resources is not None
        assert healed.pipeline.resources.cpus == 1
        assert healed.pipeline.resources.memory_gb == 4


class TestInterventionClassification:
    def test_intervention_type_values(self) -> None:
        assert InterventionType.INFRASTRUCTURAL.value == "infrastructural"
        assert InterventionType.COSMETIC.value == "cosmetic"
        assert InterventionType.PARAMETRIC.value == "parametric"
        assert InterventionType.STRUCTURAL.value == "structural"

    def test_builtin_strategy_classification(self) -> None:
        # §2.6: only a parametric change lowers the verdict. No built-in
        # strategy is parametric any more — a parameter change is the agent's
        # proposal, classified where it is reviewed, not guessed from a log.
        types = {strategy.name: strategy.intervention_type for strategy in DEFAULT_STRATEGIES}
        assert types == {"oom": InterventionType.INFRASTRUCTURAL}

    def test_intervention_as_dict(self) -> None:
        record = Intervention(
            type=InterventionType.INFRASTRUCTURAL,
            strategy="oom",
            before={"resources": {"memory_gb": 32}},
            after={"resources": {"memory_gb": 64}},
        )
        data = record.as_dict()
        assert data["type"] == "infrastructural"
        assert data["strategy"] == "oom"
        assert data["before"] == {"resources": {"memory_gb": 32}}
        assert data["after"] == {"resources": {"memory_gb": 64}}
        assert data["timestamp"]  # ISO timestamp filled


# --- failure context --------------------------------------------------------------


class TestFailureContext:
    def test_build_from_work_dir(self, tmp_path: Path) -> None:
        (tmp_path / "runner.log").write_text("x" * 9000 + "Killed\n", encoding="utf-8")
        (tmp_path / "trace.txt").write_text(TRACE_TSV, encoding="utf-8")

        failure = build_failure_context(tmp_path, 137)

        assert failure.exit_code == 137
        assert len(failure.stderr_tail) <= 4096
        assert failure.stderr_tail.endswith("Killed\n")
        assert len(failure.trace_events) == 1
        assert failure.trace_events[0].status == "FAILED"

    def test_missing_artifacts(self, tmp_path: Path) -> None:
        failure = build_failure_context(tmp_path, 1)
        assert failure.stderr_tail == ""
        assert failure.trace_events == []


# --- the single-pipeline node heals through a repair revision (6b) --------------------

#: The analysis the healing node tests run: no reference, real (empty) inputs.
HEAL_ANALYSIS = """\
schema_version: 1
pipeline: rnaseq-de-rice
session: sess-heal
inputs: {}
parameters: {}
follow_up: null
"""

#: The registry manifest of the healing pipeline (8 cpus / 32 GB, one output).
HEAL_PIPELINE = {
    "schema_version": 1,
    "name": "rnaseq-de-rice",
    "version": "1.0.0",
    "description": "test pipeline",
    "analysis_type": "rnaseq_de",
    "organism_scope": ["Oryza_sativa"],
    "input_types": ["fastq"],
    "reference_required": False,
    "nextflow": {"pipeline": "nf-core/rnaseq", "revision": "3.14.0"},
    "parameters": [],
    "thresholds": {"overlap_de_genes": 0.8},
    "expected_outputs": [{"name": "de_table", "path": "results/de.tsv", "format": "tsv"}],
    "resources": {"cpus": 8, "memory_gb": 32},
}


class FakeHealingStepRunner:
    """StepRunner writing a failure log into the attempt work dir (WP4).

    Fails while `fail_times` is not exhausted (None = always fail), then
    succeeds. Records every launch. The log text and the exit code decide the
    healing strategy that matches, so a test can drive any failure class.
    """

    LOG_TEXT = "Error: Cannot allocate memory\nKilled\n"

    TRACE_TSV = (
        "task_id\tprocess\ttag\tstatus\t%cpu\tpeak_rss_mib\ttime\n"
        "1\tNFCORE_RNASEQ:FASTQC\tsample\tFAILED\t0.0\t512 MB\t0:00:10\n"
    )

    def __init__(
        self,
        fail_times: int | None = None,
        *,
        log_text: str | None = None,
        exit_code: int = 137,
    ) -> None:
        self.calls: list[dict] = []
        self.fail_times = fail_times
        self.log_text = log_text if log_text is not None else self.LOG_TEXT
        self.exit_code = exit_code

    def run(self, step, inputs, token, *, run_id, work_dir):
        from loom.execution.executor import StepExecution
        from loom.execution.models import RunState

        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        self.calls.append({"run_id": run_id, "kind": step.kind})
        (work_dir / "runner.log").write_text(self.log_text, encoding="utf-8")
        (work_dir / "trace.txt").write_text(self.TRACE_TSV, encoding="utf-8")
        failed = self.fail_times is None or len(self.calls) <= self.fail_times
        if failed:
            return StepExecution(
                state=RunState.FAILED,
                exit_code=self.exit_code,
                work_dir=work_dir,
                error_code="runner_failed",
                error="the pipeline was killed",
            )
        target = work_dir / "results" / "de.tsv"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("gene\tlog2fc\nGENE1\t1.0\n", encoding="utf-8")
        return StepExecution(state=RunState.SUCCEEDED, exit_code=0, work_dir=work_dir, pid=4242)


def healing_registry(tmp_path: Path, manifest: dict | None = None):
    """A one-pipeline registry with the healing manifest."""
    from loom.registry.index import RegistryIndex

    root = tmp_path / "pipelines"
    directory = root / "rnaseq-de-rice"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "pipeline.yaml").write_text(
        yaml.safe_dump(manifest or HEAL_PIPELINE), encoding="utf-8"
    )
    return RegistryIndex(root)


def healing_session(
    tmp_path: Path,
    runner: FakeHealingStepRunner,
    *,
    session: str,
    manifest: dict | None = None,
):
    """The manifest session driven on the one plan path over a tmp registry."""
    registry = healing_registry(tmp_path, manifest)
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        registry_path=str(registry.path),
        artifact_root=str(tmp_path / "runs"),
        data_roots=[str(data)],
        nextflow=NextflowConfig(work_dir=str(tmp_path / "work")),
    )
    store = SessionStore(config.db_path)
    service = SessionRunnerService(
        store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>done</solution>")]),
        step_runner=runner,
    )
    analysis = AnalysisSpec.model_validate(yaml.safe_load(HEAL_ANALYSIS))
    store.create_session(
        session, source="interactive", analysis_yaml=HEAL_ANALYSIS, data_dir=str(data)
    )
    service.start_session(session, analysis)
    return config, store, service, session


def active_plan(service: SessionRunnerService, session_id: str) -> PlanService:
    """The plan revision the session last activated (the repair, after healing)."""
    return service.recovery_plan_service(session_id)


def interventions_of(service: SessionRunnerService, session_id: str) -> list[dict]:
    """The durable intervention log published on the event stream."""
    return [
        event.payload for event in service.events.replay(session_id) if event.kind == "intervention"
    ]


def pending_content(store: SessionStore, session_id: str) -> dict:
    """The parsed content of the session's HITL row."""
    pending = store.get_pending(session_id)
    assert pending is not None
    return json.loads(pending["content"])


def ledger_records(store: SessionStore, session_id: str):
    """Every write-ahead run of the session, oldest first."""
    return RunLedger(store, owner_instance_id="probe", boot_id="probe").runs_for_session(session_id)


# --- structured failure observation (plan §1.2) ---------------------------------------


class TestFailureObservation:
    """Plan §1.2: the failure observation is compact JSON with no raw log text."""

    def test_json_parses_and_carries_no_log_text(self, tmp_path: Path) -> None:
        log_text = "Error: Cannot allocate memory\nKilled\n" + "x" * 5000
        (tmp_path / "runner.log").write_text(log_text, encoding="utf-8")
        failure = build_failure_context(tmp_path, 137)
        interventions = [
            {"type": "infrastructural", "strategy": "oom", "before": {}, "after": {"m": 64}}
        ]

        observation = build_failure_observation(failure, tmp_path, interventions)

        payload = json.loads(observation)  # valid JSON
        assert payload["type"] == "pipeline_failure"
        assert payload["error_class"] == "oom"  # derived via match_strategy
        assert payload["exit_code"] == 137
        assert payload["interventions"] == [{"strategy": "oom", "action": {"m": 64}}]
        assert payload["suggested_next"] == "manual_review"
        assert payload["raw_log_path"] == str(tmp_path / "runner.log")
        # No raw log content in the observation — the log stays on disk.
        assert "Cannot allocate memory" not in observation
        assert "Killed" not in observation
        assert "x" * 100 not in observation
        # Single line, compact (~200 tokens budget).
        assert "\n" not in observation
        assert len(observation) < 2000

    def test_unknown_error_class_without_matching_strategy(self, tmp_path: Path) -> None:
        """A semantic failure has no strategy, and the payload says so."""
        (tmp_path / "runner.log").write_text(
            "ERROR: samplesheet column 'sample' is missing\n", encoding="utf-8"
        )
        failure = build_failure_context(tmp_path, 1)

        assert match_strategy(failure) is None
        payload = build_failure_payload(failure, tmp_path, [])
        assert payload["error_class"] == "unknown"
        assert payload["interventions"] == []
        assert payload["suggested_next"] == "manual_review"
        # The agent gets the log's path, not a guessed strategy name.
        assert payload["raw_log_path"] == str(tmp_path / "runner.log")
        assert json.loads(build_failure_observation(failure, tmp_path, [])) == payload

    @pytest.mark.slow
    def test_the_review_carries_the_json_failure_without_log_text(self, tmp_path: Path) -> None:
        """Integration: the manual-review content carries the JSON observation only."""
        runner = FakeHealingStepRunner()  # always fails with OOM
        _config, store, _service, session_id = healing_session(
            tmp_path, runner, session="sess-fail-obs"
        )

        assert wait_for_status(store, session_id, {"waiting_hitl"}) == "waiting_hitl"
        failure = pending_content(store, session_id)["failure"]
        assert failure["type"] == "pipeline_failure"
        assert failure["error_class"] == "oom"
        assert failure["exit_code"] == 137
        assert failure["suggested_next"] == "manual_review"
        # The raw log tail text is absent from the structured observation; the
        # human's review card may still quote the tail under its own key.
        rendered = json.dumps(failure)
        assert "Cannot allocate memory" not in rendered
        assert "Killed" not in rendered


# --- integration: the durable event stream keeps the intervention log -----------------


class TestRunState:
    @pytest.mark.slow
    def test_the_drive_accumulates_interventions(self, tmp_path: Path) -> None:
        runner = FakeHealingStepRunner()  # always fails with OOM
        _config, store, service, session_id = healing_session(
            tmp_path, runner, session="sess-heal-unit"
        )

        assert wait_for_status(store, session_id, {"waiting_hitl"}) == "waiting_hitl"
        # Two repair revisions, each one a new immutable plan revision.
        assert [call["kind"] for call in runner.calls] == ["pipeline", "repair", "repair"]
        records = interventions_of(service, session_id)
        assert len(records) == 2
        assert records[0]["strategy"] == "oom"
        # The repair revision carries the raised memory request, so the
        # intervention says the change was applied — not just intended.
        assert records[0]["after"]["applied"] is True
        assert records[0]["after"]["resources"]["memory_gb"] > 1
        content = pending_content(store, session_id)
        assert content["exit_code"] == 137
        assert content["interventions"] == records
        repair = active_plan(service, session_id).active()
        assert repair is not None and repair.created_by == "repair"

    def test_a_successful_run_reaches_done_with_exit_zero(self, tmp_path: Path) -> None:
        runner = FakeHealingStepRunner(fail_times=0)  # succeeds on the first launch
        _config, store, _service, session_id = healing_session(
            tmp_path, runner, session="sess-run-obs"
        )

        assert wait_for_status(store, session_id, {"done", "failed"}) == "done"
        assert store.get_pending(session_id) is None
        records = ledger_records(store, session_id)
        assert [record.exit_code for record in records] == [0]

    @pytest.mark.slow
    def test_the_failure_observation_lands_once(self, tmp_path: Path) -> None:
        """T11.3: the failure text lands once, however many attempts failed.

        The repair-revision loop launches the step three times (the first
        attempt plus two repairs); the contract this test pins — one failure
        observation, never a duplicate — is unchanged.
        """
        runner = FakeHealingStepRunner()  # always fails with OOM → identical log tail
        _config, store, service, session_id = healing_session(
            tmp_path, runner, session="sess-retry-dedup"
        )

        assert wait_for_status(store, session_id, {"waiting_hitl"}) == "waiting_hitl"
        assert len(interventions_of(service, session_id)) == 2
        assert "failure" in pending_content(store, session_id)
        assert len(runner.calls) == 3

    @pytest.mark.slow
    def test_successful_heal_leaves_no_failure_state(self, tmp_path: Path) -> None:
        """A healed run ends done: no pending gate, no error frame."""
        runner = FakeHealingStepRunner(fail_times=1)
        _config, store, service, session_id = healing_session(
            tmp_path, runner, session="sess-heal-reset"
        )

        assert wait_for_status(store, session_id, {"done", "failed"}) == "done"
        assert store.get_pending(session_id) is None
        assert [event for event in service.events.replay(session_id) if event.kind == "error"] == []

    @pytest.mark.slow
    def test_a_still_failing_run_keeps_the_failure_visible(self, tmp_path: Path) -> None:
        """A run that never healed is not reported as done."""
        runner = FakeHealingStepRunner()  # always fails with OOM
        _config, store, _service, session_id = healing_session(
            tmp_path, runner, session="sess-heal-nofail"
        )

        assert wait_for_status(store, session_id, {"waiting_hitl"}) == "waiting_hitl"
        assert pending_content(store, session_id)["exit_code"] == 137


# --- the repair revision carries the strategy delta (not just a marker) ---------------


class TestAppliedOOMDelta:
    """A repair revision carries the strategy delta, not just an intention."""

    @pytest.mark.slow
    def test_an_oom_repair_carries_the_raised_memory(self, tmp_path: Path) -> None:
        runner = FakeHealingStepRunner(fail_times=1)  # OOM once, then succeeds
        _config, store, service, session_id = healing_session(
            tmp_path, runner, session="sess-oom-delta"
        )

        assert wait_for_status(store, session_id, {"done", "failed"}) == "done"
        repair = active_plan(service, session_id).active()
        assert repair is not None and repair.created_by == "repair"
        step = repair.steps[0]
        assert step.kind == "repair"
        # The manifest declares 32 GB, so the repair asks for double.
        assert step.resources.memory_gb == 64
        assert step.params == {}
        assert step.pre_commands == ()
        record = interventions_of(service, session_id)[0]
        assert record["strategy"] == "oom"
        assert record["before"]["resources"]["memory_gb"] == 32
        assert record["after"]["resources"]["memory_gb"] == 64
        assert record["after"]["applied"] is True

    def test_a_semantic_failure_gets_no_repair_and_no_intervention(self, tmp_path: Path) -> None:
        """No deterministic remedy: no repair revision, no invented record."""
        runner = FakeHealingStepRunner(
            fail_times=1,
            log_text="ERROR: adapter longer than the reads\n",
            exit_code=1,
        )
        _config, store, service, session_id = healing_session(
            tmp_path, runner, session="sess-agent-owns"
        )

        assert wait_for_status(store, session_id, {"failed", "done"}) == "failed"
        assert [call["kind"] for call in runner.calls] == ["pipeline"]
        assert interventions_of(service, session_id) == []
        assert store.get_pending(session_id) is None


# --- integration: session lifecycle --------------------------------------------------


class TestHealingSession:
    def _make_service(self, tmp_path, runner: FakeHealingStepRunner):
        from loom.core.config import LoomConfig

        registry = healing_registry(tmp_path)
        data = tmp_path / "data"
        data.mkdir(exist_ok=True)
        config = LoomConfig(
            db_path=str(tmp_path / "loom.db"),
            registry_path=str(registry.path),
            artifact_root=str(tmp_path / "runs"),
            data_roots=[str(data)],
            nextflow=NextflowConfig(work_dir=str(tmp_path / "work")),
        )
        store = SessionStore(config.db_path)
        llm = FakeLLM([AIMessage(content="<solution>done</solution>")])
        service = SessionRunnerService(store, config, llm=llm, step_runner=runner)
        analysis = AnalysisSpec.model_validate(yaml.safe_load(HEAL_ANALYSIS))
        return config, store, service, analysis, data

    @pytest.mark.slow
    def test_intervention_limit_then_waiting_hitl_manual_review(self, tmp_path) -> None:
        """2 repair revisions exhausted → waiting_hitl (manual_review)."""
        runner = FakeHealingStepRunner()  # always fails with OOM
        _config, store, service, analysis, data = self._make_service(tmp_path, runner)
        session_id = "sess-heal-limit"
        store.create_session(
            session_id, source="interactive", analysis_yaml=HEAL_ANALYSIS, data_dir=str(data)
        )

        service.start_session(session_id, analysis)
        assert wait_for_status(store, session_id, {"waiting_hitl"}) == "waiting_hitl"

        # 1 first attempt + 2 repair-revision attempts.
        assert [call["kind"] for call in runner.calls] == ["pipeline", "repair", "repair"]

        pending = store.get_pending(session_id)
        assert pending is not None
        assert pending["type"] == "manual_review"
        content = json.loads(pending["content"])
        assert content["exit_code"] == 137
        assert len(content["interventions"]) == 2

        # Intervention log accumulated in the durable event stream (§2.6).
        intervention_events = [
            event for event in service.events.replay(session_id) if event.kind == "intervention"
        ]
        assert len(intervention_events) == 2
        first = intervention_events[0].payload
        assert first["type"] == "infrastructural"
        assert first["strategy"] == "oom"
        assert first["before"]["resources"]["memory_gb"] == 32
        assert first["after"]["resources"]["memory_gb"] == 64

    @pytest.mark.slow
    def test_healed_run_completes_with_intervention_log(self, tmp_path) -> None:
        """OOM heals on the first repair → done, one intervention logged."""
        runner = FakeHealingStepRunner(fail_times=1)
        _config, store, service, analysis, data = self._make_service(tmp_path, runner)
        session_id = "sess-heal-ok"
        store.create_session(
            session_id, source="interactive", analysis_yaml=HEAL_ANALYSIS, data_dir=str(data)
        )

        service.start_session(session_id, analysis)
        assert wait_for_status(store, session_id, {"done"}) == "done"

        assert [call["kind"] for call in runner.calls] == ["pipeline", "repair"]
        intervention_events = [
            event for event in service.events.replay(session_id) if event.kind == "intervention"
        ]
        assert len(intervention_events) == 1
        assert store.get_pending(session_id) is None

    @pytest.mark.slow
    def test_intervention_event_in_sse_stream(self, monkeypatch, tmp_path) -> None:
        """The intervention record is visible in the SSE stream (§8, §2.6).

        The session heals on the first intervention and reaches `done`, so
        the SSE stream ends naturally (the same pattern as the WP3 heartbeat
        test — TestClient cannot cancel an infinite stream).
        """
        runner = FakeHealingStepRunner(fail_times=1)
        config, store, service, analysis, data = self._make_service(tmp_path, runner)
        app = create_app(config, service=service)
        client = TestClient(app)
        session_id = "sess-heal-sse"
        store.create_session(
            session_id, source="interactive", analysis_yaml=HEAL_ANALYSIS, data_dir=str(data)
        )
        # The session must actually RUN: without start_session the status
        # stays `pending`, `is_terminal()` never fires and the SSE
        # generator emits heartbeats forever (the hang this test once had).
        service.start_session(session_id, analysis)

        monkeypatch.setattr(events_module, "HEARTBEAT_INTERVAL_S", 0.05)
        with client.stream("GET", f"/sessions/{session_id}/events") as response:
            assert response.status_code == 200
            assert "text/event-stream" in response.headers["content-type"]
            # No break: the stream ends naturally on the terminal status.
            # Safety timeout: keep-alive chunks arrive every 0.05 s, so if the
            # stream has not ended by the deadline the deadline check fires
            # and the test FAILS instead of hanging the whole pytest run.
            deadline = time.monotonic() + _SSE_TIMEOUT_S
            chunks = []
            for chunk in response.iter_text():
                chunks.append(chunk)
                assert time.monotonic() < deadline, (
                    f"SSE stream did not terminate within {_SSE_TIMEOUT_S}s"
                )
        text = "".join(chunks)
        assert "event: intervention" in text
        assert '"strategy": "oom"' in text
        assert "event: done" in text
        assert wait_for_status(store, session_id, {"done"}) == "done"
