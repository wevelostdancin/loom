"""Tests for file-backed expected results (§12): parsing + verdict wiring."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from loom.app.session_graph import _extract_metric_outputs
from loom.core.config import LoomConfig
from loom.provenance.expected import load_expected_results
from loom.provenance.finalize import finalize_provenance
from loom.provenance.verdict import Verdict, compute_verdict
from loom.registry.enums import AnalysisType
from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec, ExpectedResults, PipelineSpec, load_pipeline
from loom.server.events import EventBus
from loom.server.store import SessionStore

ROOT = Path(__file__).resolve().parents[1]
RNASEQ_PIPELINE = ROOT / "pipelines" / "rnaseq-de-rice" / "pipeline.yaml"
AMPLISEQ_PIPELINE = ROOT / "pipelines" / "ampliseq-16s-soil" / "pipeline.yaml"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# --- formats -------------------------------------------------------------------


class TestExpectedResultFiles:
    def test_txt_gene_list(self, tmp_path: Path) -> None:
        _write(tmp_path / "genes.txt", "Os01g1\n# comment\n\nOs02g2\n  Os03g3  \n")
        loaded = load_expected_results(ExpectedResults(de_genes="genes.txt"), tmp_path)
        assert loaded["de_genes"] == {"Os01g1", "Os02g2", "Os03g3"}
        assert loaded["thresholds"] == {}

    def test_tsv_with_header(self, tmp_path: Path) -> None:
        _write(tmp_path / "log2fc.tsv", "gene\tlog2FC\nOs01g1\t2.0\nOs02g2\t-1.5\n")
        loaded = load_expected_results(ExpectedResults(log2fc="log2fc.tsv"), tmp_path)
        assert loaded["log2fc"] == {"Os01g1": 2.0, "Os02g2": -1.5}

    def test_tsv_without_header(self, tmp_path: Path) -> None:
        _write(tmp_path / "log2fc.tsv", "Os01g1\t2.0\nOs02g2\t-1.5\n")
        loaded = load_expected_results(ExpectedResults(log2fc="log2fc.tsv"), tmp_path)
        assert loaded["log2fc"] == {"Os01g1": 2.0, "Os02g2": -1.5}

    def test_csv_with_header(self, tmp_path: Path) -> None:
        _write(tmp_path / "log2fc.csv", "gene,log2_fc\nOs01g1,2.0\nOs02g2,-1.5\n")
        loaded = load_expected_results(ExpectedResults(log2fc="log2fc.csv"), tmp_path)
        assert loaded["log2fc"] == {"Os01g1": 2.0, "Os02g2": -1.5}

    def test_csv_gene_set(self, tmp_path: Path) -> None:
        _write(tmp_path / "genes.csv", "gene,log2fc\nOs01g1,2.0\nOs02g2,-1.5\n")
        loaded = load_expected_results(ExpectedResults(de_genes="genes.csv"), tmp_path)
        assert loaded["de_genes"] == {"Os01g1", "Os02g2"}

    def test_undeclared_file_is_omitted(self, tmp_path: Path) -> None:
        loaded = load_expected_results(ExpectedResults(), tmp_path)
        assert set(loaded) == {"thresholds"}

    def test_missing_file_is_omitted(self, tmp_path: Path) -> None:
        loaded = load_expected_results(ExpectedResults(de_genes="missing.txt"), tmp_path)
        assert set(loaded) == {"thresholds"}

    def test_malformed_value_reports_line_number(self, tmp_path: Path) -> None:
        _write(tmp_path / "log2fc.tsv", "gene\tlog2fc\nOs01g1\t2.0\nOs02g2\tnot-a-number\n")
        with pytest.raises(ValueError, match=r"log2fc\.tsv:3:"):
            load_expected_results(ExpectedResults(log2fc="log2fc.tsv"), tmp_path)

    def test_duplicate_label_conflict(self, tmp_path: Path) -> None:
        _write(tmp_path / "log2fc.tsv", "Os01g1\t1.0\nOs01g1\t2.0\n")
        with pytest.raises(ValueError, match=r"log2fc\.tsv:2: duplicate label 'Os01g1'"):
            load_expected_results(ExpectedResults(log2fc="log2fc.tsv"), tmp_path)

    def test_duplicate_same_value_is_accepted(self, tmp_path: Path) -> None:
        _write(tmp_path / "log2fc.tsv", "Os01g1\t1.0\nOs01g1\t1.0\n")
        loaded = load_expected_results(ExpectedResults(log2fc="log2fc.tsv"), tmp_path)
        assert loaded["log2fc"] == {"Os01g1": 1.0}

    def test_depth_and_rank(self, tmp_path: Path) -> None:
        """Nested relative paths resolve from the manifest directory."""
        _write(tmp_path / "paper" / "genera.txt", "Bacillus\nPseudomonas\n")
        loaded = load_expected_results(ExpectedResults(taxa_genus="paper/genera.txt"), tmp_path)
        assert loaded["taxa_genus"] == {"Bacillus", "Pseudomonas"}


# --- verdict integration ---------------------------------------------------------


class TestVerdictOverFiles:
    def _ground_truth(self, tmp_path: Path) -> dict[str, Any]:
        genes = _write(tmp_path / "genes.txt", "G1\nG2\nG3\n")
        values = _write(tmp_path / "log2fc.tsv", "gene\tlog2fc\nG1\t2.0\nG2\t-1.0\nG3\t0.5\n")
        return load_expected_results(
            ExpectedResults(de_genes=genes.name, log2fc=values.name), tmp_path
        )

    def test_log2fc_correlation_end_to_end(self, tmp_path: Path) -> None:
        loaded = self._ground_truth(tmp_path)
        thresholds = dict(loaded["thresholds"])
        thresholds.update({"overlap_de_genes": 0.8, "log2fc_correlation": 0.9})
        outputs = {
            "de_genes": ["G1", "G2", "G3"],
            "log2fc": {"G1": 4.0, "G2": -2.0, "G3": 1.0},
        }
        result = compute_verdict(loaded, outputs, thresholds, analysis_type=AnalysisType.RNASEQ_DE)
        assert result.verdict is Verdict.REPRODUCED
        correlation = next(m for m in result.metrics if m.name == "log2fc_correlation")
        assert correlation.value == pytest.approx(1.0)
        assert correlation.passed

    def test_threshold_override_changes_verdict(self, tmp_path: Path) -> None:
        _write(tmp_path / "genes.txt", "G1\nG2\nG3\nG4\n")
        ground_truth = load_expected_results(ExpectedResults(de_genes="genes.txt"), tmp_path)
        outputs = {"de_genes": ["G1", "G2", "G3"]}  # 3/4 = 0.75
        thresholds = {"overlap_de_genes": 0.8}
        failed = compute_verdict(
            ground_truth, outputs, thresholds, analysis_type=AnalysisType.RNASEQ_DE
        )
        assert failed.verdict is Verdict.NOT_REPRODUCED_UNEXPLAINED
        passed = compute_verdict(
            ground_truth,
            outputs,
            thresholds,
            analysis_type=AnalysisType.RNASEQ_DE,
            metric_overrides={"overlap_de_genes": 0.5},
        )
        assert passed.verdict is Verdict.REPRODUCED

    def test_explained_yields_not_reproduced_explained(self, tmp_path: Path) -> None:
        _write(tmp_path / "genes.txt", "G1\nG2\nG3\nG4\n")
        ground_truth = load_expected_results(ExpectedResults(de_genes="genes.txt"), tmp_path)
        result = compute_verdict(
            ground_truth,
            {"de_genes": ["G1"]},
            {"overlap_de_genes": 0.8},
            analysis_type=AnalysisType.RNASEQ_DE,
            explained="batch effect in the reference run",
        )
        assert result.verdict is Verdict.NOT_REPRODUCED_EXPLAINED
        assert result.explanation == "batch effect in the reference run"


# --- finalize wiring ---------------------------------------------------------------


class TestFinalizeFailedRun:
    def test_failed_run_still_leaves_provenance(self, tmp_path: Path) -> None:
        """A failed pipeline run must still write a verdict and its trace (12, 13.2)."""
        _write(tmp_path / "work" / "trace.txt", "task_id\tstatus\n1\tCOMPLETED\n")
        verdict = _finalize(
            tmp_path,
            session_id="sess-failed-provenance",
            genes=("G1", "G2", "G3", "G4"),
            outputs={},
            values_extra={
                "run_result": {
                    "run_id": "r1",
                    "work_dir": str(tmp_path / "work"),
                    "exit_code": 1,
                }
            },
        )
        assert verdict["verdict"] == Verdict.NOT_REPRODUCED_EXPLAINED.value

    def test_no_metrics_and_successful_run_skips_verdict(self, tmp_path: Path) -> None:
        """Without any evaluable metric no verdict is persisted (no false negative)."""
        analysis = AnalysisSpec(
            schema_version=1,
            pipeline="rnaseq-de-rice",
            session="sess-no-metrics",
            inputs={},
            ground_truth={"de_genes": "G1,G2"},
        )
        pipeline = load_pipeline(RNASEQ_PIPELINE).model_copy(update={"thresholds": {}})
        config = LoomConfig(db_path=str(tmp_path / "loom.db"), artifact_root=str(tmp_path))
        store = SessionStore(str(tmp_path / "loom.db"))
        store.create_session("sess-no-metrics", source="interactive")
        finalize_provenance(
            store,
            EventBus(store),
            config,
            "sess-no-metrics",
            SimpleNamespace(values={"outputs": {}}),
            (analysis, pipeline, RegistryIndex(ROOT / "pipelines")),
            manifest_dir=tmp_path,
        )
        assert store.get_latest_verdict("sess-no-metrics") is None


def _finalize(
    tmp_path: Path,
    *,
    session_id: str,
    genes: tuple[str, ...],
    outputs: dict[str, Any],
    metrics: dict[str, float] | None = None,
    values_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _write(tmp_path / "data" / "genes.txt", "\n".join(genes) + "\n")
    _write(
        tmp_path / "data" / "log2fc.tsv",
        "gene\tlog2fc\n" + "".join(f"{gene}\t{index + 1}.0\n" for index, gene in enumerate(genes)),
    )
    analysis = AnalysisSpec(
        schema_version=1,
        pipeline="rnaseq-de-rice",
        session=session_id,
        inputs={},
        ground_truth={"de_genes": "WRONG1,WRONG2"},  # expected_results take precedence
        expected_results=ExpectedResults(
            de_genes="data/genes.txt", log2fc="data/log2fc.tsv", metrics=metrics or {}
        ),
    )
    pipeline: PipelineSpec = load_pipeline(RNASEQ_PIPELINE)
    config = LoomConfig(db_path=str(tmp_path / "loom.db"), artifact_root=str(tmp_path))
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session(session_id, source="interactive")
    events = EventBus(store)
    snapshot = SimpleNamespace(values={"outputs": outputs, **(values_extra or {})})
    finalize_provenance(
        store,
        events,
        config,
        session_id,
        snapshot,
        (analysis, pipeline, RegistryIndex(ROOT / "pipelines")),
        manifest_dir=tmp_path,
    )
    verdict = store.get_latest_verdict(session_id)
    assert verdict is not None
    return verdict


class TestFinalizeExpectedResults:
    def test_expected_file_ground_truth_and_threshold_override(self, tmp_path: Path) -> None:
        verdict = _finalize(
            tmp_path,
            session_id="sess-file-override",
            genes=("G1", "G2", "G3", "G4"),
            outputs={
                "de_genes": ["G1", "G2", "G3"],  # 3/4 < pipeline 0.8
                "log2fc": {"G1": 1.0, "G2": 2.0, "G3": 3.0},
            },
            metrics={"overlap_de_genes": 0.5},
        )
        assert verdict["verdict"] == Verdict.REPRODUCED.value

    def test_interpret_findings_reach_explained(self, tmp_path: Path) -> None:
        verdict = _finalize(
            tmp_path,
            session_id="sess-file-explained",
            genes=("G1", "G2", "G3", "G4"),
            outputs={"de_genes": ["G1"]},
            values_extra={
                "verdict_hint": "not_reproduced",
                "key_findings": ["batch effect in the reference run"],
            },
        )
        assert verdict["verdict"] == Verdict.NOT_REPRODUCED_EXPLAINED.value


# --- 16S pipeline ------------------------------------------------------------------


class TestAmpliseqPipelineMetric:
    def test_pipeline_declares_evaluated_metric_key(self) -> None:
        spec = load_pipeline(AMPLISEQ_PIPELINE)
        assert spec.thresholds == {"overlap_taxa_genus": 0.8}
        assert spec.analysis_type is AnalysisType.METAGENOMICS_16S

    def test_genus_metric_is_evaluated_and_reproduced(self, tmp_path: Path) -> None:
        spec = load_pipeline(AMPLISEQ_PIPELINE)
        _write(
            tmp_path / "results" / "taxonomy" / "taxonomy.tsv",
            "feature_id\tgenus\nF1\tBacillus\nF2\tPseudomonas\nF3\tRhizobium\n",
        )
        outputs = _extract_metric_outputs(spec, tmp_path)
        assert outputs["taxa_genus"] == ["Bacillus", "Pseudomonas", "Rhizobium"]
        _write(tmp_path / "genera.txt", "Bacillus\nPseudomonas\nRhizobium\n")
        ground_truth = load_expected_results(ExpectedResults(taxa_genus="genera.txt"), tmp_path)
        result = compute_verdict(
            ground_truth,
            outputs,
            spec.thresholds,
            analysis_type=spec.analysis_type,
        )
        assert [metric.name for metric in result.metrics] == ["overlap_taxa_genus"]
        genus = result.metrics[0]
        assert genus.value == pytest.approx(1.0)
        assert genus.passed
        assert result.verdict is Verdict.REPRODUCED


def test_txt_with_bom_is_parsed(tmp_path):
    from loom.provenance.expected import load_expected_results
    from loom.registry.loader import ExpectedResults

    path = tmp_path / "de.txt"
    path.write_text("\ufeffOs01g0100100\nOs01g0100200\n", encoding="utf-8")
    loaded = load_expected_results(ExpectedResults(de_genes="de.txt"), tmp_path)
    assert loaded["de_genes"] == {"Os01g0100100", "Os01g0100200"}


def test_deseq2_log2foldchange_column_is_recognised(tmp_path):
    from loom.provenance.expected import load_expected_results
    from loom.registry.loader import ExpectedResults

    path = tmp_path / "deseq.tsv"
    path.write_text(
        "gene\tlog2FoldChange\tpadj\nOs01g0100100\t2.5\t0.01\nOs01g0100200\t-1.5\t0.02\n",
        encoding="utf-8",
    )
    loaded = load_expected_results(ExpectedResults(log2fc="deseq.tsv"), tmp_path)
    assert loaded["log2fc"] == {"Os01g0100100": 2.5, "Os01g0100200": -1.5}
