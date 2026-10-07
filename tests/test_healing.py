"""WP4 tests: self-healing strategies, intervention log, healing loop limits.

Covers plan §2 WP4 acceptance: failure patterns → strategy selection; OOM →
resources raised (before/after in the Intervention); intervention limit (2)
→ agent retry → waiting_hitl (manual_review); InterventionType
classification; integration — a failing session logs interventions into the
state and publishes ``intervention`` events on the SSE stream.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from loom.core.config import NextflowConfig
from loom.healing.interventions import Intervention, InterventionType
from loom.healing.orchestration import heal_with_strategies
from loom.healing.strategies import (
    DEFAULT_STRATEGIES,
    FailureContext,
    MissingIndexStrategy,
    OOMStrategy,
    VersionMismatchStrategy,
    build_failure_context,
    build_failure_observation,
    match_strategy,
)
from loom.registry.loader import AnalysisSpec, PipelineSpec
from loom.runner.nextflow import PipelineRunRequest
from loom.server import events as events_module
from loom.server.api import create_app
from loom.server.runner_service import RunResult, SessionRunnerService, make_stage_nodes
from loom.server.store import SessionStore
from tests.conftest import FakeLLM
from tests.test_runner_service import ANALYSIS_YAML, wait_for_status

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
        "thresholds": {"overlap": 0.8},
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


class FakeHealingRunner:
    """Fake launch fn writing an OOM failure log into the work dir (WP4).

    Fails with exit 137 while ``fail_times`` is not exhausted (``None`` =
    always fail), then succeeds. Records every call.
    """

    LOG_TEXT = "Error: Cannot allocate memory\nKilled\n"

    TRACE_TSV = (
        "task_id\tprocess\ttag\tstatus\t%cpu\tpeak_rss_mib\ttime\n"
        "1\tNFCORE_RNASEQ:FASTQC\tsample\tFAILED\t0.0\t512 MB\t0:00:10\n"
    )

    def __init__(self, fail_times: int | None = None) -> None:
        self.calls: list[dict] = []
        self.fail_times = fail_times

    def __call__(self, request, nextflow_config, *, run_id, work_dir, resume) -> RunResult:
        self.calls.append({"run_id": run_id, "resume": resume})
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "nextflow.pid").write_text(str(os.getpid()), encoding="utf-8")
        (work_dir / "runner.log").write_text(self.LOG_TEXT, encoding="utf-8")
        (work_dir / "trace.txt").write_text(self.TRACE_TSV, encoding="utf-8")
        failed = self.fail_times is None or len(self.calls) <= self.fail_times
        return RunResult(run_id=run_id, work_dir=work_dir, exit_code=137 if failed else 0)


# --- strategy selection ---------------------------------------------------------


class TestStrategySelection:
    @pytest.mark.parametrize(
        ("exit_code", "tail"),
        [
            (137, ""),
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
            "Reference not found: /refs/genome",
            "bwa index not found",
            "salmon index missing",
            "index not found: /refs/genome.fa",
            "no such file or directory: /refs/genome.fa",
        ],
    )
    def test_missing_index_patterns(self, tail: str) -> None:
        assert isinstance(match_strategy(make_failure(1, tail)), MissingIndexStrategy)

    def test_index_word_in_unrelated_context_does_not_match(self) -> None:
        """T4: the bare word "index" must not trigger MissingIndexStrategy."""
        assert match_strategy(make_failure(1, "column index out of range")) is None

    @pytest.mark.parametrize(
        "tail",
        ["version mismatch: tool 1.2 vs workflow 2.0", "Unsupported class file version"],
    )
    def test_version_mismatch_patterns(self, tail: str) -> None:
        assert isinstance(match_strategy(make_failure(1, tail)), VersionMismatchStrategy)

    def test_unrecognised_failure_matches_nothing(self) -> None:
        assert match_strategy(make_failure(1, "some random failure")) is None
        assert match_strategy(make_failure(None, "")) is None

    def test_oom_has_priority_over_index(self) -> None:
        failure = make_failure(137, "bwa index not found")
        assert isinstance(match_strategy(failure), OOMStrategy)

    def test_default_strategies_order(self) -> None:
        assert [type(s) for s in DEFAULT_STRATEGIES] == [
            OOMStrategy,
            MissingIndexStrategy,
            VersionMismatchStrategy,
        ]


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


class TestMarkerStrategies:
    def test_missing_index_marks_request(self) -> None:
        request = make_request({"cpus": 4, "memory_gb": 16})
        healed = MissingIndexStrategy().apply(request)
        assert healed.metadata["build_index"] is True
        assert request.metadata == {}  # input not mutated

    def test_version_mismatch_marks_request(self) -> None:
        healed = VersionMismatchStrategy().apply(make_request())
        assert healed.metadata["pin_container_version"] is True


class TestInterventionClassification:
    def test_intervention_type_values(self) -> None:
        assert InterventionType.INFRASTRUCTURAL.value == "infrastructural"
        assert InterventionType.COSMETIC.value == "cosmetic"
        assert InterventionType.PARAMETRIC.value == "parametric"
        assert InterventionType.STRUCTURAL.value == "structural"

    def test_builtin_strategies_are_infrastructural(self) -> None:
        for strategy in DEFAULT_STRATEGIES:
            assert strategy.intervention_type is InterventionType.INFRASTRUCTURAL

    def test_intervention_as_dict(self) -> None:
        record = Intervention(
            type=InterventionType.PARAMETRIC,
            strategy="oom",
            before={"resources": {"memory_gb": 32}},
            after={"resources": {"memory_gb": 16}},
        )
        data = record.as_dict()
        assert data["type"] == "parametric"
        assert data["strategy"] == "oom"
        assert data["before"] == {"resources": {"memory_gb": 32}}
        assert data["after"] == {"resources": {"memory_gb": 16}}
        assert data["timestamp"]  # ISO timestamp filled


# --- failure context --------------------------------------------------------------


class TestFailureContext:
    def test_build_from_work_dir(self, tmp_path: Path) -> None:
        (tmp_path / "runner.log").write_text("x" * 9000 + "Killed\n", encoding="utf-8")
        (tmp_path / "trace.txt").write_text(FakeHealingRunner.TRACE_TSV, encoding="utf-8")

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


# --- healing loop (unit) ------------------------------------------------------------


class TestHealingLoop:
    def test_max_two_interventions_then_agent_retry_slot(self, tmp_path: Path) -> None:
        runner = FakeHealingRunner()  # always fails with OOM
        request = make_request({"cpus": 8, "memory_gb": 32})
        published: list[dict] = []
        work_dir = tmp_path / "run"

        result, _request, interventions, healed = heal_with_strategies(
            request,
            RunResult(run_id="r", work_dir=work_dir, exit_code=137),
            runner,
            NextflowConfig(),
            "r",
            work_dir,
            [],
            published.append,
        )

        assert healed is True
        assert result.exit_code == 137  # still failing after the loop
        assert len(interventions) == 2  # plan §2 WP4: max 2 interventions
        assert len(published) == 2
        assert len(runner.calls) == 2
        assert all(call["resume"] is True for call in runner.calls)
        # before/after recorded per intervention (memory doubled, capped at 64)
        assert interventions[0]["before"]["resources"]["memory_gb"] == 32
        assert interventions[0]["after"]["resources"]["memory_gb"] == 64
        assert interventions[1]["before"]["resources"]["memory_gb"] == 64
        assert interventions[1]["after"]["resources"]["memory_gb"] == 64

    def test_heals_on_first_intervention(self, tmp_path: Path) -> None:
        # The initial failed run is synthetic (not a runner call), so the
        # first healing re-run must already succeed → fail_times=0.
        runner = FakeHealingRunner(fail_times=0)
        work_dir = tmp_path / "run"
        result, _request, interventions, healed = heal_with_strategies(
            make_request({"cpus": 8, "memory_gb": 32}),
            RunResult(run_id="r", work_dir=work_dir, exit_code=137),
            runner,
            NextflowConfig(),
            "r",
            work_dir,
            [],
            None,
        )

        assert healed is True
        assert result.exit_code == 0
        assert len(interventions) == 1
        assert len(runner.calls) == 1

    def test_unrecognised_failure_no_interventions(self, tmp_path: Path) -> None:
        class QuietRunner(FakeHealingRunner):
            LOG_TEXT = "some random failure\n"

        runner = QuietRunner()
        work_dir = tmp_path / "run"
        _result, _request, interventions, healed = heal_with_strategies(
            make_request(),
            RunResult(run_id="r", work_dir=work_dir, exit_code=1),
            runner,
            NextflowConfig(),
            "r",
            work_dir,
            [],
            None,
        )

        assert healed is False
        assert interventions == []
        assert len(runner.calls) == 0  # no re-runs without a matching strategy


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
        (tmp_path / "runner.log").write_text("some random failure\n", encoding="utf-8")
        failure = build_failure_context(tmp_path, 1)

        payload = json.loads(build_failure_observation(failure, tmp_path, []))

        assert payload["error_class"] == "unknown"
        assert payload["interventions"] == []

    def test_run_node_failure_message_is_json_without_log_tail(self, tmp_path: Path) -> None:
        """Integration: the message history carries the JSON observation only."""
        analysis = AnalysisSpec.model_validate(
            {
                "schema_version": 1,
                "pipeline": "rnaseq-de-rice",
                "session": "sess-fail-obs",
                "inputs": {"fastq_dir": "/data/raw/"},
                "parameters": {},
            }
        )
        runner = FakeHealingRunner()  # always fails with OOM
        nodes = make_stage_nodes(
            analysis,
            make_pipeline_spec({"cpus": 8, "memory_gb": 32}),
            None,
            NextflowConfig(work_dir=str(tmp_path)),
            runner,
            "sess-fail-obs",
        )
        state = {
            "messages": [],
            "run_id": "r1",
            "work_dir": str(tmp_path / "r1"),
            "interventions": None,
        }

        result = nodes.run_pipeline_fn(state)

        failure_messages = [
            str(m.content)
            for m in result["messages"]
            if '"type": "pipeline_failure"' in str(m.content)
        ]
        assert failure_messages, "the JSON failure observation must reach the messages"
        for message in failure_messages:
            # Plan §2.1: the failure observation is a <observation>-wrapped
            # JSON StageResult with the §1.2 payload inside `summary`.
            assert message.startswith("<observation>")
            body = json.loads(
                message.removeprefix("<observation>").removesuffix("</observation>")
            )
            assert body["stage"] == "run"
            assert body["status"] == "failed"
            assert body["summary"]["error_class"] == "oom"
        # The raw log tail text is absent from ALL messages.
        all_contents = [str(m.content) for m in result["messages"]]
        assert not any("Cannot allocate memory" in c for c in all_contents)
        assert not any("Killed" in c for c in all_contents)


# --- integration: run node accumulates interventions in the state -------------------


class TestRunNodeState:
    def test_run_node_accumulates_interventions_in_state(self, tmp_path: Path) -> None:
        analysis = AnalysisSpec.model_validate(
            {
                "schema_version": 1,
                "pipeline": "rnaseq-de-rice",
                "session": "sess-heal-unit",
                "inputs": {"fastq_dir": "/data/raw/"},
                "parameters": {},
            }
        )
        runner = FakeHealingRunner()
        nodes = make_stage_nodes(
            analysis,
            make_pipeline_spec({"cpus": 8, "memory_gb": 32}),
            None,
            NextflowConfig(work_dir=str(tmp_path)),
            runner,
            "sess-heal-unit",
        )
        state = {
            "messages": [],
            "run_id": "r1",
            "work_dir": str(tmp_path / "r1"),
            "interventions": None,
        }

        result = nodes.run_pipeline_fn(state)

        assert len(result["interventions"]) == 2
        assert result["interventions"][0]["strategy"] == "oom"
        assert result["hitl_pending"]["type"] == "manual_review"
        assert result["hitl_pending"]["content"]["interventions"] == result["interventions"]
        assert result["run_result"]["exit_code"] == 137

    def test_run_node_success_observation_is_json_stage_result(self, tmp_path: Path) -> None:
        """Plan §2.1: the run node emits a <observation>-wrapped JSON StageResult."""
        analysis = AnalysisSpec.model_validate(
            {
                "schema_version": 1,
                "pipeline": "rnaseq-de-rice",
                "session": "sess-run-obs",
                "inputs": {"fastq_dir": "/data/raw/"},
                "parameters": {},
            }
        )
        runner = FakeHealingRunner(fail_times=0)  # succeeds on the first launch
        nodes = make_stage_nodes(
            analysis,
            make_pipeline_spec({"cpus": 8, "memory_gb": 32}),
            None,
            NextflowConfig(work_dir=str(tmp_path)),
            runner,
            "sess-run-obs",
        )
        state = {
            "messages": [],
            "run_id": "r1",
            "work_dir": str(tmp_path / "r1"),
            "interventions": None,
        }

        result = nodes.run_pipeline_fn(state)

        last = str(result["messages"][-1].content)
        assert last.startswith("<observation>")
        body = json.loads(last.removeprefix("<observation>").removesuffix("</observation>"))
        assert body["stage"] == "run"
        assert body["status"] == "ok"
        assert body["summary"]["exit_code"] == 0
        assert body["summary"]["run_id"] == "r1"

    def test_agent_retry_appends_failure_message_once(self, tmp_path: Path) -> None:
        """T11.3: with max_agent_retries > 1 the failure text lands once.

        Every retry re-reads the same (unchanged) failure log — the message
        history must not accumulate identical failure texts.
        """
        analysis = AnalysisSpec.model_validate(
            {
                "schema_version": 1,
                "pipeline": "rnaseq-de-rice",
                "session": "sess-retry-dedup",
                "inputs": {"fastq_dir": "/data/raw/"},
                "parameters": {},
            }
        )
        runner = FakeHealingRunner()  # always fails with OOM → identical log tail
        nodes = make_stage_nodes(
            analysis,
            make_pipeline_spec({"cpus": 8, "memory_gb": 32}),
            None,
            NextflowConfig(work_dir=str(tmp_path)),
            runner,
            "sess-retry-dedup",
            max_agent_retries=2,
        )
        state = {
            "messages": [],
            "run_id": "r1",
            "work_dir": str(tmp_path / "r1"),
            "interventions": None,
        }

        result = nodes.run_pipeline_fn(state)

        failure_messages = [
            str(m.content)
            for m in result["messages"]
            if '"type": "pipeline_failure"' in str(m.content)
        ]
        assert len(failure_messages) == 1
        # 1 fresh launch + 2 healing re-runs + 2 agent retries actually ran.
        assert len(runner.calls) == 5

    def test_successful_heal_resets_error_count(self, tmp_path: Path) -> None:
        """Audit №5: a healed run (exit_code=0) resets the error counter."""
        analysis = AnalysisSpec.model_validate(
            {
                "schema_version": 1,
                "pipeline": "rnaseq-de-rice",
                "session": "sess-heal-reset",
                "inputs": {"fastq_dir": "/data/raw/"},
                "parameters": {},
            }
        )
        # The initial failed run is synthetic; fail_times=1 → the second
        # healing re-run succeeds → the run node finishes with exit_code=0.
        runner = FakeHealingRunner(fail_times=1)
        nodes = make_stage_nodes(
            analysis,
            make_pipeline_spec({"cpus": 8, "memory_gb": 32}),
            None,
            NextflowConfig(work_dir=str(tmp_path)),
            runner,
            "sess-heal-reset",
        )
        state = {
            "messages": [],
            "run_id": "r1",
            "work_dir": str(tmp_path / "r1"),
            "interventions": None,
            "error_count": 2,
        }

        result = nodes.run_pipeline_fn(state)

        assert result["run_result"]["exit_code"] == 0
        assert result["error_count"] == 0

    def test_failed_run_keeps_error_count(self, tmp_path: Path) -> None:
        """A still-failing run must not reset the error counter."""
        analysis = AnalysisSpec.model_validate(
            {
                "schema_version": 1,
                "pipeline": "rnaseq-de-rice",
                "session": "sess-heal-nofail",
                "inputs": {"fastq_dir": "/data/raw/"},
                "parameters": {},
            }
        )
        runner = FakeHealingRunner()  # always fails with OOM
        nodes = make_stage_nodes(
            analysis,
            make_pipeline_spec({"cpus": 8, "memory_gb": 32}),
            None,
            NextflowConfig(work_dir=str(tmp_path)),
            runner,
            "sess-heal-nofail",
        )
        state = {
            "messages": [],
            "run_id": "r1",
            "work_dir": str(tmp_path / "r1"),
            "interventions": None,
            "error_count": 2,
        }

        result = nodes.run_pipeline_fn(state)

        assert result["run_result"]["exit_code"] == 137
        assert result["error_count"] == 2


# --- integration: session lifecycle --------------------------------------------------


class TestHealingSession:
    def _make_service(self, tmp_path, runner: FakeHealingRunner):
        from loom.core.config import LoomConfig

        config = LoomConfig(db_path=str(tmp_path / "loom.db"))
        store = SessionStore(config.db_path)
        llm = FakeLLM([AIMessage(content="<solution>done</solution>")])
        service = SessionRunnerService(store, config, llm=llm, runner_fn=runner)
        analysis = AnalysisSpec.model_validate(yaml.safe_load(ANALYSIS_YAML))
        return config, store, service, analysis

    def test_intervention_limit_then_waiting_hitl_manual_review(self, tmp_path) -> None:
        """2 interventions exhausted → agent retry → waiting_hitl (§13.1)."""
        runner = FakeHealingRunner()  # always fails with OOM
        _config, store, service, analysis = self._make_service(tmp_path, runner)
        session_id = "sess-heal-limit"
        store.create_session(session_id, source="interactive", analysis_yaml=ANALYSIS_YAML)

        service.start_session(session_id, analysis)
        assert wait_for_status(store, session_id, {"waiting_hitl"}) == "waiting_hitl"

        # 1 fresh launch + 2 healing re-runs + 1 agent retry, all resumed.
        assert len(runner.calls) == 4
        assert runner.calls[0]["resume"] is False
        assert all(call["resume"] is True for call in runner.calls[1:])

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

    def test_healed_run_completes_with_intervention_log(self, tmp_path) -> None:
        """OOM heals on the first intervention → done, one intervention logged."""
        runner = FakeHealingRunner(fail_times=1)
        _config, store, service, analysis = self._make_service(tmp_path, runner)
        session_id = "sess-heal-ok"
        store.create_session(session_id, source="interactive", analysis_yaml=ANALYSIS_YAML)

        service.start_session(session_id, analysis)
        assert wait_for_status(store, session_id, {"done"}) == "done"

        assert len(runner.calls) == 2
        assert runner.calls[1]["resume"] is True
        intervention_events = [
            event for event in service.events.replay(session_id) if event.kind == "intervention"
        ]
        assert len(intervention_events) == 1
        assert store.get_pending(session_id) is None

    def test_intervention_event_in_sse_stream(self, monkeypatch, tmp_path) -> None:
        """The intervention record is visible in the SSE stream (§8, §2.6).

        The session heals on the first intervention and reaches ``done``, so
        the SSE stream ends naturally (the same pattern as the WP3 heartbeat
        test — TestClient cannot cancel an infinite stream).
        """
        runner = FakeHealingRunner(fail_times=1)
        config, store, service, analysis = self._make_service(tmp_path, runner)
        app = create_app(config, service=service)
        client = TestClient(app)
        session_id = "sess-heal-sse"
        store.create_session(session_id, source="interactive", analysis_yaml=ANALYSIS_YAML)
        # The session must actually RUN: without start_session the status
        # stays ``pending``, ``is_terminal()`` never fires and the SSE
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
