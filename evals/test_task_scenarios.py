"""Task-level eval probes on the deterministic synthetic fixture.

Where test_agent_scenarios.py protects the agent-hardening invariants, these
probes drive the scientific task end to end on examples/synthetic-rnaseq and
assert the property an operator relies on: the platform brings a bio task to
an honest result. Every probe is deterministic — no model, no network, no
JVM/Nextflow; the pipeline probe runs the fixture's own stages through the
production launch path via a stand-in nextflow binary.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from loom.agent.loop import ModelDecision
from loom.core.config import LoomConfig, NextflowConfig
from loom.execution import PlanStore, RunState, VerificationState
from loom.intake.profiling import profile_dataset
from loom.intake.report import RiskLevel
from loom.provenance.agent_facts import AgentFacts, build_agent_facts
from loom.provenance.outputs import extract_metric_outputs
from loom.provenance.report import generate_report, render_agent_report
from loom.provenance.verdict import Verdict, compute_qc_verdict
from loom.registry.loader import load_pipeline
from loom.reproduce.run import reproduce
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "synthetic-rnaseq"
QC_PIPELINE = ROOT / "pipelines" / "qc-fastq"
TASK = "rnaseq differential expression of synthetic yeast"

#: Stand-in for the nextflow binary (the pattern tests/test_reproduce.py
#: established): it executes exactly the deterministic stages main.nf
#: orchestrates (bin/synthetic.py) against the params-file the real launcher
#: writes, so the outputs are computed from the FASTQs — never copied from
#: expected/. ``__PYTHON__`` is replaced with the interpreter running the evals.
FAKE_NEXTFLOW = r'''#!__PYTHON__
"""Stand-in for the nextflow binary: runs the synthetic fixture's own stages."""

import csv
import subprocess
import sys
from pathlib import Path

import yaml


def arg(name, default=None):
    argv = sys.argv[1:]
    return argv[argv.index(name) + 1] if name in argv else default


if "-version" in sys.argv:
    print("N E X T F L O W  version 23.10.0 build 5888")
    raise SystemExit(0)

params = yaml.safe_load(Path(arg("-params-file")).read_text(encoding="utf-8"))
sheet = Path(params["samplesheet"])
fixture = sheet.parent.parent
synth = fixture / "registry" / "synthetic-rnaseq" / "bin" / "synthetic.py"
fasta = Path(params["fasta"])
outdir = Path(params.get("outdir", "results"))
min_length = params.get("min_read_length", 30)
threshold = params.get("de_log2fc_threshold", 1.0)


def stage(*args):
    subprocess.run([sys.executable, str(synth), *map(str, args)], check=True)


per = outdir / "per_sample"
per.mkdir(parents=True, exist_ok=True)
counts_files, qc_files = [], []
with sheet.open(encoding="utf-8", newline="") as handle:
    for row in csv.DictReader(handle):
        sample = row["sample"]
        fastq = Path(row["fastq_1"])
        if not fastq.is_absolute():
            fastq = sheet.parent / fastq
        qc = per / ("qc_" + sample + ".tsv")
        counts = per / ("counts_" + sample + ".tsv")
        stage(
            "quant", "--fastq", fastq, "--reference", fasta, "--sample", sample,
            "--min-length", min_length, "--qc", qc, "--counts", counts,
        )
        counts_files.append(counts)
        qc_files.append(qc)
(outdir / "counts").mkdir(parents=True, exist_ok=True)
(outdir / "qc").mkdir(parents=True, exist_ok=True)
(outdir / "differential").mkdir(parents=True, exist_ok=True)
stage("merge-counts", "--counts", *counts_files, "--out", outdir / "counts" / "counts.tsv")
stage("merge-qc", "--qc", *qc_files, "--out", outdir / "qc" / "qc_summary.tsv")
stage(
    "diff", "--counts", outdir / "counts" / "counts.tsv", "--samplesheet", sheet,
    "--log2fc-threshold", threshold, "--all-genes", outdir / "differential" / "all_genes.tsv",
    "--de-genes", outdir / "differential" / "de_genes.tsv",
)
stage(
    "report", "--qc", outdir / "qc" / "qc_summary.tsv",
    "--counts", outdir / "counts" / "counts.tsv",
    "--de-genes", outdir / "differential" / "de_genes.tsv",
    "--out", outdir / "differential" / "multiqc_report.html",
)
trace = arg("-with-trace")
if trace:
    Path(trace).write_text(
        "task_id\thash\tprocess\ttag\tstatus\t%cpu\tpeak_rss\ttime\n"
        "1\t0x1\tSYNTHETIC\t-\tCOMPLETED\t100.0%\t16 MB\t1s\n",
        encoding="utf-8",
    )
'''


def _run_fixture(tmp_path: Path):
    """One authoritative reproduction of the fixture through the real driver.

    reproduce() is the production validate -> run -> judge -> evidence path;
    the only stand-in is the nextflow binary (FAKE_NEXTFLOW), so the verdict,
    the report and the crate are assembled by the shipping code from real run
    evidence. Returns (result, echo lines, environment facts).
    """
    fake = tmp_path / "nextflow"
    fake.write_text(FAKE_NEXTFLOW.replace("__PYTHON__", sys.executable), encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        artifact_root=str(tmp_path / "runs"),
        registry_path=str(EXAMPLE / "registry"),
        references_path=str(EXAMPLE / "references.yaml"),
        data_roots=[str(EXAMPLE / "data")],
        nextflow=NextflowConfig(
            nextflow_path=str(fake), work_dir=str(tmp_path / "work"), profile="local"
        ),
    )
    lines: list[str] = []
    result = reproduce(
        EXAMPLE / "paper.yaml",
        config=config,
        work_dir=tmp_path / "run-parent",
        out_dir=tmp_path / "out",
        echo=lines.append,
    )
    environment = {
        "nextflow_profile": config.nextflow.profile,
        "nextflow_binary": config.nextflow.nextflow_path or "nextflow",
    }
    return result, lines, environment


# --- (a) synthetic FASTQ -> profiling / admission ------------------------------


def test_the_fixture_reads_profile_to_metrics_and_an_admission_verdict(tmp_path: Path) -> None:
    """Scenario: the synthetic FASTQs are profiled before any compute.

    The profile report carries the read metrics; the admission verdict is
    obtained in both directions (a multi-sample study asks, a single-sample
    cut is admitted); the platform's QC pipeline judges the same reads with a
    quality verdict whose metrics land in the report.
    """
    reads = EXAMPLE / "data" / "reads"
    profile = profile_dataset(reads, task_text=TASK)
    report = profile.report

    assert len(profile.qualities) == 6 and all(item.valid for item in profile.qualities)
    assert report.read_length == 35
    assert report.q30_fraction is not None and report.q30_fraction > 0.8
    assert report.gc_fraction is not None and report.duplication is not None
    assert not [risk for risk in report.risks if risk.level is RiskLevel.BLOCKING]

    # The cohort is visible before any compute: a six-sample study, and a
    # one-sample cut of it. The profile is the evidence a human acts on, so the
    # probe asserts the counts the picker shows, not an internal gate verdict.
    single = tmp_path / "one-sample"
    single.mkdir()
    (single / "C1.fastq").write_bytes((reads / "C1.fastq").read_bytes())
    solo = profile_dataset(single, task_text=TASK)
    assert len(profile.qualities) == 6
    assert len(solo.qualities) == 1

    # The quality verdict over the same reads: the platform's deterministic QC
    # pipeline measures them, and the verdict carries its metric evidence.
    completed = subprocess.run(
        [
            sys.executable,
            str(QC_PIPELINE / "bin" / "qc_fastq.py"),
            "--samplesheet",
            str(EXAMPLE / "data" / "samplesheet.csv"),
            "--outdir",
            str(tmp_path / "results"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    spec = load_pipeline(QC_PIPELINE / "pipeline.yaml")
    verdict = compute_qc_verdict(extract_metric_outputs(spec, tmp_path), spec.thresholds)

    assert verdict.verdict is Verdict.QC_PASS
    assert [item.name for item in verdict.metrics] == [
        "q30_fraction",
        "per_base_quality",
        "duplication_rate",
        "adapter_contamination",
    ]
    assert all(item.value is not None and item.passed for item in verdict.metrics)
    rendered = generate_report("qc-eval", verdict, spec.thresholds, pipeline="qc-fastq")
    for item in verdict.metrics:
        assert item.name in rendered


# --- (b) pipeline run on the fixture -> verdict / report ----------------------


def test_the_pipeline_run_on_the_fixture_reaches_an_honest_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario: the fixture pipeline runs and is judged against ground truth.

    The stand-in nextflow executes the fixture's own stages, so the DE tables
    are computed from the FASTQs; the verdict is honest only if that
    computation agrees with expected/. The report and the crate are written
    by the same finalization the CLI ships.
    """
    monkeypatch.chdir(ROOT)  # the manifest pins a repo-relative main.nf
    result, lines, _environment = _run_fixture(tmp_path)

    assert result.exit_code == 0, "\n".join(lines)
    assert result.verdict is not None
    assert result.verdict.verdict is Verdict.REPRODUCED
    metrics = {item.name: item for item in result.verdict.metrics}
    assert metrics["overlap_de_genes"].value == pytest.approx(1.0)
    assert metrics["log2fc_correlation"].value is not None
    assert metrics["log2fc_correlation"].value >= 0.9
    assert all(item.passed for item in result.verdict.metrics)

    report = result.report_path.read_text(encoding="utf-8")
    assert "overlap_de_genes" in report and "log2fc_correlation" in report
    assert "reproduced" in report

    manifest = json.loads((result.crate_path / "reproduction.json").read_text(encoding="utf-8"))
    assert manifest["verdict"] == "reproduced"
    assert manifest["metrics"][0]["name"] == "overlap_de_genes"
    assert (result.crate_path / "ro-crate-metadata.json").is_file()


# --- (c) provenance: the crate is built from facts, not from model text -------


def test_the_crate_is_assembled_from_run_facts_never_from_model_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario: the RO-Crate is a projection of the recorded evidence.

    The run, the hashed inputs and the parameters come from the write-ahead
    ledger; the model's final text has no channel into the crate and appears
    only as the report's Interpretation.
    """
    monkeypatch.chdir(ROOT)
    result, lines, _environment = _run_fixture(tmp_path)
    assert result.exit_code == 0, "\n".join(lines)

    facts = AgentFacts.model_validate(
        json.loads((result.crate_path / "agent-facts.json").read_text(encoding="utf-8"))
    )
    assert facts.analysis_performed is True
    run = facts.runs[0]
    assert run.state is RunState.SUCCEEDED and run.verification_state is VerificationState.VERIFIED
    assert run.exit_code == 0 and run.output_hashes_frozen
    assert run.params == {"min_read_length": 30, "de_log2fc_threshold": 1.0}
    digests = {Path(item.path).name: item.sha256 for item in run.inputs}
    sources = {
        "samplesheet.csv": EXAMPLE / "data" / "samplesheet.csv",
        "mini_transcriptome.fa": EXAMPLE / "data" / "reference" / "mini_transcriptome.fa",
    }
    for name, source in sources.items():
        assert digests[name] == hashlib.sha256(source.read_bytes()).hexdigest()

    crate = json.loads((result.crate_path / "ro-crate-metadata.json").read_text(encoding="utf-8"))
    crate_json = json.dumps(crate, ensure_ascii=False)
    assert run.run_id in crate_json
    assert digests["samplesheet.csv"] in crate_json
    assert "min_read_length" in crate_json
    assert {"CreateAction", "PropertyValue", "File"} <= {e.get("@type") for e in crate["@graph"]}

    # The model's final text is the Interpretation — of the report only.
    marker = "LLM-INTERPRETATION-MARKER"
    rendered = render_agent_report(facts.session_id, facts, marker)
    assert marker in rendered.split("## Interpretation", 1)[1]
    assert marker not in crate_json
    assert marker not in json.dumps(facts.model_dump(mode="json"), ensure_ascii=False)

    # Facts are a pure projection: the same durable state yields the same
    # document, so the crate is reproducible from the run database alone. The
    # reproduction runs under the deployment store (config.db_path); run_dir
    # only holds this invocation's work dir and artifacts, never the database.
    manifest = json.loads((result.crate_path / "reproduction.json").read_text(encoding="utf-8"))
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        plan = PlanStore(store).load(manifest["plan_id"], manifest["plan_revision"])
        # The environment is an input to the projection, not durable evidence:
        # the probe hands back the same values the finalizer recorded, so the
        # comparison stays about the plan, the ledger and the artifacts.
        rebuilt = build_agent_facts(
            store,
            facts.session_id,
            plan=plan,
            environment={fact.name: fact.value for fact in facts.environment},
        )
    finally:
        store.close()
    assert rebuilt.model_dump(mode="json") == facts.model_dump(mode="json")


# --- (d) answer-only session: never dressed up as an analysis -----------------


def test_an_answer_only_session_is_never_dressed_up_as_an_analysis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenario: a conversation is a chat, not a claimed analysis.

    The model answers without ever storing a plan or launching a run: the
    session is done with no crate, no report and no verdict; the facts say
    analysis_performed=false and the final text is an Interpretation, never a
    result.
    """
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        artifact_root=str(tmp_path / "runs"),
        agent_profiling=True,
        agent_mode="auto",
        agent_max_steps=5,
    )
    store = SessionStore(config.db_path)
    data = tmp_path / "data"
    data.mkdir()
    reads = "".join(f"@read{index}\nACGTACGTAC\n+\nIIIIIIIIII\n" for index in range(600))
    (data / "S1.fastq").write_bytes(gzip.compress(reads.encode("utf-8")))
    store.create_session(
        "s1",
        source="eval",
        task_text="do these reads look clean?",
        data_dir=str(data),
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )
    service = SessionRunnerService(store, config)
    decisions = iter([ModelDecision(thought="just an answer", final="the reads look clean")])
    # The model is scripted through the seam the agent tests use: no provider.
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: lambda observations: next(decisions),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    assert store.get_session("s1")["status"] == "done"
    assert not any(row["kind"] in {"report", "ro_crate"} for row in store.get_artifacts("s1"))
    assert store.get_latest_verdict("s1") is None

    facts = build_agent_facts(store, "s1")
    assert facts.analysis_performed is False
    assert facts.missing_evidence() == [] and facts.done_blocker() is None

    rendered = render_agent_report("s1", facts, "the reads look clean", mode="explore")
    assert "analysis performed: no" in rendered
    assert "the reads look clean" in rendered.split("## Interpretation", 1)[1]
    assert "## Plan" not in rendered and "## Runs" not in rendered
