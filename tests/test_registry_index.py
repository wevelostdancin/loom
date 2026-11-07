"""Tests for the registry index (tech-spec §7, §17)."""

from pathlib import Path

import pytest
import yaml

from loom.registry.enums import AnalysisType
from loom.registry.index import RegistryIndex
from loom.registry.loader import PipelineSpec

REPO_ROOT = Path(__file__).resolve().parents[1]
PIPELINES_PATH = REPO_ROOT / "pipelines"
RICE_PIPELINE = PIPELINES_PATH / "rnaseq-de-rice" / "pipeline.yaml"


@pytest.fixture
def index() -> RegistryIndex:
    return RegistryIndex(PIPELINES_PATH)


class TestRegistryIndexOnRealPipelines:
    def test_entries_contains_rnaseq_de_rice(self, index: RegistryIndex) -> None:
        entries = index.entries()
        assert len(entries) == 5
        qc = index.get("qc-fastq")
        assert qc.analysis_type == AnalysisType.QC_ASSESSMENT
        assert qc.reference_required is False
        entry = next(e for e in entries if e.name == "rnaseq-de-rice")
        assert entry.version == "1.0.0"
        assert entry.analysis_type == AnalysisType.RNASEQ_DE
        assert entry.input_types == ["fastq", "counts_matrix"]
        assert entry.organism_scope == ["Oryza_sativa"]
        assert entry.reference_required is True

    def test_entries_contains_ampliseq_16s_soil(self, index: RegistryIndex) -> None:
        spec = index.get("ampliseq-16s-soil")
        assert spec.analysis_type == AnalysisType.METAGENOMICS_16S
        assert spec.input_types == ["fastq"]
        assert spec.reference_required is True
        assert spec.nextflow.pipeline == "nf-core/ampliseq"

    def test_entries_contains_reference_free_fetchngs(self, index: RegistryIndex) -> None:
        spec = index.get("fetchngs")
        assert spec.analysis_type == AnalysisType.DATA_RETRIEVAL
        assert spec.reference_required is False
        assert spec.tier == "core"
        assert spec.selector_visible is True
        assert spec.nextflow.pipeline == "nf-core/fetchngs"

    def test_entries_contains_sarek_variant_calling(self, index: RegistryIndex) -> None:
        spec = index.get("sarek")
        assert spec.analysis_type == AnalysisType.VARIANT_CALLING
        assert spec.reference_required is True
        assert spec.tier == "core"
        assert spec.nextflow.pipeline == "nf-core/sarek"

    def test_no_errors_on_valid_registry(self, index: RegistryIndex) -> None:
        assert index.errors() == []

    def test_every_listed_pipeline_has_an_explicit_state(self, index: RegistryIndex) -> None:
        """The listing never drops a manifest: it names the state instead."""
        states = {entry.name: entry.state for entry in index.all_entries()}

        assert len(states) == 14
        assert states["sarek"] == "executable"
        assert states["qc-fastq"] == "executable"
        assert states["bacass"] == "draft"
        assert states["funcscan"] == "draft"
        assert states["mlst"] == "draft"
        assert set(states.values()) <= {"executable", "draft", "unavailable"}

    def test_get_returns_full_spec(self, index: RegistryIndex) -> None:
        spec = index.get("rnaseq-de-rice")
        assert spec.nextflow.pipeline == "nf-core/rnaseq"
        assert spec.nextflow.revision == "3.14.0"

    def test_get_unknown_name_raises_key_error(self, index: RegistryIndex) -> None:
        with pytest.raises(KeyError, match="no-such-pipeline"):
            index.get("no-such-pipeline")

    def test_by_analysis_type(self, index: RegistryIndex) -> None:
        assert len(index.by_analysis_type(AnalysisType.RNASEQ_DE)) == 1
        assert index.by_analysis_type(AnalysisType.GWAS) == []

    def test_summary_for_llm_contains_classification_fields(self, index: RegistryIndex) -> None:
        summary = index.summary_for_llm()
        assert "rnaseq-de-rice" in summary
        assert "rnaseq_de" in summary
        assert "Дифференциальная экспрессия" in summary
        assert "fastq" in summary

    def test_verdict_capability_requires_thresholds_and_output_globs(
        self, index: RegistryIndex
    ) -> None:
        assert index.get("qc-fastq").verdict_capable is True
        assert index.get("sarek").verdict_capable is False

        payload = yaml.safe_load(RICE_PIPELINE.read_text(encoding="utf-8"))
        payload["expected_outputs"] = []
        assert PipelineSpec.model_validate(payload).verdict_capable is False


class TestRegistryIndexErrorPolicy:
    def test_missing_path_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError, match="not a directory"):
            RegistryIndex(tmp_path / "does-not-exist")

    def test_invalid_yaml_collected_not_fatal(self, tmp_path: Path) -> None:
        broken = tmp_path / "broken"
        broken.mkdir()
        (broken / "pipeline.yaml").write_text("name: [unclosed", encoding="utf-8")

        index = RegistryIndex(tmp_path)

        assert index.entries() == []
        errors = index.errors()
        assert len(errors) == 1
        error_path, message = errors[0]
        assert error_path == broken / "pipeline.yaml"
        assert message

    def test_invalid_schema_collected_not_fatal(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad-schema"
        bad.mkdir()
        (bad / "pipeline.yaml").write_text("schema_version: 1\nname: BAD_NAME\n", encoding="utf-8")

        index = RegistryIndex(tmp_path)

        assert index.entries() == []
        assert len(index.errors()) == 1

    def test_an_approved_pipeline_with_a_missing_local_script_is_unavailable(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "pipelines"
        directory = root / "missing-script"
        directory.mkdir(parents=True)
        (directory / "pipeline.yaml").write_text(
            """\
schema_version: 1
name: missing-script
version: 1.0.0
description: approved manifest whose script was not shipped
analysis_type: preprocessing
organism_scope: []
input_types: [fastq]
reference_required: false
tier: optional
nextflow:
  pipeline: pipelines/local/missing.nf
  revision: "missing-v1"
parameters: []
thresholds: {}
expected_outputs:
  - name: out
    path: results/out.txt
    format: txt
""",
            encoding="utf-8",
        )

        entry = RegistryIndex(root).all_entries()[0]

        assert entry.state == "unavailable"

    def test_valid_pipeline_survives_broken_sibling(self, tmp_path: Path) -> None:
        good = tmp_path / "good"
        good.mkdir()
        (good / "pipeline.yaml").write_text(RICE_PIPELINE.read_text(encoding="utf-8"))
        broken = tmp_path / "broken"
        broken.mkdir()
        (broken / "pipeline.yaml").write_text("{{{ not yaml", encoding="utf-8")

        index = RegistryIndex(tmp_path)

        assert [e.name for e in index.entries()] == ["rnaseq-de-rice"]
        assert len(index.errors()) == 1

    def test_duplicate_name_raises(self, tmp_path: Path) -> None:
        spec_text = RICE_PIPELINE.read_text(encoding="utf-8")
        for dirname in ("copy-a", "copy-b"):
            directory = tmp_path / dirname
            directory.mkdir()
            (directory / "pipeline.yaml").write_text(spec_text, encoding="utf-8")

        with pytest.raises(ValueError, match="duplicate pipeline name"):
            RegistryIndex(tmp_path)
