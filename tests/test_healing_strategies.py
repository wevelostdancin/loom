"""WP4 strategies (T10b): only OOM heals itself; the rest is the agent's job.

Most bioinformatics failures are semantic — a contig called ``chr1`` in one
file and ``1`` in the other, a samplesheet whose columns disagree with the
pipeline, an adapter longer than the reads. A log tail cannot prove the fix,
so the module keeps one deterministic strategy (memory is arithmetic) and hands
everything else to the agent as a structured failure tail. These tests pin that
boundary: the OOM class matches and doubles memory with a cap, every semantic
class matches nothing, the request is never mutated, and ``-resume`` stays a
runner mode rather than a marker no launcher reads.
"""

from __future__ import annotations

import dataclasses
import inspect
import re
from pathlib import Path

import pytest

from loom.healing import strategies as strategies_module
from loom.healing.interventions import InterventionType
from loom.healing.strategies import (
    DEFAULT_STRATEGIES,
    FailureContext,
    OOMStrategy,
    match_strategy,
)
from loom.registry.loader import PipelineSpec
from loom.runner.nextflow import PipelineRunRequest, run_pipeline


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


def make_request(resources: dict | None = None, params: dict | None = None) -> PipelineRunRequest:
    """Run request with an optional resources block and parameters."""
    return PipelineRunRequest(
        pipeline=make_pipeline_spec(resources),
        params=dict(params or {"contrast": "stress_vs_control"}),
        inputs={"fastq_dir": "/data/raw/"},
        reference=None,
        session_id="sess-heal",
    )


def make_failure(tail: str = "", exit_code: int | None = 1) -> FailureContext:
    """Failure context carrying a log tail and an exit code."""
    return FailureContext(exit_code=exit_code, stderr_tail=tail, trace_events=[])


# --- OOM is the only class with a deterministic remedy ---------------------------


class TestOOMMatching:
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
    def test_memory_kills_match(self, exit_code: int, tail: str) -> None:
        assert isinstance(match_strategy(make_failure(tail, exit_code)), OOMStrategy)

    @pytest.mark.parametrize(
        "tail",
        [
            # The semantic classes the removed strategies used to guess at.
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
    def test_semantic_failures_have_no_strategy(self, tail: str) -> None:
        """No deterministic fix exists: the agent reads the tail and decides."""
        assert match_strategy(make_failure(tail, exit_code=1)) is None

    def test_no_log_and_no_exit_code_matches_nothing(self) -> None:
        assert match_strategy(make_failure("", exit_code=None)) is None


class TestOOMApply:
    def test_doubles_resources_without_mutating_input(self) -> None:
        request = make_request({"cpus": 8, "memory_gb": 32})
        healed = OOMStrategy().apply(request)

        assert healed.pipeline.resources.cpus == 8
        assert healed.pipeline.resources.memory_gb == 64
        # The input request is never mutated (WP4 contract).
        assert request.pipeline.resources.cpus == 8
        assert request.pipeline.resources.memory_gb == 32
        assert healed is not request

    def test_apply_caps_memory_at_max(self) -> None:
        healed = OOMStrategy().apply(make_request({"cpus": 2, "memory_gb": 48}))
        assert healed.pipeline.resources.cpus == 2
        assert healed.pipeline.resources.memory_gb == 64

    def test_apply_without_resources_sets_baseline(self) -> None:
        healed = OOMStrategy().apply(make_request(None))
        assert healed.pipeline.resources is not None
        assert healed.pipeline.resources.cpus == 1
        assert healed.pipeline.resources.memory_gb == 4

    def test_metadata_and_params_are_left_alone(self) -> None:
        """OOM is a resource change: no marker is written for the agent to read."""
        request = make_request({"cpus": 4, "memory_gb": 16}, params={"min_length": 40})
        healed = OOMStrategy().apply(request, make_failure("Killed", 137))

        assert healed.metadata == {}
        assert healed.params == request.params


# --- the strategy loop ------------------------------------------------------------


class TestStrategyLoop:
    def test_default_strategies_is_oom_only(self) -> None:
        assert [type(strategy) for strategy in DEFAULT_STRATEGIES] == [OOMStrategy]

    def test_every_strategy_keeps_the_protocol(self) -> None:
        for strategy in DEFAULT_STRATEGIES:
            assert isinstance(strategy.name, str) and strategy.name
            assert isinstance(strategy.intervention_type, InterventionType)
            # Structural protocol: matches() decides, apply() returns a copy.
            assert callable(strategy.matches)
            assert callable(strategy.apply)

    def test_apply_always_returns_a_copy(self) -> None:
        request = make_request({"cpus": 4, "memory_gb": 16})
        for strategy in DEFAULT_STRATEGIES:
            assert strategy.apply(request, make_failure("Killed", 137)) is not request
            assert request.pipeline.resources.memory_gb == 16

    def test_a_memory_kill_wins_even_when_the_log_names_another_class(self) -> None:
        """Exit 137 is the strongest signal: the run was killed, not misnamed."""
        failure = make_failure("Killed bwa index: reference not found", exit_code=137)
        assert isinstance(match_strategy(failure), OOMStrategy)

    def test_the_module_exports_only_the_kept_api(self) -> None:
        """The removed strategies must not creep back as an unused public name."""
        assert set(strategies_module.__all__) == {
            "DEFAULT_STRATEGIES",
            "FailureContext",
            "OOMStrategy",
            "Strategy",
            "build_failure_context",
            "build_failure_observation",
            "build_failure_payload",
            "describe_request",
            "intended_request_change",
            "match_strategy",
        }


# --- -resume belongs to the runner, not to a strategy -----------------------------


class TestResumeBelongsToTheRunner:
    """A resume marker in the request would be a flag the launcher never reads."""

    def test_the_request_model_has_no_resume_flag(self) -> None:
        fields = {field.name for field in dataclasses.fields(PipelineRunRequest)}
        assert "resume" not in fields

    def test_the_runner_owns_the_resume_mode(self) -> None:
        signature = inspect.signature(run_pipeline)
        assert signature.parameters["resume"].default is False

    def test_a_transient_failure_does_not_invent_a_resume(self) -> None:
        """Recovery decides the resume from the previous process' liveness."""
        failure = make_failure("Connection reset by peer while fetching the container")
        assert match_strategy(failure) is None


def test_the_module_documents_that_strategies_never_launch_processes() -> None:
    """A strategy describes an intent; it must not spawn anything."""
    source = Path(strategies_module.__file__).read_text(encoding="utf-8")
    assert not re.search(r"\b(subprocess|os\.system|Popen|check_output)\b", source)
