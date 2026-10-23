"""Pre-launch input validation: path checks, samplesheets, runner integration."""

import stat

import pytest

from loom.core.config import NextflowConfig
from loom.registry.loader import PipelineSpec
from loom.runner.nextflow import PipelineRunRequest, run_pipeline
from loom.runner.params import validate_inputs


def make_pipeline(**overrides):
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
        "parameters": [{"name": "contrast", "type": "str", "required": True}],
        "thresholds": {"overlap_de_genes": 0.8},
        "expected_outputs": [{"name": "table", "path": "results/*.tsv", "format": "tsv"}],
    }
    base.update(overrides)
    return PipelineSpec.model_validate(base)


def write_fastq(tmp_path, name):
    path = tmp_path / name
    path.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    return path


def write_sheet(tmp_path, name, header, rows, delimiter=","):
    path = tmp_path / name
    lines = [delimiter.join(header)] + [delimiter.join(row) for row in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def make_request(inputs):
    return PipelineRunRequest(
        pipeline=make_pipeline(),
        params={"contrast": "control"},
        inputs=inputs,
        reference=None,
        session_id="sess-inputs",
    )


def make_fake_nextflow(tmp_path):
    marker = tmp_path / "nextflow-called"
    script = tmp_path / "nextflow"
    script.write_text(f"#!/bin/bash\ntouch {marker}\nexit 0\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    config = NextflowConfig(
        nextflow_path=str(script),
        profile="docker",
        work_dir=str(tmp_path / "work"),
    )
    return config, marker


# ---------------------------------------------------------------- paths


def test_missing_path_is_reported(tmp_path):
    missing = tmp_path / "missing.fastq"
    assert validate_inputs({"reads": str(missing)}) == [
        f"input 'reads': path does not exist: {missing}"
    ]


def test_existing_file_and_directory_are_valid(tmp_path):
    fastq = write_fastq(tmp_path, "a.fastq")
    reads_dir = tmp_path / "reads"
    reads_dir.mkdir()
    assert validate_inputs({"reads": str(fastq), "fastq_dir": str(reads_dir)}) == []


def test_relative_path_resolves_against_base_dir(tmp_path):
    write_fastq(tmp_path, "a.fastq")
    assert validate_inputs({"reads": "a.fastq"}, base_dir=tmp_path) == []


def test_relative_path_without_base_dir_is_missing(tmp_path, monkeypatch):
    write_fastq(tmp_path, "a.fastq")
    monkeypatch.chdir(tmp_path.parent)
    problems = validate_inputs({"reads": "a.fastq"})
    assert problems and "path does not exist" in problems[0]


# ---------------------------------------------------------------- samplesheets


def test_valid_csv_samplesheet(tmp_path):
    r1 = write_fastq(tmp_path, "s1_R1.fastq")
    r2 = write_fastq(tmp_path, "s1_R2.fastq")
    sheet = write_sheet(
        tmp_path,
        "samples.csv",
        ["sample", "fastq_1", "fastq_2"],
        [["s1", r1.name, r2.name]],
    )
    assert validate_inputs({"samplesheet": str(sheet)}) == []


def test_valid_tsv_samplesheet(tmp_path):
    r1 = write_fastq(tmp_path, "s1_R1.fastq")
    sheet = write_sheet(
        tmp_path,
        "samples.tsv",
        ["sample", "fastq_1"],
        [["s1", r1.name]],
        delimiter="\t",
    )
    assert validate_inputs({"samplesheet": str(sheet)}) == []


def test_samplesheet_missing_sample_column(tmp_path):
    r1 = write_fastq(tmp_path, "s1.fastq")
    sheet = write_sheet(tmp_path, "samples.csv", ["id", "fastq_1"], [["s1", r1.name]])
    problems = validate_inputs({"samplesheet": str(sheet)})
    assert problems == ["samplesheet 'samplesheet': missing required 'sample' column"]


def test_samplesheet_missing_data_column(tmp_path):
    sheet = write_sheet(tmp_path, "samples.csv", ["sample", "condition"], [["s1", "ctrl"]])
    problems = validate_inputs({"samplesheet": str(sheet)})
    assert len(problems) == 1
    assert "at least one of" in problems[0]


def test_samplesheet_duplicate_sample_ids(tmp_path):
    r1 = write_fastq(tmp_path, "s1.fastq")
    sheet = write_sheet(
        tmp_path,
        "samples.csv",
        ["sample", "fastq_1"],
        [["s1", r1.name], ["s1", r1.name]],
    )
    problems = validate_inputs({"samplesheet": str(sheet)})
    assert any("duplicate sample id 's1'" in problem for problem in problems)


def test_samplesheet_referenced_fastq_must_exist(tmp_path):
    sheet = write_sheet(
        tmp_path,
        "samples.csv",
        ["sample", "fastq_1"],
        [["s1", "gone.fastq"]],
    )
    problems = validate_inputs({"samplesheet": str(sheet)})
    assert len(problems) == 1
    assert "referenced path does not exist: gone.fastq" in problems[0]


def test_samplesheet_unpaired_mix_rejected(tmp_path):
    r1 = write_fastq(tmp_path, "s1_R1.fastq")
    r2 = write_fastq(tmp_path, "s1_R2.fastq")
    sheet = write_sheet(
        tmp_path,
        "samples.csv",
        ["sample", "fastq_1", "fastq_2"],
        [["s1", r1.name, r2.name], ["s2", r1.name, ""]],
    )
    problems = validate_inputs({"samplesheet": str(sheet)})
    assert any("paired-end consistency" in problem for problem in problems)


def test_samplesheet_all_rows_unpaired_is_valid(tmp_path):
    r1 = write_fastq(tmp_path, "s1_R1.fastq")
    sheet = write_sheet(
        tmp_path,
        "samples.csv",
        ["sample", "fastq_1", "fastq_2"],
        [["s1", r1.name, ""], ["s2", r1.name, ""]],
    )
    assert validate_inputs({"samplesheet": str(sheet)}) == []


# ---------------------------------------------------------------- runner integration


def test_runner_rejects_bad_inputs_before_nextflow(tmp_path):
    config, marker = make_fake_nextflow(tmp_path)
    sheet = write_sheet(
        tmp_path,
        "samples.csv",
        ["sample", "fastq_1"],
        [["s1", "missing.fastq"]],
    )
    with pytest.raises(ValueError, match=r"input validation failed.*referenced path"):
        run_pipeline(make_request({"samplesheet": str(sheet)}), config)
    assert not marker.exists(), "nextflow must not be invoked for invalid inputs"
    assert not (tmp_path / "work").exists(), "no run work dir for invalid inputs"


def test_runner_rejects_missing_input_path_before_nextflow(tmp_path):
    config, marker = make_fake_nextflow(tmp_path)
    missing = tmp_path / "missing.fastq"
    with pytest.raises(ValueError, match=f"path does not exist: {missing}"):
        run_pipeline(make_request({"reads": str(missing)}), config)
    assert not marker.exists(), "nextflow must not be invoked for invalid inputs"


def test_runner_accepts_valid_inputs(tmp_path):
    config, marker = make_fake_nextflow(tmp_path)
    fastq = write_fastq(tmp_path, "a.fastq")
    handle = run_pipeline(make_request({"reads": str(fastq)}), config)
    from loom.runner.nextflow import wait

    try:
        assert wait(handle, timeout_s=10) == 0
    finally:
        from loom.runner.nextflow import unregister_run

        unregister_run(handle.run_id)
    assert marker.exists()
