"""QC pipeline and quality-verdict tests (no Nextflow runs)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import yaml
from langchain_core.messages import AIMessage

from loom.provenance.outputs import extract_metric_outputs
from loom.provenance.verdict import (
    Verdict,
    VerdictCategory,
    compute_qc_verdict,
)
from loom.registry.loader import AnalysisSpec, load_pipeline
from tests.test_runner_service import wait_for_status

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


def _preflight_session(tmp_path: Path, metrics: dict, *, calls: list | None = None):
    """A session service whose QC preflight runs before the main pipeline.

    The real pipelines registry is used: the preflight compiles qc-fastq into
    its own revision, executes it through the one PlanExecutor and turns its
    metrics into the gate verdict.
    """
    from loom.core.config import LoomConfig, NextflowConfig
    from loom.execution.executor import StepExecution
    from loom.execution.models import RunState
    from loom.server.runner_service import SessionRunnerService
    from loom.server.store import SessionStore
    from tests.conftest import FakeLLM

    calls = calls if calls is not None else []

    class QCRunner:
        """Writes each step's declared outputs; records every launch."""

        def run(self, step, inputs, token, *, run_id, work_dir):
            work_dir = Path(work_dir)
            work_dir.mkdir(parents=True, exist_ok=True)
            calls.append((step.pipeline, str(work_dir)))
            # A verified success must leave its trace, or the done gate refuses
            # the session as un-auditable.
            (work_dir / "trace.txt").write_text(
                "task_id\thash\tprocess\ttag\tstatus\t%cpu\tpeak_rss\ttime\n"
                f"1\t0x1\t{step.pipeline.upper()}\t-\tCOMPLETED\t100.0%\t16 MB\t1s\n",
                encoding="utf-8",
            )
            results = work_dir / "results"
            results.mkdir(parents=True, exist_ok=True)
            if step.pipeline == "qc-fastq":
                (results / "qc_summary.json").write_text(json.dumps(metrics), encoding="utf-8")
                (results / "qc_report.html").write_text("<html>qc</html>", encoding="utf-8")
            else:
                de = results / "differential"
                de.mkdir(parents=True, exist_ok=True)
                (de / "de_genes.tsv").write_text("gene\tlog2fc\nGENE1\t1.0\n", encoding="utf-8")
                multiqc = results / "multiqc"
                multiqc.mkdir(parents=True, exist_ok=True)
                (multiqc / "multiqc.html").write_text("<html>mqc</html>", encoding="utf-8")
            return StepExecution(state=RunState.SUCCEEDED, exit_code=0, work_dir=work_dir, pid=4242)

    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    # The manifest input must exist: the executor hashes literal inputs before
    # any launch and refuses a path it cannot resolve.
    (data / "samplesheet.csv").write_text("sample,fastq_1\nS1,reads/S1.fastq\n", encoding="utf-8")
    # The main pipeline requires a reference; a pinned one keeps the policy
    # check out of the way (the fake runner never reads the reference).
    (tmp_path / "references.yaml").write_text(
        "\n".join(
            [
                "- organism: Oryza_sativa",
                "  assembly: IRGSP-1.0",
                "  source: Ensembl Plants",
                '  source_release: "release 59"',
                f"  sha256: {'a' * 64}",
                "  annotation_quality: high",
            ]
        ),
        encoding="utf-8",
    )
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        registry_path=str(ROOT / "pipelines"),
        references_path=str(tmp_path / "references.yaml"),
        artifact_root=str(tmp_path / "runs"),
        data_roots=[str(data)],
        nextflow=NextflowConfig(work_dir=str(tmp_path / "nextflow")),
        explore_requires_pipeline_approval=False,
        preflight_qc=True,
    )
    store = SessionStore(config.db_path)
    runner = QCRunner()
    service = SessionRunnerService(
        store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>done</solution>")]),
        step_runner=runner,
    )
    manifest = "\n".join(
        [
            "schema_version: 1",
            "pipeline: rnaseq-de-rice",
            "session: qc-gate",
            "inputs:",
            "  samplesheet: data/samplesheet.csv",
            "parameters:",
            "  contrast: stress_vs_control",
            "reference:",
            "  organism: Oryza_sativa",
            "  assembly: IRGSP-1.0",
            "  source: Ensembl Plants",
            '  source_release: "release 59"',
            "follow_up: null",
        ]
    )
    analysis = AnalysisSpec.model_validate(yaml.safe_load(manifest))
    store.create_session(
        "qc-gate",
        source="interactive",
        analysis_yaml=manifest,
        data_dir=str(data),
        manifest_dir=str(tmp_path),
    )
    return config, store, service, analysis, calls


def test_preflight_qc_passes_without_a_gate(tmp_path: Path) -> None:
    metrics = {
        "reads_total": 5000,
        "q30_fraction": 0.9,
        "per_base_quality": 32.0,
        "duplication_rate": 0.2,
        "adapter_contamination": 0.01,
    }
    _config, store, service, analysis, calls = _preflight_session(tmp_path, metrics)

    service.start_session("qc-gate", analysis)

    assert wait_for_status(store, "qc-gate", {"done", "failed", "waiting_hitl"}) == "done"
    assert [pipeline for pipeline, _ in calls] == ["qc-fastq", "rnaseq-de-rice"]
    # The preflight verdict is a recorded artifact of the session.
    kinds = [row["kind"] for row in store.get_artifacts("qc-gate")]
    assert "qc_preflight" in kinds


def test_preflight_qc_pauses_for_bad_data_and_human_override_skips(tmp_path: Path) -> None:
    metrics = {
        "reads_total": 5000,
        "q30_fraction": 0.4,
        "per_base_quality": 12.0,
        "duplication_rate": 0.9,
        "adapter_contamination": 0.2,
    }
    _config, store, service, analysis, calls = _preflight_session(tmp_path, metrics)

    service.start_session("qc-gate", analysis)

    assert wait_for_status(store, "qc-gate", {"waiting_hitl", "failed"}) == "waiting_hitl"
    pending = store.get_pending("qc-gate")
    assert pending is not None
    assert pending["type"] == "qc_gate"
    assert json.loads(pending["content"])["verdict"] == "qc_fail"
    # The main pipeline never started while the gate was open.
    assert [pipeline for pipeline, _ in calls] == ["qc-fastq"]

    service.approve("qc-gate", "qc_gate")

    assert wait_for_status(store, "qc-gate", {"done", "failed"}) == "done"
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
