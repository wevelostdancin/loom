"""Tests for loom/registry: schema validation, enum, schema evolution (§17)."""

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from loom.registry.enums import AnalysisType
from loom.registry.loader import (
    AnalysisSpec,
    PipelineSpec,
    load_analysis,
    load_pipeline,
    validate_analysis_against_pipeline,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PIPELINE_YAML = REPO_ROOT / "pipelines" / "rnaseq-de-rice" / "pipeline.yaml"
ANALYSIS_YAML = REPO_ROOT / "benchmarks" / "synthetic" / "example_analysis.yaml"


def _pipeline_dict(**overrides) -> dict:
    data = yaml.safe_load(PIPELINE_YAML.read_text(encoding="utf-8"))
    data.update(overrides)
    return data


def _analysis_dict(**overrides) -> dict:
    data = yaml.safe_load(ANALYSIS_YAML.read_text(encoding="utf-8"))
    data.update(overrides)
    return data


# --- pipeline.yaml: valid example -------------------------------------------


def test_load_pipeline_example_is_valid():
    spec = load_pipeline(PIPELINE_YAML)
    assert spec.name == "rnaseq-de-rice"
    assert spec.analysis_type == AnalysisType.RNASEQ_DE
    assert spec.nextflow.pipeline == "nf-core/rnaseq"
    assert spec.nextflow.revision == "3.14.0"
    assert spec.reference_required is True
    assert spec.thresholds == {"overlap_de_genes": 0.8, "log2fc_correlation": 0.9}
    assert [o.name for o in spec.expected_outputs] == ["de_genes_table", "multiqc_report"]
    assert spec.resources is not None
    assert spec.resources.cpus == 8
    assert spec.resources.memory_gb == 32


# --- pipeline.yaml: invalid cases --------------------------------------------


def test_unknown_analysis_type_rejected():
    data = _pipeline_dict(analysis_type="rnaseq-de")  # не из enum
    with pytest.raises(ValidationError):
        PipelineSpec.model_validate(data)


def test_schema_version_2_requires_migration():
    data = _pipeline_dict(schema_version=2)
    with pytest.raises(ValidationError, match="schema_version 2 requires migration"):
        PipelineSpec.model_validate(data)


def test_schema_version_0_rejected():
    data = _pipeline_dict(schema_version=0)
    with pytest.raises(ValidationError, match="no migration is registered"):
        PipelineSpec.model_validate(data)


def test_duplicate_parameter_name_rejected():
    data = _pipeline_dict()
    data["parameters"] = data["parameters"] + [dict(data["parameters"][0])]
    with pytest.raises(ValidationError, match="duplicate parameter names"):
        PipelineSpec.model_validate(data)


def test_default_outside_range_rejected():
    data = _pipeline_dict()
    data["parameters"][0]["default"] = 100  # range [0, 40]
    with pytest.raises(ValidationError, match="outside range"):
        PipelineSpec.model_validate(data)


def test_missing_nextflow_revision_rejected():
    data = _pipeline_dict()
    del data["nextflow"]["revision"]
    with pytest.raises(ValidationError):
        PipelineSpec.model_validate(data)


def test_bad_pipeline_name_rejected():
    data = _pipeline_dict(name="Rnaseq_DE")
    with pytest.raises(ValidationError):
        PipelineSpec.model_validate(data)


def test_bad_semver_rejected():
    data = _pipeline_dict(version="1.0")
    with pytest.raises(ValidationError):
        PipelineSpec.model_validate(data)


# --- analysis.yaml: valid example --------------------------------------------


def test_load_analysis_example_is_valid():
    spec = load_analysis(ANALYSIS_YAML)
    assert spec.pipeline == "rnaseq-de-rice"
    assert spec.session == "sess_2026_10_06_001"
    assert spec.reference is not None
    assert spec.reference.source_release == "release 59"
    assert spec.parameters == {"contrast": "stress_vs_control"}
    assert spec.follow_up is None


def test_a_manifest_cannot_declare_design_gates():
    """HITL is not a manifest knob any more.

    The four primitives are runtime decisions (a question, an effect approval,
    run recovery, a promotion): a manifest names what runs and cannot ask a
    human to approve its plan, its parameters or its conclusion.
    """
    data = _analysis_dict()
    data["hitl"] = {"approve_plan": True}

    with pytest.raises(ValidationError):
        AnalysisSpec.model_validate(data)


def test_analysis_pipeline_null_allowed():
    spec = AnalysisSpec.model_validate(_analysis_dict(pipeline=None))
    assert spec.pipeline is None


# --- validate_analysis_against_pipeline ---------------------------------------


def _valid_analysis() -> AnalysisSpec:
    return load_analysis(ANALYSIS_YAML)


def test_validate_params_ok():
    pipeline = load_pipeline(PIPELINE_YAML)
    assert validate_analysis_against_pipeline(_valid_analysis(), pipeline) == []


def test_validate_params_wrong_type():
    pipeline = load_pipeline(PIPELINE_YAML)
    analysis = AnalysisSpec.model_validate(_analysis_dict(parameters={"contrast": 42}))
    errors = validate_analysis_against_pipeline(analysis, pipeline)
    assert any("expected str" in e and "'contrast'" in e for e in errors)


def test_validate_params_out_of_range():
    pipeline = load_pipeline(PIPELINE_YAML)
    analysis = AnalysisSpec.model_validate(
        _analysis_dict(parameters={"contrast": "x", "min_quality": 99})
    )
    errors = validate_analysis_against_pipeline(analysis, pipeline)
    assert any("outside range" in e and "'min_quality'" in e for e in errors)


def test_validate_params_missing_required():
    pipeline = load_pipeline(PIPELINE_YAML)
    analysis = AnalysisSpec.model_validate(_analysis_dict(parameters={}))
    errors = validate_analysis_against_pipeline(analysis, pipeline)
    assert any("missing required parameter 'contrast'" in e for e in errors)


def test_validate_params_unknown_parameter():
    # The real rnaseq manifest enables passthrough for paper flags; use the
    # strict contract for this test (the passthrough path has its own test).
    pipeline = load_pipeline(PIPELINE_YAML).model_copy(update={"passthrough_params": False})
    analysis = AnalysisSpec.model_validate(
        _analysis_dict(parameters={"contrast": "x", "no_such_param": 1})
    )
    errors = validate_analysis_against_pipeline(analysis, pipeline)
    assert any("unknown parameter 'no_such_param'" in e for e in errors)


def test_validate_params_allows_declared_passthrough():
    """CLI preflight must match the runner's passthrough contract."""
    pipeline = load_pipeline(PIPELINE_YAML).model_copy(update={"passthrough_params": True})
    analysis = AnalysisSpec.model_validate(
        _analysis_dict(parameters={"contrast": "x", "extra_nfcore_flag": 1})
    )
    assert validate_analysis_against_pipeline(analysis, pipeline) == []


def test_reference_required_but_missing():
    pipeline = load_pipeline(PIPELINE_YAML)
    analysis = AnalysisSpec.model_validate(_analysis_dict(reference=None))
    errors = validate_analysis_against_pipeline(analysis, pipeline)
    assert any("requires a reference" in e for e in errors)


# --- follow_up (§6.3: один пайплайн на сессию) --------------------------------


def test_follow_up_not_null_rejected():
    data = _analysis_dict(follow_up=[{"pipeline": "gsea-rice"}])
    with pytest.raises(ValidationError, match=r"pipeline chaining — v1\.0"):
        AnalysisSpec.model_validate(data)


# --- golden: round-trip --------------------------------------------------------


def test_pipeline_golden_round_trip():
    spec = load_pipeline(PIPELINE_YAML)
    reloaded = PipelineSpec.model_validate(spec.model_dump())
    assert reloaded == spec


def test_analysis_golden_round_trip():
    spec = load_analysis(ANALYSIS_YAML)
    reloaded = AnalysisSpec.model_validate(spec.model_dump())
    assert reloaded == spec


def test_threshold_key_must_match_a_metric_of_the_analysis_type():
    """A typo in thresholds would match no metric and poison every verdict (12)."""
    data = _pipeline_dict(thresholds={"overlap_de_gene": 0.8})
    with pytest.raises(ValidationError, match="unknown threshold key"):
        PipelineSpec.model_validate(data)
