"""Conformance of every shipped pipeline manifest.

Filling the registry with real pipelines is the next phase, so the rules that
would otherwise fail at analysis time (a threshold key no metric consumes, an
unpinned Nextflow revision, a parameter that collides with the runner's own
params) are checked here for all of ``pipelines/*/pipeline.yaml``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from loom.provenance.verdict import metrics_for
from loom.registry.loader import load_pipeline

PIPELINES_DIR = Path(__file__).resolve().parents[1] / "pipelines"
MANIFESTS = sorted(PIPELINES_DIR.glob("*/pipeline.yaml"))

#: Params the runner writes itself; a pipeline must not declare them.
RESERVED_PARAMS = {"outdir", "input", "input_samplesheet"}

#: Values that look pinned but are not.
UNPINNED_REVISIONS = {"latest", "main", "master", "dev", "develop", "head"}


CORE_PIPELINES = {"qc-fastq", "fetchngs", "rnaseq-de-rice", "sarek", "ampliseq-16s-soil"}


def test_there_is_something_to_check():
    assert MANIFESTS, "no pipeline manifests found — the registry check would be vacuous"


def test_core_registry_is_curated_and_selector_ready():
    """The selector is deliberately small; every shipped core entry is approved."""
    specs = [load_pipeline(manifest) for manifest in MANIFESTS]
    core = [spec for spec in specs if spec.tier == "core"]

    assert {spec.name for spec in core} >= CORE_PIPELINES
    # 7 is a review trigger, not a selector cliff: Core is a production-readiness
    # promise. To exceed it, re-check the existing entries and raise the limit in
    # the same change with an explicit justification (see README).
    assert len(core) <= 7, "the curated core must stay in the selector-safe range"
    assert all(spec.status == "approved" for spec in core)
    assert all(spec.selector_visible for spec in core)


@pytest.mark.parametrize("manifest", MANIFESTS, ids=lambda path: path.parent.name)
def test_manifest_loads(manifest: Path):
    assert load_pipeline(manifest).name == manifest.parent.name


@pytest.mark.parametrize("manifest", MANIFESTS, ids=lambda path: path.parent.name)
def test_lifecycle_fields_are_declared_explicitly(manifest: Path):
    """Shipped manifests state tier and status; the loader defaults are a fallback.

    ``PipelineSpec`` defaults ``tier`` to ``core`` and ``status`` to
    ``approved`` so third-party manifests written before the lifecycle fields
    existed keep loading. For the manifests this repository ships, leaning on
    those defaults hides a lifecycle decision from the reader (and from a
    reviewer diffing the file), so both keys must be present and must agree
    with what the loader resolves.
    """
    raw = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    missing = sorted({"tier", "status"} - raw.keys())
    assert not missing, (
        f"{manifest.parent.name}: omits {missing} and silently relies on the "
        "loader defaults (core/approved)"
    )
    spec = load_pipeline(manifest)
    assert (spec.tier, spec.status) == (raw["tier"], raw["status"])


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
def test_local_nextflow_scripts_are_shipped(manifest: Path):
    """A repo-local .nf must exist: the image never downloads it at run time."""
    spec = load_pipeline(manifest)
    source = spec.nextflow.pipeline
    if source.endswith(".nf"):
        assert (PIPELINES_DIR.parent / source).is_file(), (
            f"{spec.name}: local pipeline script {source} is missing"
        )


def test_directory_outputs_are_declared_explicitly():
    """A path that names a directory must not be verified as a single file."""
    specs = {spec.name: spec for spec in (load_pipeline(m) for m in MANIFESTS)}
    directory_outputs = {
        f"{spec.name}/{output.name}"
        for spec in specs.values()
        for output in spec.expected_outputs
        if output.kind == "dir"
    }
    assert directory_outputs == {"fastq-trim-local/trimmed"}
    for spec in specs.values():
        for output in spec.expected_outputs:
            assert output.kind in {"file", "dir"}
            if output.kind == "dir":
                assert not any(char in output.path for char in "*?["), (
                    f"{spec.name}/{output.name}: a directory output is not a glob"
                )
            elif "*" not in output.path and not Path(output.path).suffix:
                # The trim defect: results/trim defaulted to kind=file and the
                # verifier rejected the directory the run had just written.
                raise AssertionError(
                    f"{spec.name}/{output.name}: path {output.path!r} looks like a "
                    "directory; declare kind: dir"
                )


@pytest.mark.parametrize("manifest", MANIFESTS, ids=lambda path: path.parent.name)
def test_expected_outputs_are_addressable(manifest: Path):
    spec = load_pipeline(manifest)
    names = [output.name for output in spec.expected_outputs]
    assert len(set(names)) == len(names), f"{spec.name}: duplicate output names {names}"
    for output in spec.expected_outputs:
        assert output.path and not output.path.startswith("/"), (
            f"{spec.name}/{output.name}: expected output paths are relative to the run dir"
        )


def test_shared_threshold_keys_carry_one_value_per_analysis_type():
    """A metric key means one thing: the same data must not flip its verdict.

    ``q30_fraction_min`` was 0.8 in qc-fastq and 0.85 in fastq-qc-local, both
    ``qc_assessment``: the same FASTQ passed on one pipeline and warned on the
    other (2026-11-12 audit). The verdict is evidence, so the key is the unit
    of consistency -- a deliberately stricter gate needs its own key.
    """
    seen: dict[tuple[str, str], tuple[float, str]] = {}
    for manifest in MANIFESTS:
        spec = load_pipeline(manifest)
        for key, value in spec.thresholds.items():
            scope = (str(spec.analysis_type), key)
            previous = seen.get(scope)
            if previous is not None:
                assert previous[0] == value, (
                    f"threshold {key!r} of {spec.analysis_type}: "
                    f"{previous[1]} declares {previous[0]}, {spec.name} declares {value}"
                )
            else:
                seen[scope] = (value, spec.name)
