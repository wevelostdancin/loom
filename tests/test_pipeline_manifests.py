"""Conformance of every shipped pipeline manifest.

Filling the registry with real pipelines is the next phase, so the rules that
would otherwise fail at analysis time (a threshold key no metric consumes, an
unpinned Nextflow revision, a parameter that collides with the runner's own
params) are checked here for all of ``pipelines/*/pipeline.yaml``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.provenance.verdict import metrics_for
from loom.registry.loader import load_pipeline

PIPELINES_DIR = Path(__file__).resolve().parents[1] / "pipelines"
MANIFESTS = sorted(PIPELINES_DIR.glob("*/pipeline.yaml"))

#: Params the runner writes itself; a pipeline must not declare them.
RESERVED_PARAMS = {"outdir", "input", "input_samplesheet"}

#: Values that look pinned but are not.
UNPINNED_REVISIONS = {"latest", "main", "master", "dev", "develop", "head"}


def test_there_is_something_to_check():
    assert MANIFESTS, "no pipeline manifests found — the registry check would be vacuous"


@pytest.mark.parametrize("manifest", MANIFESTS, ids=lambda path: path.parent.name)
def test_manifest_loads(manifest: Path):
    assert load_pipeline(manifest).name == manifest.parent.name


@pytest.mark.parametrize("manifest", MANIFESTS, ids=lambda path: path.parent.name)
def test_thresholds_match_the_metrics_of_its_analysis_type(manifest: Path):
    spec = load_pipeline(manifest)
    known = {metric.threshold_key for metric in metrics_for(spec.analysis_type)}
    assert set(spec.thresholds) <= known, (
        f"{spec.name}: {sorted(set(spec.thresholds) - known)} is never read by a "
        f"{spec.analysis_type.value} metric (known: {sorted(known)})"
    )


@pytest.mark.parametrize("manifest", MANIFESTS, ids=lambda path: path.parent.name)
def test_nextflow_revision_is_pinned(manifest: Path):
    spec = load_pipeline(manifest)
    assert spec.nextflow.pipeline
    assert not spec.nextflow.pipeline.upper().startswith("TODO")
    assert spec.nextflow.revision.lower() not in UNPINNED_REVISIONS
    assert not spec.nextflow.revision.upper().startswith("TODO")


@pytest.mark.parametrize("manifest", MANIFESTS, ids=lambda path: path.parent.name)
def test_parameters_are_unique_and_do_not_collide_with_the_runner(manifest: Path):
    spec = load_pipeline(manifest)
    names = [param.name for param in spec.parameters]
    targets = [param.maps_to or param.name for param in spec.parameters]
    assert len(set(targets)) == len(targets), f"{spec.name}: two params map to {targets}"
    reserved = RESERVED_PARAMS & set(names)
    assert not reserved, f"{spec.name}: declares runner-owned param(s) {sorted(reserved)}"


@pytest.mark.parametrize("manifest", MANIFESTS, ids=lambda path: path.parent.name)
def test_expected_outputs_are_addressable(manifest: Path):
    spec = load_pipeline(manifest)
    names = [output.name for output in spec.expected_outputs]
    assert len(set(names)) == len(names), f"{spec.name}: duplicate output names {names}"
    for output in spec.expected_outputs:
        assert output.path and not output.path.startswith("/"), (
            f"{spec.name}/{output.name}: expected output paths are relative to the run dir"
        )
