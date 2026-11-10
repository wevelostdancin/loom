"""Domain probes: bad inputs are visible and a failed run heals honestly.

Deterministic, provider-free, network-free: every probe drives a public seam of
the intake or healing layer and asserts the property an operator relies on.
"""

from __future__ import annotations

from pathlib import Path

from loom.healing.strategies import FailureContext, match_strategy
from loom.intake.profiling import profile_dataset
from loom.intake.report import RiskLevel
from loom.registry.loader import ResourcesSpec, load_pipeline
from loom.runner.nextflow import PipelineRunRequest

ROOT = Path(__file__).resolve().parents[1]
QC_MANIFEST = ROOT / "pipelines" / "qc-fastq" / "pipeline.yaml"


def test_an_empty_folder_is_a_blocking_risk_before_any_compute(tmp_path: Path) -> None:
    """No FASTQ in the folder -> the profile says so, blocking, before compute."""
    result = profile_dataset(tmp_path, task_text="x")

    assert result.profile.n_samples == 0
    blocking = [risk for risk in result.report.risks if risk.level is RiskLevel.BLOCKING]
    assert blocking, "an empty folder must be a blocking risk, not a silent run"
    assert blocking[0].code == "no_samples"


def test_an_orphan_mate_is_a_blocking_risk_before_any_compute(tmp_path: Path) -> None:
    """A R1 without its R2 is incomplete data -> a blocking risk naming the cause."""
    (tmp_path / "s1_R1.fastq").write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")

    result = profile_dataset(tmp_path, task_text="x")

    blocking = [risk for risk in result.report.risks if risk.level is RiskLevel.BLOCKING]
    assert blocking, "an orphan mate must be a blocking risk, not a silent run"
    assert blocking[0].code == "too_few_reads"


def test_an_oom_failure_doubles_memory_without_mutating_the_request() -> None:
    """Exit 137 -> the OOM strategy doubles memory on a copy, never in place."""
    spec = load_pipeline(QC_MANIFEST)
    spec = spec.model_copy(update={"resources": ResourcesSpec(cpus=2, memory_gb=4)})
    request = PipelineRunRequest(
        pipeline=spec,
        params={},
        inputs={},
        reference=None,
        session_id="eval-healing",
    )

    strategy = match_strategy(FailureContext(exit_code=137, stderr_tail="", trace_events=[]))

    assert strategy is not None
    assert strategy.name == "oom"
    healed = strategy.apply(request)
    assert healed.pipeline.resources is not None
    assert healed.pipeline.resources.memory_gb == 8
    assert request.pipeline.resources is not None
    assert request.pipeline.resources.memory_gb == 4
