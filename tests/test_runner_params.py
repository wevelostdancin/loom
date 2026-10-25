"""Unit tests for loom.runner.params (tech-spec §17: runner)."""

import logging

import pytest
import yaml

from loom.registry.loader import PipelineSpec
from loom.registry.references import ReferenceEntry
from loom.runner.params import (
    build_params_file,
    check_no_reference_mixing,
    check_reference,
    validate_params,
)

_REAL_SHA256 = "a" * 64


def make_pipeline(**overrides):
    """Minimal valid PipelineSpec with three declared parameters."""
    base = {
        "schema_version": 1,
        "name": "test-pipeline",
        "version": "1.0.0",
        "description": "test pipeline",
        "analysis_type": "rnaseq_de",
        "organism_scope": ["Oryza_sativa"],
        "input_types": ["fastq"],
        "reference_required": False,
        "nextflow": {"pipeline": "nf-core/rnaseq", "revision": "3.14.0"},
        "parameters": [
            {"name": "min_quality", "type": "int", "default": 20, "range": [0, 40]},
            {"name": "paired_end", "type": "bool", "default": True},
            {"name": "contrast", "type": "str", "required": True},
        ],
        "thresholds": {"overlap_de_genes": 0.8},
        "expected_outputs": [{"name": "table", "path": "results/*.tsv", "format": "tsv"}],
    }
    base.update(overrides)
    return PipelineSpec.model_validate(base)


def make_reference(sha256: str = _REAL_SHA256) -> ReferenceEntry:
    return ReferenceEntry(
        organism="Oryza_sativa",
        assembly="IRGSP-1.0",
        source="ensembl",
        source_release="2024-01",
        sha256=sha256,
        annotation_quality="high",
    )


# ---------------------------------------------------------------- validate_params


def test_validate_params_substitutes_defaults():
    pipeline = make_pipeline()
    normalized = validate_params(pipeline, {"contrast": "control"})
    assert normalized == {
        "contrast": "control",
        "min_quality": 20,
        "paired_end": True,
    }


def test_validate_params_missing_required():
    with pytest.raises(ValueError, match="missing required parameter 'contrast'"):
        validate_params(make_pipeline(), {"min_quality": 5})


def test_validate_params_unknown_parameter():
    with pytest.raises(ValueError, match="unknown parameter 'foo'"):
        validate_params(make_pipeline(), {"contrast": "c", "foo": 1})


def test_validate_params_wrong_type():
    with pytest.raises(ValueError, match="'min_quality': expected int, got str"):
        validate_params(make_pipeline(), {"contrast": "c", "min_quality": "20"})


def test_validate_params_bool_does_not_pass_as_int():
    # bool is a subclass of int in Python — must be rejected explicitly.
    with pytest.raises(ValueError, match="'min_quality': expected int, got bool"):
        validate_params(make_pipeline(), {"contrast": "c", "min_quality": True})


def test_validate_params_int_accepted_for_float():
    pipeline = make_pipeline(
        parameters=[{"name": "frac", "type": "float", "default": 0.5, "range": [0.0, 1.0]}]
    )
    normalized = validate_params(pipeline, {"frac": 1})
    assert normalized == {"frac": 1}


def test_validate_params_range_violation():
    with pytest.raises(ValueError, match="outside range"):
        validate_params(make_pipeline(), {"contrast": "c", "min_quality": 99})


def test_validate_params_collects_all_problems():
    with pytest.raises(ValueError) as excinfo:
        validate_params(make_pipeline(), {"min_quality": "x", "foo": 1})
    message = str(excinfo.value)
    assert "unknown parameter 'foo'" in message
    assert "expected int" in message
    assert "missing required parameter 'contrast'" in message


# ---------------------------------------------------------------- build_params_file


def test_build_params_file_contains_params_inputs_reference(tmp_path):
    pipeline = make_pipeline(reference_required=True)
    reference = make_reference()
    path = build_params_file(
        pipeline,
        {"contrast": "control"},
        {"reads": "data/sample.fastq"},
        reference,
        tmp_path,
    )
    assert path == tmp_path / "params.yaml"
    content = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert content["contrast"] == "control"
    assert content["min_quality"] == 20  # default substituted
    assert content["reads"] == "data/sample.fastq"
    assert content["reference"] == {
        "organism": "Oryza_sativa",
        "assembly": "IRGSP-1.0",
        "source": "ensembl",
        "source_release": "2024-01",
        "sha256": _REAL_SHA256,
    }


def test_build_params_file_without_reference(tmp_path):
    pipeline = make_pipeline()
    path = build_params_file(pipeline, {"contrast": "c"}, {}, None, tmp_path)
    content = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert "reference" not in content


def test_build_params_file_injection_value_stays_yaml_string(tmp_path):
    pipeline = make_pipeline()
    malicious = '"; rm -rf / #'
    path = build_params_file(pipeline, {"contrast": malicious}, {}, None, tmp_path)
    content = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert content["contrast"] == malicious  # plain string, nothing executed


def test_build_params_file_creates_out_dir(tmp_path):
    pipeline = make_pipeline()
    out_dir = tmp_path / "nested" / "work"
    path = build_params_file(pipeline, {"contrast": "c"}, {}, None, out_dir)
    assert path.exists()


# ---------------------------------------------------------------- check_reference


def test_check_reference_required_without_reference():
    pipeline = make_pipeline(reference_required=True)
    with pytest.raises(ValueError, match="requires a reference"):
        check_reference(pipeline, None)


def test_check_reference_placeholder_hash_rejected():
    pipeline = make_pipeline(reference_required=True)
    with pytest.raises(ValueError, match="reference hash not pinned"):
        check_reference(pipeline, make_reference(sha256="PLACEHOLDER"))


def test_check_reference_required_with_pinned_reference_ok():
    pipeline = make_pipeline(reference_required=True)
    check_reference(pipeline, make_reference())  # no exception


def test_check_reference_not_required_with_reference_warns(caplog):
    pipeline = make_pipeline(reference_required=False)
    with caplog.at_level(logging.WARNING, logger="loom.runner.params"):
        check_reference(pipeline, make_reference())  # warning, not an error
    assert any("does not require a reference" in r.message for r in caplog.records)


# ------------------------------------------------------- check_no_reference_mixing


def test_check_no_reference_mixing_same_directory_ok():
    inputs = {
        "genome_fasta": "refs/rice/genome.fa",
        "annotation_gtf": "refs/rice/genes.gtf",
    }
    check_no_reference_mixing(inputs, None)  # no exception


def test_check_no_reference_mixing_different_directories_rejected():
    inputs = {
        "genome_fasta": "refs/rice/genome.fa",
        "annotation_gtf": "refs/human/genes.gtf",
    }
    with pytest.raises(ValueError, match="reference mixing detected"):
        check_no_reference_mixing(inputs, None)


def test_check_no_reference_mixing_single_ref_like_ok():
    check_no_reference_mixing({"genome_fasta": "refs/rice/genome.fa"}, None)


def test_check_no_reference_mixing_ignores_non_ref_keys():
    inputs = {"reads": "a.fastq", "counts": "b.tsv", "outdir": "out/"}
    check_no_reference_mixing(inputs, None)  # no ref-like suffixes → ok


# ---------------------------------------------------------------- new params behaviour


def test_build_params_file_emits_maps_to_key(tmp_path):
    pipeline = make_pipeline(
        parameters=[
            {
                "name": "min_quality",
                "type": "int",
                "default": 20,
                "range": [0, 40],
                "maps_to": "min_trimmed_reads",
            },
            {"name": "contrast", "type": "str", "required": True},
        ]
    )
    path = build_params_file(pipeline, {"contrast": "control"}, {}, None, tmp_path)
    content = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert content["min_trimmed_reads"] == 20
    assert "min_quality" not in content


def test_build_params_file_always_emits_default_outdir(tmp_path):
    path = build_params_file(make_pipeline(), {"contrast": "c"}, {}, None, tmp_path)
    content = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert content["outdir"] == "results"


def test_build_params_file_outdir_overridable(tmp_path):
    outdir = tmp_path / "custom-results"
    path = build_params_file(make_pipeline(), {"contrast": "c"}, {}, None, tmp_path, outdir=outdir)
    content = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert content["outdir"] == str(outdir)


def test_build_params_file_explicit_outdir_in_inputs_wins(tmp_path):
    path = build_params_file(
        make_pipeline(), {"contrast": "c"}, {"outdir": "elsewhere"}, None, tmp_path
    )
    content = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert content["outdir"] == "elsewhere"


def test_passthrough_accepts_undeclared_nfcore_key():
    pipeline = make_pipeline(passthrough_params=True)
    normalized = validate_params(
        pipeline,
        {
            "contrast": "control",
            "skip_trimming": True,
            "min_trimmed_reads": 25,
            "aligner": "star_salmon",
        },
    )
    assert normalized["min_trimmed_reads"] == 25
    assert normalized["skip_trimming"] is True
    assert normalized["aligner"] == "star_salmon"
    assert normalized["min_quality"] == 20  # declared default still applies


def test_passthrough_emits_undeclared_key_in_params_file(tmp_path):
    pipeline = make_pipeline(passthrough_params=True)
    path = build_params_file(
        pipeline,
        {"contrast": "control", "min_trimmed_reads": 25},
        {},
        None,
        tmp_path,
    )
    content = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert content["min_trimmed_reads"] == 25
    assert content["outdir"] == "results"


def test_passthrough_rejects_nested_dict():
    pipeline = make_pipeline(passthrough_params=True)
    with pytest.raises(ValueError, match=r"passthrough values must be scalars.*got dict"):
        validate_params(pipeline, {"contrast": "c", "extra": {"nested": 1}})


def test_passthrough_rejects_nested_list():
    pipeline = make_pipeline(passthrough_params=True)
    with pytest.raises(ValueError, match=r"passthrough values must be scalars.*got list"):
        validate_params(pipeline, {"contrast": "c", "extra": [1, 2]})


def test_passthrough_still_validates_declared_values():
    pipeline = make_pipeline(passthrough_params=True)
    with pytest.raises(ValueError, match="outside range"):
        validate_params(pipeline, {"contrast": "c", "min_quality": 99})


def test_strict_mode_rejects_unknown_key_even_scalar():
    pipeline = make_pipeline()  # passthrough_params defaults to False
    with pytest.raises(ValueError, match="unknown parameter 'min_trimmed_reads'"):
        validate_params(pipeline, {"contrast": "c", "min_trimmed_reads": 25})


def test_params_file_injection_safe_with_passthrough(tmp_path):
    pipeline = make_pipeline(passthrough_params=True)
    malicious = '"; touch /tmp/pwned #'
    path = build_params_file(
        pipeline, {"contrast": "c", "custom_note": malicious}, {}, None, tmp_path
    )
    content = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert content["custom_note"] == malicious
    assert isinstance(content["custom_note"], str)


def test_inputs_cannot_override_a_validated_parameter(tmp_path):
    path = build_params_file(
        make_pipeline(),
        {"contrast": "stress_vs_control"},
        {"contrast": "hacked"},
        None,
        tmp_path,
    )
    content = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert content["contrast"] == "stress_vs_control"


def test_build_params_file_rejects_unresolved_reference_params(tmp_path):
    """A declared reference data plane must be resolved before launch (6.5).

    Otherwise the pipeline receives metadata only and silently uses its own
    default reference — the run would claim a reference it never used.
    """
    pipeline = make_pipeline(reference_required=True)
    reference = make_reference().model_copy(update={"params": {"fasta": "genome.fa"}})

    with pytest.raises(ValueError, match="reference data plane not resolved"):
        build_params_file(pipeline, {"contrast": "c"}, {}, reference, tmp_path)
