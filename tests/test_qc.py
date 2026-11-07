"""QC pipeline and quality-verdict tests (no Nextflow runs)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from loom.provenance.outputs import extract_metric_outputs
from loom.provenance.verdict import (
    Verdict,
    VerdictCategory,
    compute_qc_verdict,
)
from loom.registry.loader import load_pipeline

ROOT = Path(__file__).resolve().parents[1]
PIPELINE = ROOT / "pipelines" / "qc-fastq" / "pipeline.yaml"
SCRIPT = ROOT / "pipelines" / "qc-fastq" / "bin" / "qc_fastq.py"
THRESHOLDS = {
    "q30_fraction_min": 0.8,
    "per_base_quality_min": 20,
    "duplication_rate_max": 0.5,
    "adapter_contamination_max": 0.05,
}


def _fastq(path: Path, *, reads: int = 7, quality: str = "I") -> None:
    with path.open("w", encoding="utf-8") as handle:
        for index in range(reads):
            sequence = ("ACGT" * 8)[:28] + f"{index:04d}"
            handle.write(f"@read{index}\n{sequence}\n+\n{quality * 32}\n")


def test_qc_pipeline_manifest_is_valid() -> None:
    spec = load_pipeline(PIPELINE)

    assert spec.name == "qc-fastq"
    assert spec.analysis_type.value == "qc_assessment"
    assert spec.reference_required is False
    assert {entry.format for entry in spec.expected_outputs} == {"json", "html"}


def test_qc_script_produces_metrics(tmp_path: Path) -> None:
    reads = tmp_path / "reads"
    reads.mkdir()
    _fastq(reads / "S1.fastq")
    sheet = tmp_path / "samplesheet.csv"
    sheet.write_text("sample,fastq_1\nS1,reads/S1.fastq\n", encoding="utf-8")
    out = tmp_path / "results"

    completed = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--samplesheet",
            str(sheet),
            "--outdir",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    summary = json.loads((out / "qc_summary.json").read_text(encoding="utf-8"))
    assert summary["reads_total"] == 7
    assert summary["q30_fraction"] == 1.0
    assert summary["per_base_quality"] == 40.0
    assert summary["duplication_rate"] == 0.0
    assert summary["adapter_contamination"] == 0.0
    assert (out / "qc_report.html").is_file()


def test_json_outputs_are_extracted_for_verdict(tmp_path: Path) -> None:
    spec = load_pipeline(PIPELINE)
    results = tmp_path / "results"
    results.mkdir()
    (results / "qc_summary.json").write_text(
        json.dumps(
            {
                "reads_total": 1200,
                "q30_fraction": 0.92,
                "per_base_quality": 34.0,
                "duplication_rate": 0.1,
                "adapter_contamination": 0.0,
            }
        ),
        encoding="utf-8",
    )

    outputs = extract_metric_outputs(spec, tmp_path)

    assert outputs["reads_total"] == 1200
    assert outputs["q30_fraction"] == 0.92


def test_qc_verdicts_are_separate_from_reproducibility() -> None:
    base = {
        "reads_total": 5000,
        "q30_fraction": 0.9,
        "per_base_quality": 32.0,
        "duplication_rate": 0.2,
        "adapter_contamination": 0.01,
    }
    passed = compute_qc_verdict(base, THRESHOLDS)
    assert passed.verdict is Verdict.QC_PASS
    assert passed.category is VerdictCategory.QUALITY

    warned = compute_qc_verdict({**base, "q30_fraction": 0.78}, THRESHOLDS)
    assert warned.verdict is Verdict.QC_WARN

    failed = compute_qc_verdict({**base, "q30_fraction": 0.5}, THRESHOLDS)
    assert failed.verdict is Verdict.QC_FAIL

    unverifiable = compute_qc_verdict({**base, "reads_total": 10}, THRESHOLDS)
    assert unverifiable.verdict is Verdict.QC_UNVERIFIABLE

    missing = compute_qc_verdict({}, THRESHOLDS)
    assert missing.verdict is Verdict.QC_UNVERIFIABLE


def _preflight_driver(tmp_path: Path, metrics: dict, *, calls: list | None = None):
    from loom.app.plan_driver import PlanDriver
    from loom.core.config import NextflowConfig
    from loom.execution.executor import StepExecution
    from loom.execution.models import PlanLimits, RunState
    from loom.execution.service import PlanService
    from loom.registry.index import RegistryIndex
    from loom.registry.loader import AnalysisSpec, load_pipeline
    from loom.server.store import SessionStore

    calls = calls if calls is not None else []

    class QCRunner:
        """Writes the QC summary the preflight reads; records every launch."""

        def run(self, step, inputs, token, *, run_id, work_dir):
            work_dir = Path(work_dir)
            work_dir.mkdir(parents=True, exist_ok=True)
            calls.append((step.pipeline, str(work_dir)))
            results = work_dir / "results"
            results.mkdir(parents=True, exist_ok=True)
            (results / "qc_summary.json").write_text(json.dumps(metrics), encoding="utf-8")
            (results / "qc_report.html").write_text("<html>qc</html>", encoding="utf-8")
            return StepExecution(state=RunState.SUCCEEDED, exit_code=0, work_dir=work_dir, pid=4242)

    analysis = AnalysisSpec.model_validate(
        {
            "schema_version": 1,
            "pipeline": "rnaseq-de-rice",
            "session": "qc-gate",
            "inputs": {"samplesheet": "data/samplesheet.csv"},
            "parameters": {"contrast": "stress_vs_control"},
            "follow_up": None,
        }
    )
    pipeline = load_pipeline(ROOT / "pipelines" / "rnaseq-de-rice" / "pipeline.yaml")
    # The manifest input must exist: the executor hashes literal inputs before
    # any launch and refuses a path it cannot resolve.
    sheet = tmp_path / "data" / "samplesheet.csv"
    sheet.parent.mkdir(parents=True, exist_ok=True)
    sheet.write_text("sample,fastq_1\nS1,reads/S1.fastq\n", encoding="utf-8")
    registry = RegistryIndex(str(ROOT / "pipelines"))
    config = NextflowConfig(work_dir=str(tmp_path / "nextflow"))
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session("qc-gate", source="interactive")
    service = PlanService(
        store,
        registry,
        session_id="qc-gate",
        workspace=tmp_path,
        read_roots=(tmp_path, registry.path),
        limits=PlanLimits(max_parallel=1, memory_budget_gb=64.0),
        step_runner=QCRunner(),
        base_work_dir=config.work_dir,
        owner_instance_id="owner-qc",
        boot_id="boot-qc",
    )
    from loom.registry.references import ReferenceEntry

    driver = PlanDriver(
        session_id="qc-gate",
        analysis=analysis,
        pipeline=pipeline,
        # The main pipeline requires a reference; a pinned one keeps the policy
        # check out of the way (the fake runner never reads the reference).
        reference=ReferenceEntry(
            organism="Oryza_sativa",
            assembly="IRGSP-1.0",
            source="Ensembl Plants",
            source_release="release 59",
            sha256="a" * 64,
            annotation_quality="high",
        ),
        registry=registry,
        chain=None,
        nextflow_config=config,
        plan_service=service,
        preflight_qc=True,
    )
    return driver, calls


def test_preflight_qc_passes_without_a_gate(tmp_path: Path) -> None:
    metrics = {
        "reads_total": 5000,
        "q30_fraction": 0.9,
        "per_base_quality": 32.0,
        "duplication_rate": 0.2,
        "adapter_contamination": 0.01,
    }
    driver, calls = _preflight_driver(tmp_path, metrics)

    outcome = driver.run()

    assert outcome.pending is None
    assert outcome.values["qc_preflight"]["verdict"] == "qc_pass"
    assert calls and calls[0][0] == "qc-fastq"


def test_preflight_qc_pauses_for_bad_data_and_human_override_skips(tmp_path: Path) -> None:
    metrics = {
        "reads_total": 5000,
        "q30_fraction": 0.4,
        "per_base_quality": 12.0,
        "duplication_rate": 0.9,
        "adapter_contamination": 0.2,
    }
    driver, calls = _preflight_driver(tmp_path, metrics)

    outcome = driver.run()

    assert outcome.pending is not None
    assert outcome.pending["type"] == "qc_gate"
    assert outcome.pending["content"]["verdict"] == "qc_fail"
    # The main pipeline never started while the gate was open.
    assert [pipeline for pipeline, _ in calls] == ["qc-fastq"]

    approved = driver.run(approved_type="qc_gate", qc_approved=True)

    assert approved.pending is None
    # The preflight ran once; the approved gate lets the main pipeline run.
    assert [pipeline for pipeline, _ in calls] == ["qc-fastq", "rnaseq-de-rice"]


def test_duplication_threshold_is_an_upper_bound() -> None:
    metrics = {
        "reads_total": 5000,
        "q30_fraction": 0.9,
        "per_base_quality": 32.0,
        "duplication_rate": 0.9,
        "adapter_contamination": 0.0,
    }

    result = compute_qc_verdict(metrics, THRESHOLDS)

    row = next(item for item in result.metrics if item.name == "duplication_rate")
    assert row.direction == "max"
    assert row.passed is False
    assert result.verdict is Verdict.QC_FAIL
