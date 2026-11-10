"""WP4 strategies v1: an executable index plan and the naming/parameter classes.

The v0 strategies only marked the request with a metadata flag nobody read, so
the only intervention that ever changed a run was the OOM one. These tests pin
the v1 contract: a strategy that recognises a failure returns an explicit,
shell-free plan (argv lists) or a conservative parameter delta, and it still
returns a *copy* of the request.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from loom.healing.interventions import InterventionType
from loom.healing.strategies import (
    DEFAULT_STRATEGIES,
    ChromosomeNamingStrategy,
    FailureContext,
    MissingIndexStrategy,
    OOMStrategy,
    ParameterAdjustmentStrategy,
    VersionMismatchStrategy,
    match_strategy,
)
from loom.registry.loader import PipelineSpec
from loom.registry.references import ReferenceEntry
from loom.runner.nextflow import PipelineRunRequest

#: Shell metacharacters a plan must never contain: the plan is argv, not a line.
_SHELL_CHARS = (";", "|", "&", "$", "`", ">", "<", "\n", "&&")


def make_pipeline_spec() -> PipelineSpec:
    """Minimal in-memory pipeline.yaml spec (rnaseq-de-rice shape)."""
    return PipelineSpec.model_validate(
        {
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
    )


def make_reference(fasta: str) -> ReferenceEntry:
    """A resolved reference whose Nextflow params name the FASTA path."""
    return ReferenceEntry(
        organism="Oryza_sativa",
        assembly="IRGSP-1.0",
        source="test",
        source_release="1",
        sha256="a" * 64,
        annotation_quality="high",
        params={"fasta": fasta},
    )


def make_request(
    *,
    reference: ReferenceEntry | None = None,
    params: dict | None = None,
    metadata: dict | None = None,
) -> PipelineRunRequest:
    """Run request with an optional reference, params and metadata."""
    return PipelineRunRequest(
        pipeline=make_pipeline_spec(),
        params=dict(params or {"contrast": "stress_vs_control"}),
        inputs={"fastq_dir": "/data/raw/"},
        reference=reference,
        session_id="sess-heal",
        metadata=dict(metadata or {}),
    )


def make_failure(tail: str = "", exit_code: int = 1) -> FailureContext:
    """Failure context carrying a log tail."""
    return FailureContext(exit_code=exit_code, stderr_tail=tail, trace_events=[])


def assert_shell_free(commands: list[dict]) -> None:
    """Every command is argv: no shell metacharacter inside any argument."""
    for command in commands:
        assert set(command) == {"tool", "args"}
        assert isinstance(command["tool"], str) and command["tool"]
        assert isinstance(command["args"], list) and command["args"]
        for argument in command["args"]:
            assert isinstance(argument, str)
            for char in _SHELL_CHARS:
                assert char not in argument, f"shell metacharacter {char!r} in {argument!r}"


# --- MissingIndexStrategy: an explicit, executable build plan -------------------


class TestMissingIndexPlan:
    @pytest.mark.parametrize(
        ("tail", "tool", "first_arg", "target_suffix"),
        [
            ("bwa index: reference not found", "bwa", "index", ".bwt"),
            ("samtools faidx: could not open genome.fa.fai", "samtools", "faidx", ".fai"),
            ("bowtie2-build failed: no such file", "bowtie2-build", "-f", ".1.bt2"),
            ("hisat2-build: index not found", "hisat2-build", "-p", ".1.ht2"),
            ("salmon index: transcriptome not found", "salmon", "index", ".salmon_index"),
            ("STAR --genomeGenerate: genome not found", "STAR", "--runMode", ".star_index"),
            (
                "picard CreateSequenceDictionary: reference not found",
                "picard",
                "CreateSequenceDictionary",
                ".dict",
            ),
        ],
    )
    def test_each_tool_gets_its_own_build_plan(
        self, tail: str, tool: str, first_arg: str, target_suffix: str
    ) -> None:
        failure = make_failure(f"ERROR: {tail}\nReference: /refs/oryza/genome.fa")
        healed = MissingIndexStrategy().apply(make_request(), failure)

        commands = healed.metadata["index_commands"]
        assert isinstance(commands, list)
        assert [command["tool"] for command in commands] == [tool]
        assert commands[0]["args"][0] == first_arg
        assert_shell_free(commands)
        target = healed.metadata["index_target"]
        assert isinstance(target, str)
        assert target.startswith("/refs/oryza/genome.fa")
        assert target.endswith(target_suffix)

    def test_the_plan_carries_the_reference_path_from_the_log(self) -> None:
        failure = make_failure("bwa index not found: /refs/maize/Zm-B73.fa")
        healed = MissingIndexStrategy().apply(make_request(), failure)

        commands = healed.metadata["index_commands"]
        assert any("/refs/maize/Zm-B73.fa" in argument for argument in commands[0]["args"])
        assert healed.metadata["index_target"] == "/refs/maize/Zm-B73.fa.bwt"

    def test_the_resolved_reference_is_the_fallback_path(self) -> None:
        failure = make_failure("bwa index: reference not found")
        healed = MissingIndexStrategy().apply(
            make_request(reference=make_reference("/refs/oryza/IRGSP-1.0.fa")), failure
        )

        commands = healed.metadata["index_commands"]
        assert commands[0]["args"] == ["index", "/refs/oryza/IRGSP-1.0.fa"]
        assert healed.metadata["index_target"] == "/refs/oryza/IRGSP-1.0.fa.bwt"

    def test_an_unrecognised_tool_does_not_invent_a_plan(self) -> None:
        """A generic "reference not found" names no tool: no guessed command."""
        healed = MissingIndexStrategy().apply(make_request(), make_failure("Reference not found"))

        assert healed.metadata["build_index"] is True
        assert "index_commands" not in healed.metadata

    def test_without_the_failure_the_request_keeps_the_v0_marker(self) -> None:
        """The plan is a fact about the log: no log, no invented commands."""
        request = make_request()
        healed = MissingIndexStrategy().apply(request)

        assert healed.metadata["build_index"] is True
        assert "index_commands" not in healed.metadata
        assert request.metadata == {}

    def test_the_input_request_is_never_mutated(self) -> None:
        request = make_request()
        MissingIndexStrategy().apply(request, make_failure("bwa index: reference not found"))
        assert request.metadata == {}


# --- ChromosomeNamingStrategy ----------------------------------------------------


class TestChromosomeNaming:
    @pytest.mark.parametrize(
        "tail",
        [
            "Sequence name 'chr1' not found in the sequence dictionary",
            "Chromosome not found: chr1",
            "No sequences found in the reference",
            "different number of sequences between the BAM and the reference",
            "samtools: contig 'chr1' mismatch in the header",
        ],
    )
    def test_naming_mismatch_markers_match(self, tail: str) -> None:
        assert isinstance(match_strategy(make_failure(tail)), ChromosomeNamingStrategy)

    def test_a_plain_contig_count_is_not_a_naming_mismatch(self) -> None:
        """The bare word "contig" appears in ordinary assembly logs."""
        assert match_strategy(make_failure("12000 contigs assembled")) is None

    def test_the_log_names_a_chr_contig_so_the_prefix_is_added(self) -> None:
        healed = ChromosomeNamingStrategy().apply(
            make_request(),
            make_failure("Sequence name 'chr1' not found in the sequence dictionary"),
        )

        plan = healed.metadata["normalize_contigs"]
        assert plan["strategy"] == "add_chr_prefix"
        assert isinstance(plan["reason"], str) and plan["reason"]

    def test_the_log_names_a_bare_contig_so_the_prefix_is_stripped(self) -> None:
        healed = ChromosomeNamingStrategy().apply(
            make_request(), make_failure("Sequence name '1' not found in the sequence dictionary")
        )

        plan = healed.metadata["normalize_contigs"]
        assert plan["strategy"] == "strip_chr_prefix"
        assert isinstance(plan["reason"], str) and plan["reason"]

    def test_the_request_is_not_mutated(self) -> None:
        request = make_request()
        ChromosomeNamingStrategy().apply(request, make_failure("Chromosome not found: chr1"))
        assert request.metadata == {}


# --- ParameterAdjustmentStrategy --------------------------------------------------


class TestParameterAdjustment:
    @pytest.mark.parametrize(
        "tail",
        [
            "Error: reads shorter than the minimum read length were discarded",
            "too few reads after trimming",
            "no reads left after quality filtering",
            "not enough reads for the requested analysis",
            "cutadapt: min-length filter removed every read",
            "java.lang.OutOfMemoryError: out of memory for sorting",
            "samtools sort: max_memory too small",
            "the sorted file is too large to merge (sorted too large)",
        ],
    )
    def test_parameter_markers_match(self, tail: str) -> None:
        assert isinstance(match_strategy(make_failure(tail)), ParameterAdjustmentStrategy)

    def test_conservative_deltas_halve_filters_and_double_sort_memory(self) -> None:
        request = make_request(params={"min_length": 40, "min_reads": 1000, "max_memory": 1024})
        healed = ParameterAdjustmentStrategy().apply(
            request, make_failure("too few reads after trimming")
        )

        assert healed.metadata["param_adjustments"] == {
            "min_length": 20,
            "min_reads": 500,
            "max_memory": 2048,
        }

    def test_defaults_are_used_when_the_request_declares_no_parameter(self) -> None:
        healed = ParameterAdjustmentStrategy().apply(make_request())

        assert healed.metadata["param_adjustments"] == {
            "min_length": 25,
            "min_reads": 500,
            "max_memory": 2048,
        }

    def test_a_non_numeric_parameter_falls_back_to_the_default(self) -> None:
        healed = ParameterAdjustmentStrategy().apply(
            make_request(params={"min_length": "auto", "max_memory": "8G"})
        )

        assert healed.metadata["param_adjustments"]["min_length"] == 25
        assert healed.metadata["param_adjustments"]["max_memory"] == 2048

    def test_the_request_is_not_mutated(self) -> None:
        request = make_request(params={"min_length": 40})
        ParameterAdjustmentStrategy().apply(request, make_failure("too few reads"))
        assert request.metadata == {}
        assert request.params["min_length"] == 40


# --- the strategy loop ------------------------------------------------------------


class TestStrategyRegistry:
    def test_default_order_is_deterministic(self) -> None:
        assert [type(strategy) for strategy in DEFAULT_STRATEGIES] == [
            OOMStrategy,
            MissingIndexStrategy,
            ChromosomeNamingStrategy,
            ParameterAdjustmentStrategy,
            VersionMismatchStrategy,
        ]

    def test_every_strategy_keeps_the_protocol(self) -> None:
        for strategy in DEFAULT_STRATEGIES:
            assert isinstance(strategy.name, str) and strategy.name
            assert isinstance(strategy.intervention_type, InterventionType)
            # Structural protocol: matches() decides, apply() returns a copy.
            assert callable(strategy.matches)
            assert callable(strategy.apply)

    def test_only_parameter_adjustment_lowers_the_verdict(self) -> None:
        types = {strategy.name: strategy.intervention_type for strategy in DEFAULT_STRATEGIES}
        assert types["parameter_adjustment"] is InterventionType.PARAMETRIC
        for name in ("oom", "missing_index", "chromosome_naming", "version_mismatch"):
            assert types[name] is InterventionType.INFRASTRUCTURAL

    def test_apply_always_returns_a_copy(self) -> None:
        request = make_request(reference=make_reference("/refs/genome.fa"))
        failure = make_failure("bwa index: reference not found")
        for strategy in DEFAULT_STRATEGIES:
            healed = strategy.apply(request, failure)
            assert healed is not request
            # A strategy that changes metadata writes a new dict, never the input's.
            if healed.metadata != request.metadata:
                assert healed.metadata is not request.metadata
            assert request.metadata == {}

    def test_the_missing_index_failure_beats_the_parameter_class(self) -> None:
        failure = make_failure("bwa index: reference not found", exit_code=1)
        assert isinstance(match_strategy(failure), MissingIndexStrategy)

    def test_oom_still_wins_over_everything(self) -> None:
        failure = make_failure("Killed bwa index: reference not found", exit_code=137)
        assert isinstance(match_strategy(failure), OOMStrategy)


def test_the_module_documents_that_strategies_never_launch_processes() -> None:
    """A strategy describes an intent; it must not spawn anything."""
    import loom.healing.strategies as module

    source = Path(module.__file__).read_text(encoding="utf-8")
    assert not re.search(r"\b(subprocess|os\.system|Popen|check_output)\b", source)
