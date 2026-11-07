"""Conformance of the instrument pack: annotation and pan-genome wrappers.

The four wrappers (prokka, bakta, funannotate, roary) are thin Nextflow shells
around the containers pinned in ``instruments/registry.yaml``. Checked here is
pack consistency — manifests load and are runnable by explicit name, catalog
names/containers are unique and versions match the pinned conda env, the ``.nf``
scripts ship and use the pinned container, the ``loom doctor`` instruments probe
survives a machine without docker, and the new analysis types declare no
thresholds (no new metrics are introduced).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import loom.doctor as doctor
from loom.provenance.verdict import metrics_for
from loom.registry.enums import AnalysisType
from loom.registry.loader import load_pipeline

REPO = Path(__file__).resolve().parents[1]
REGISTRY = REPO / "instruments" / "registry.yaml"
CONDA_ENV = REPO / "envs" / "annotation.yaml"

#: The four instrument wrappers, one per tool in instruments/registry.yaml.
WRAPPERS = ("annotate-prokka", "annotate-bakta", "annotate-funannotate", "pan-genome-roary")


def _instruments() -> list[dict]:
    payload = yaml.safe_load(REGISTRY.read_text(encoding="utf-8"))
    return list(payload["instruments"])


def _instrument_for(pipeline: str) -> dict:
    for entry in _instruments():
        if entry["pipeline"] == pipeline:
            return entry
    raise AssertionError(f"instruments/registry.yaml has no entry for pipeline '{pipeline}'")


# --- (a) every manifest loads and is runnable by explicit name ---------------


@pytest.mark.parametrize("pipeline", WRAPPERS)
def test_manifest_loads_and_is_runnable_by_explicit_name(pipeline: str):
    spec = load_pipeline(REPO / "pipelines" / pipeline / "pipeline.yaml")
    assert spec.name == pipeline
    assert spec.status == "approved"  # runnable from an explicit analysis.yaml
    assert spec.tier == "optional"  # not a selector candidate until validated
    assert spec.reference_required is False
    assert spec.thresholds == {}  # instrument wrappers bring no new metrics
    assert spec.expected_outputs


# --- (b) catalog uniqueness and version pinning ------------------------------


def test_catalog_names_and_containers_are_unique():
    entries = _instruments()
    names = [entry["name"] for entry in entries]
    containers = [entry["container"] for entry in entries]
    assert len(names) == len(set(names))
    assert len(containers) == len(set(containers))
    assert set(names) == {"prokka", "bakta", "roary", "funannotate"}


def test_catalog_versions_match_the_pinned_conda_env():
    env = yaml.safe_load(CONDA_ENV.read_text(encoding="utf-8"))
    pinned: dict[str, str] = {}
    for dependency in env["dependencies"]:
        if isinstance(dependency, str) and "=" in dependency:
            name, version = dependency.split("=", 1)
            pinned[name] = version
    for entry in _instruments():
        assert pinned.get(entry["name"]) == entry["version"], (
            f"{entry['name']}: envs/annotation.yaml pins {pinned.get(entry['name'])}, "
            f"instruments/registry.yaml says {entry['version']}"
        )
        # the container tag embeds the pinned version (tag is part of the contract)
        assert f":{entry['version']}--" in entry["container"]


# --- (c) the Nextflow scripts ship and use the pinned container --------------


@pytest.mark.parametrize("pipeline", WRAPPERS)
def test_main_nf_ships_and_uses_the_registry_container(pipeline: str):
    spec = load_pipeline(REPO / "pipelines" / pipeline / "pipeline.yaml")
    entry = _instrument_for(pipeline)
    assert spec.nextflow.pipeline == f"pipelines/{pipeline}/main.nf"
    assert spec.nextflow.revision == f"{entry['name']}-v1"
    script = (REPO / spec.nextflow.pipeline).read_text(encoding="utf-8")
    assert entry["container"] in script
    assert '"' + "$" + "{params.outdir}/" + entry["name"] + '"' in script


# --- (d) the doctor instruments probe survives a bare machine ----------------


def test_doctor_instruments_probe_survives_without_docker(monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    check = doctor.check_instruments(REGISTRY)
    assert check.name == "instruments"
    assert check.status in {"ok", "warn", "fail"}


def test_doctor_instruments_probe_survives_a_missing_registry(tmp_path):
    check = doctor.check_instruments(tmp_path / "registry.yaml")
    assert check.name == "instruments"
    assert check.status == "warn"


def test_doctor_instruments_probe_names_missing_images_and_how_to_get_them(monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(doctor, "_probe", lambda argv: (False, "no such image"))
    check = doctor.check_instruments(REGISTRY)
    assert check.status == "warn"
    assert "prokka: missing" in check.detail
    assert "docker pull quay.io/biocontainers/prokka:" in check.hint


# --- (e) new analysis types are valid and empty thresholds are legal ----------


def test_instrument_analysis_types_are_valid_enum_values():
    assert AnalysisType.GENOME_ANNOTATION.value == "genome_annotation"
    assert AnalysisType.PAN_GENOME.value == "pan_genome"
    # no metric is bound to the new types: the empty metric set is the
    # documented "no verdict" branch and must not crash metrics_for
    assert metrics_for(AnalysisType.GENOME_ANNOTATION) == []
    assert metrics_for(AnalysisType.PAN_GENOME) == []


@pytest.mark.parametrize("pipeline", WRAPPERS)
def test_wrappers_map_to_the_instrument_analysis_type(pipeline: str):
    spec = load_pipeline(REPO / "pipelines" / pipeline / "pipeline.yaml")
    expected = (
        AnalysisType.PAN_GENOME
        if pipeline == "pan-genome-roary"
        else AnalysisType.GENOME_ANNOTATION
    )
    assert spec.analysis_type == expected
