"""Nextflow runner: the single path for launching pipelines (tech-spec §5)."""

from loom.runner.nextflow import (
    PipelineRunRequest,
    RunHandle,
    cancel,
    check_nextflow,
    run_pipeline,
    wait,
)
from loom.runner.params import (
    build_params_file,
    check_no_reference_mixing,
    check_reference,
    validate_params,
)

__all__ = [
    "PipelineRunRequest",
    "RunHandle",
    "build_params_file",
    "cancel",
    "check_nextflow",
    "check_no_reference_mixing",
    "check_reference",
    "run_pipeline",
    "validate_params",
    "wait",
]
