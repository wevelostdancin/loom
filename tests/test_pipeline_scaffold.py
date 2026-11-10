"""`loom pipeline new`: scaffolding that produces a manifest which already validates."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from loom.cli.main import app
from loom.registry.enums import AnalysisType
from loom.registry.loader import load_pipeline
from loom.registry.scaffold import scaffold_pipeline

SHIPPED = Path(__file__).resolve().parents[1] / "pipelines"


def test_minimal_scaffold_validates_and_explains_itself(tmp_path):
    manifest = scaffold_pipeline(
        "demo-rnaseq", analysis_type=AnalysisType.RNASEQ_DE, pipelines_dir=tmp_path
    )
    spec = load_pipeline(manifest)
    assert spec.name == "demo-rnaseq"
    assert spec.analysis_type is AnalysisType.RNASEQ_DE
    # A fresh scaffold is not trusted yet: no selector visibility, no runs.
    assert spec.tier == "optional"
    assert spec.status == "draft"
    text = manifest.read_text(encoding="utf-8")
    assert "TODO" in text
    readme = manifest.parent / "README.md"
    assert readme.is_file()
    assert "loom validate" in readme.read_text(encoding="utf-8")


def test_scaffold_inherits_the_reviewed_pin_and_thresholds(tmp_path):
    manifest = scaffold_pipeline(
        "new-rnaseq", analysis_type=AnalysisType.RNASEQ_DE, pipelines_dir=SHIPPED
    )
    try:
        spec = load_pipeline(manifest)
        assert spec.nextflow.pipeline == "nf-core/rnaseq"
        assert spec.nextflow.revision not in ("", "TODO")
        assert "overlap_de_genes" in spec.thresholds
        assert spec.parameters, "template parameters should be carried over"
    finally:
        for path in manifest.parent.iterdir():
            path.unlink()
        manifest.parent.rmdir()


def test_scaffold_refuses_to_overwrite_without_force(tmp_path):
    manifest = scaffold_pipeline(
        "keep-me", analysis_type=AnalysisType.RNASEQ_DE, pipelines_dir=tmp_path
    )
    with pytest.raises(FileExistsError, match="--force"):
        scaffold_pipeline("keep-me", analysis_type=AnalysisType.RNASEQ_DE, pipelines_dir=tmp_path)
    scaffold_pipeline(
        "keep-me", analysis_type=AnalysisType.RNASEQ_DE, pipelines_dir=tmp_path, force=True
    )
    assert load_pipeline(manifest).name == "keep-me"


def test_scaffold_rejects_an_invalid_slug(tmp_path):
    with pytest.raises(ValueError):
        scaffold_pipeline(
            "Not A Slug", analysis_type=AnalysisType.RNASEQ_DE, pipelines_dir=tmp_path
        )


def test_cli_creates_the_manifest_and_reports_next_steps(tmp_path):
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["pipeline", "new", "cli-pipeline", "--analysis-type", "rnaseq_de", "--dir", str(tmp_path)],
    )
    assert result.exit_code == 0, result.stdout
    manifest = tmp_path / "cli-pipeline" / "pipeline.yaml"
    assert manifest.is_file()
    assert "loom validate" in result.stdout
    assert load_pipeline(manifest).nextflow.pipeline == "nf-core/rnaseq"


def test_cli_reports_an_existing_manifest_instead_of_a_traceback(tmp_path):
    scaffold_pipeline("taken", analysis_type=AnalysisType.RNASEQ_DE, pipelines_dir=tmp_path)
    result = CliRunner().invoke(
        app, ["pipeline", "new", "taken", "--analysis-type", "rnaseq_de", "--dir", str(tmp_path)]
    )
    assert result.exit_code == 1
    assert "--force" in result.output
    assert "Traceback" not in result.output
