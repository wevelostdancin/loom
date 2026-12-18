"""Paper reproduction: manifest checks, dry run, real run against a fake Nextflow."""

from __future__ import annotations

import json
import stat
import textwrap
import time
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from loom.cli.main import app
from loom.core.config import LoomConfig
from loom.reproduce.plan import build_plan
from loom.reproduce.run import reproduce
from loom.runner.nextflow import NextflowConfig

#: Minimal Nextflow stand-in: records args, writes the expected DE table.
FAKE_NEXTFLOW = textwrap.dedent(
    """\
    #!/bin/bash
    if [ "$1" = "-version" ]; then
      printf 'N E X T F L O W  version 23.10.0 build 5888\\n'
      exit 0
    fi
    if [ -n "$FAKE_ARGS_FILE" ]; then printf '%s\\n' "$@" > "$FAKE_ARGS_FILE"; fi
    mkdir -p results/differential
    # Real Nextflow writes its trace into the work dir; the done gate requires
    # that evidence, so the stand-in writes the same minimal file.
    printf 'task_id\\tprocess\\tstatus\\n' > trace.txt
    printf '1\\tPIPELINE\\tCOMPLETED\\n' >> trace.txt
    printf 'gene\\tlog2fc\\n' > results/differential/de.tsv
    if [ -n "$FAKE_GENE_A" ]; then printf '%s\\t2.0\\n' "$FAKE_GENE_A" >> results/differential/de.tsv; fi
    if [ -n "$FAKE_GENE_B" ]; then printf '%s\\t-1.0\\n' "$FAKE_GENE_B" >> results/differential/de.tsv; fi
    if [ -n "$FAKE_EXTRA_GENE" ]; then printf '%s\\t0.5\\n' "$FAKE_EXTRA_GENE" >> results/differential/de.tsv; fi
    if [ -n "$FAKE_HANG" ]; then sleep 30; fi
    exit "${FAKE_EXIT_CODE:-0}"
    """
)

PIPELINE = {
    "schema_version": 1,
    "name": "paper-pipeline",
    "version": "1.0.0",
    "description": "pipeline taken from a paper",
    "analysis_type": "rnaseq_de",
    "organism_scope": ["Oryza_sativa"],
    "input_types": ["fastq"],
    "reference_required": False,
    "nextflow": {"pipeline": "nf-core/rnaseq", "revision": "3.14.0"},
    "parameters": [
        {"name": "min_quality", "type": "int", "default": 20, "range": [0, 40]},
        {"name": "contrast", "type": "str", "required": True},
    ],
    "thresholds": {"overlap_de_genes": 0.8},
    "expected_outputs": [
        {"name": "de_genes_table", "path": "results/differential/de.tsv", "format": "tsv"}
    ],
}


@pytest.fixture
def fake_nextflow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # The fake binary's control channel is env-based; with the production
    # allowlist in place it must be named explicitly as a test-only prefix.
    monkeypatch.setattr("loom.runner.nextflow._RUN_ENV_PREFIXES", ("NXF_", "JAVA_", "FAKE_"))
    script = tmp_path / "nextflow"
    script.write_text(FAKE_NEXTFLOW, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("FAKE_ARGS_FILE", str(tmp_path / "args.txt"))
    return script


def make_workspace(
    tmp_path: Path,
    *,
    genes: tuple[str, ...] = ("Os01g0100100", "Os01g0100200"),
    expected_genes: tuple[str, ...] = ("Os01g0100100", "Os01g0100200"),
    reference: dict | None = None,
    smoke: bool = False,
    expected_results: bool = True,
) -> tuple[Path, Path]:
    """Create a pipelines dir, reference registry and paper dir; return (paper, config)."""
    pipelines = tmp_path / "pipelines" / "paper-pipeline"
    pipelines.mkdir(parents=True)
    (pipelines / "pipeline.yaml").write_text(yaml.safe_dump(PIPELINE), encoding="utf-8")

    references_dir = tmp_path / "references"
    references_dir.mkdir()
    entries: list[dict] = []
    reference_key: dict | None = None
    if reference is not None:
        entries.append(reference)
        reference_key = {
            key: reference[key] for key in ("organism", "assembly", "source", "source_release")
        }
    (references_dir / "registry.yaml").write_text(yaml.safe_dump(entries), encoding="utf-8")

    paper_dir = tmp_path / "paper"
    (paper_dir / "expected").mkdir(parents=True)
    (paper_dir / "data").mkdir()
    samplesheet = paper_dir / "data" / "samplesheet.csv"
    samplesheet.write_text("sample,fastq_1\ns1,s1.fastq\n", encoding="utf-8")
    (paper_dir / "data" / "s1.fastq").write_text("@r\nA\n+\nI\n", encoding="utf-8")
    if expected_results:
        (paper_dir / "expected" / "de_genes.txt").write_text(
            "\n".join(expected_genes) + "\n", encoding="utf-8"
        )
        (paper_dir / "expected" / "log2fc.tsv").write_text(
            "gene\tlog2fc\n" + "".join(f"{g}\t1.0\n" for g in expected_genes),
            encoding="utf-8",
        )

    manifest: dict = {
        "schema_version": 1,
        "smoke": smoke,
        "paper": {
            "title": "A published rice drought study",
            "doi": "10.1234/example",
            "authors": ["A. Author"],
            "year": 2024,
        },
        "analysis": {
            "pipeline": "paper-pipeline",
            "session": "paper-run",
            "inputs": {"samplesheet": "data/samplesheet.csv"},
            "parameters": {"contrast": "stress_vs_control"},
            "reference": reference_key,
        },
    }
    if expected_results:
        manifest["analysis"]["expected_results"] = {
            "de_genes": "expected/de_genes.txt",
            "log2fc": "expected/log2fc.tsv",
        }
    paper = paper_dir / "paper.yaml"
    paper.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    return paper, pipelines.parent


def make_config(tmp_path: Path, nextflow: Path) -> LoomConfig:
    # The reproduction runs on the deployment store and artifact root, so both
    # are redirected into the test's tmp_path instead of the checkout defaults.
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        artifact_root=str(tmp_path / "artifacts"),
    )
    config.registry_path = str(tmp_path / "pipelines")
    config.references_path = str(tmp_path / "references")
    config.reference_cache_dir = str(tmp_path / "cache")
    config.nextflow = NextflowConfig(nextflow_path=str(nextflow), profile="docker")
    return config


def test_dry_run_ready(tmp_path, fake_nextflow):
    paper, _ = make_workspace(tmp_path)
    lines: list[str] = []
    result = reproduce(
        paper, config=make_config(tmp_path, fake_nextflow), dry_run=True, echo=lines.append
    )
    assert result.exit_code == 0
    text = "\n".join(lines)
    assert "OK   pipeline" in text
    assert "dry run: manifest is runnable" in text


def test_dry_run_reports_missing_inputs_and_unpinned_reference(tmp_path, fake_nextflow):
    ref = {
        "organism": "Oryza_sativa",
        "assembly": "IRGSP-1.0",
        "source": "Ensembl Plants",
        "source_release": "59",
        "annotation_quality": "high",
        "sha256": "PLACEHOLDER",
    }
    paper, _ = make_workspace(tmp_path, reference=ref)
    (tmp_path / "paper" / "data" / "samplesheet.csv").unlink()
    lines: list[str] = []
    result = reproduce(
        paper, config=make_config(tmp_path, fake_nextflow), dry_run=True, echo=lines.append
    )
    text = "\n".join(lines)
    assert result.exit_code == 2
    assert "FAIL inputs" in text
    assert "FAIL reference" in text
    assert "PLACEHOLDER" in text


def test_preflight_fails_on_malformed_expected_results(tmp_path, fake_nextflow):
    paper, _ = make_workspace(tmp_path)
    (tmp_path / "paper" / "expected" / "log2fc.tsv").write_text(
        "gene\tlog2fc\nOs01g0100100\tnot-a-number\n", encoding="utf-8"
    )
    lines: list[str] = []
    result = reproduce(
        paper, config=make_config(tmp_path, fake_nextflow), dry_run=True, echo=lines.append
    )
    assert result.exit_code == 2
    assert "FAIL expected_results" in "\n".join(lines)
    assert "cannot parse" in "\n".join(lines)


def test_full_run_reproduces_paper(tmp_path, fake_nextflow, monkeypatch):
    monkeypatch.setenv("FAKE_GENE_A", "Os01g0100100")
    monkeypatch.setenv("FAKE_GENE_B", "Os01g0100200")
    paper, _ = make_workspace(tmp_path)
    lines: list[str] = []
    result = reproduce(paper, config=make_config(tmp_path, fake_nextflow), echo=lines.append)

    assert result.exit_code == 0, "\n".join(lines)
    assert result.verdict is not None
    assert result.verdict.verdict.value == "reproduced"
    assert result.report_path is not None and result.report_path.is_file()
    assert (
        result.crate_path is not None
        and (Path(result.crate_path) / "ro-crate-metadata.json").is_file()
    )
    manifest = json.loads((Path(result.crate_path) / "reproduction.json").read_text())
    assert manifest["paper"]["doi"] == "10.1234/example"
    assert manifest["verdict"] == "reproduced"
    assert manifest["metrics"][0]["name"] == "overlap_de_genes"
    args = (tmp_path / "args.txt").read_text()
    assert "-profile" in args and "docker" in args
    params = (Path(result.work_dir) / "params.yaml").read_text()
    assert "outdir: results" in params


def test_full_run_not_reproduced_exits_1(tmp_path, fake_nextflow, monkeypatch):
    # Only one of the two expected genes is produced → overlap 0.5 < 0.8.
    monkeypatch.setenv("FAKE_GENE_A", "Os01g0100100")
    paper, _ = make_workspace(tmp_path)
    lines: list[str] = []
    result = reproduce(paper, config=make_config(tmp_path, fake_nextflow), echo=lines.append)
    assert result.exit_code == 1
    assert result.verdict is not None
    assert result.verdict.verdict.value == "not_reproduced_unexplained"
    assert result.metrics[0].value == pytest.approx(0.5)


@pytest.mark.slow
def test_failed_pipeline_reports_log_tail(tmp_path, fake_nextflow, monkeypatch):
    monkeypatch.setenv("FAKE_EXIT_CODE", "1")
    paper, _ = make_workspace(tmp_path)
    lines: list[str] = []
    result = reproduce(paper, config=make_config(tmp_path, fake_nextflow), echo=lines.append)
    assert result.exit_code == 1
    assert result.stage == "run"
    assert "FAIL pipeline exited 1" in "\n".join(lines)
    assert result.verdict is None


def test_smoke_run_skips_reference_and_verdict(tmp_path, fake_nextflow):
    paper, _ = make_workspace(tmp_path, smoke=True, expected_results=False)
    lines: list[str] = []
    result = reproduce(paper, config=make_config(tmp_path, fake_nextflow), echo=lines.append)
    assert result.exit_code == 0, "\n".join(lines)
    assert result.verdict is None
    assert "verdict:  skipped" in "\n".join(lines)


def test_plan_blocks_unknown_pipeline(tmp_path, fake_nextflow):
    paper, _ = make_workspace(tmp_path)
    data = yaml.safe_load(paper.read_text())
    data["analysis"]["pipeline"] = "no-such-pipeline"
    paper.write_text(yaml.safe_dump(data), encoding="utf-8")
    config = make_config(tmp_path, fake_nextflow)
    plan = build_plan(paper, config=config)
    assert not plan.ready
    assert any("not in the registry" in check.detail for check in plan.blocking_problems)


def test_cli_dry_run_exit_code(tmp_path, fake_nextflow, monkeypatch):
    paper, _ = make_workspace(tmp_path)
    config = make_config(tmp_path, fake_nextflow)
    monkeypatch.setenv("LOOM_PATH", str(tmp_path))
    # The CLI builds its own config from the environment; point it at the fixtures.
    monkeypatch.setenv("LOOM_REGISTRY_PATH", config.registry_path)
    monkeypatch.setenv("LOOM_REFERENCES_PATH", config.references_path)
    runner = CliRunner()
    result = runner.invoke(app, ["reproduce", str(paper), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "dry run: manifest is runnable" in result.output


def test_cli_validates_paper_manifest(tmp_path):
    paper, _ = make_workspace(tmp_path)
    runner = CliRunner()
    result = runner.invoke(app, ["validate", str(paper)])
    assert result.exit_code == 0, result.output
    assert "valid paper spec" in result.output


def _write_manifest(paper: Path, mutate) -> None:
    data = yaml.safe_load(paper.read_text())
    mutate(data)
    paper.write_text(yaml.safe_dump(data), encoding="utf-8")


def test_null_pipeline_is_a_checklist_failure_not_a_crash(tmp_path, fake_nextflow):
    paper, _ = make_workspace(tmp_path)
    _write_manifest(paper, lambda data: data["analysis"].update({"pipeline": None}))
    lines: list[str] = []
    result = reproduce(
        paper, config=make_config(tmp_path, fake_nextflow), dry_run=True, echo=lines.append
    )
    assert result.exit_code == 2
    text = "\n".join(lines)
    assert "FAIL pipeline" in text
    assert "AttributeError" not in text


def test_unknown_pipeline_name_is_a_checklist_failure(tmp_path, fake_nextflow):
    paper, _ = make_workspace(tmp_path)
    _write_manifest(paper, lambda data: data["analysis"].update({"pipeline": "typo-pipeline"}))
    lines: list[str] = []
    result = reproduce(
        paper, config=make_config(tmp_path, fake_nextflow), dry_run=True, echo=lines.append
    )
    assert result.exit_code == 2
    assert "FAIL pipeline" in "\n".join(lines)


def test_missing_out_dir_is_created(tmp_path, fake_nextflow, monkeypatch):
    monkeypatch.setenv("FAKE_GENE_A", "Os01g0100100")
    monkeypatch.setenv("FAKE_GENE_B", "Os01g0100200")
    paper, _ = make_workspace(tmp_path)
    out = tmp_path / "deep" / "new" / "out"
    result = reproduce(
        paper, config=make_config(tmp_path, fake_nextflow), out_dir=out, echo=lambda _: None
    )
    assert result.exit_code == 0
    assert (out / "report.md").is_file()
    assert (out / "reproduction.json").is_file()


def test_broken_yaml_is_reported_not_raised(tmp_path, fake_nextflow):
    paper, _ = make_workspace(tmp_path)
    paper.write_text("analysis: [unclosed\n", encoding="utf-8")
    lines: list[str] = []
    result = reproduce(
        paper, config=make_config(tmp_path, fake_nextflow), dry_run=True, echo=lines.append
    )
    assert result.exit_code == 2
    assert "FAIL manifest" in "\n".join(lines)


def test_missing_expected_results_blocks_a_non_smoke_run(tmp_path, fake_nextflow):
    paper, _ = make_workspace(tmp_path, expected_results=False)
    lines: list[str] = []
    result = reproduce(
        paper, config=make_config(tmp_path, fake_nextflow), dry_run=True, echo=lines.append
    )
    assert result.exit_code == 2
    assert "FAIL expected_results" in "\n".join(lines)


def test_session_id_cannot_escape_the_paper_directory(tmp_path, fake_nextflow):
    paper, _ = make_workspace(tmp_path)
    _write_manifest(paper, lambda data: data["analysis"].update({"session": "../../escaped"}))
    lines: list[str] = []
    result = reproduce(
        paper, config=make_config(tmp_path, fake_nextflow), dry_run=True, echo=lines.append
    )
    assert result.exit_code == 2
    assert "FAIL session" in "\n".join(lines)


def test_unknown_threshold_override_is_rejected(tmp_path, fake_nextflow):
    paper, _ = make_workspace(tmp_path)
    _write_manifest(
        paper,
        lambda data: data["analysis"]["expected_results"].update(
            {"metrics": {"overlap_de_gene": 0.5}}
        ),
    )
    lines: list[str] = []
    result = reproduce(
        paper, config=make_config(tmp_path, fake_nextflow), dry_run=True, echo=lines.append
    )
    assert result.exit_code == 2
    text = "\n".join(lines)
    assert "unknown threshold override" in text


def test_corrupt_archive_is_a_reference_failure_not_a_traceback(tmp_path, fake_nextflow):
    import hashlib

    archive = tmp_path / "broken.tar.gz"
    archive.write_bytes(b"this is not a tar archive")
    sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    entry = {
        "organism": "Oryza_sativa",
        "assembly": "IRGSP-1.0",
        "source": "Ensembl Plants",
        "source_release": "59",
        "annotation_quality": "high",
        "sha256": sha,
        "locator": str(archive),
        "params": {"fasta": "genome.fa"},
    }
    paper, _ = make_workspace(tmp_path, reference=entry)
    lines: list[str] = []
    result = reproduce(paper, config=make_config(tmp_path, fake_nextflow), echo=lines.append)
    assert result.exit_code == 2
    text = "\n".join(lines)
    assert "FAIL reference" in text
    assert "Traceback" not in text
    assert "corrupt archive" in text or "not a tar" in text


def test_tampered_reference_cache_is_refused(tmp_path, fake_nextflow):
    import tarfile

    ref_root = tmp_path / "ref-src"
    ref_root.mkdir()
    (ref_root / "genome.fa").write_text("ACGT\n", encoding="utf-8")
    archive = tmp_path / "rice.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(ref_root / "genome.fa", arcname="genome.fa")
    import hashlib

    sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    entry = {
        "organism": "Oryza_sativa",
        "assembly": "IRGSP-1.0",
        "source": "Ensembl Plants",
        "source_release": "59",
        "annotation_quality": "high",
        "sha256": sha,
        "locator": str(archive),
        "params": {"fasta": "genome.fa"},
    }
    paper, _ = make_workspace(tmp_path, reference=entry)
    config = make_config(tmp_path, fake_nextflow)
    first: list[str] = []
    reproduce(paper, config=config, dry_run=True, echo=first.append)
    # Resolve once to populate the cache, then tamper with the extracted tree.
    from loom.registry.references import load_references, resolve_reference

    registry = tmp_path / "references" / "registry.yaml"
    resolved = resolve_reference(load_references(registry)[0], config.reference_cache_dir)
    (Path(resolved.root) / "genome.fa").write_text("EVIL\n", encoding="utf-8")
    lines: list[str] = []
    result = reproduce(paper, config=config, echo=lines.append)
    assert result.exit_code == 2
    assert "FAIL reference" in "\n".join(lines)
    assert "modified after extraction" in "\n".join(lines)


@pytest.mark.slow
def test_two_runs_in_the_same_second_get_separate_directories(tmp_path, fake_nextflow, monkeypatch):
    monkeypatch.setenv("FAKE_GENE_A", "Os01g0100100")
    monkeypatch.setenv("FAKE_GENE_B", "Os01g0100200")
    paper, _ = make_workspace(tmp_path)
    config = make_config(tmp_path, fake_nextflow)
    first = reproduce(paper, config=config, echo=lambda _: None)
    second = reproduce(paper, config=config, echo=lambda _: None)
    assert first.exit_code == 0 and second.exit_code == 0
    assert first.work_dir != second.work_dir


@pytest.mark.slow
def test_explicit_work_dir_is_a_parent_not_a_shared_run_dir(tmp_path, fake_nextflow, monkeypatch):
    monkeypatch.setenv("FAKE_GENE_A", "Os01g0100100")
    monkeypatch.setenv("FAKE_GENE_B", "Os01g0100200")
    paper, _ = make_workspace(tmp_path)
    config = make_config(tmp_path, fake_nextflow)
    fixed = tmp_path / "fixed-runs"
    first = reproduce(paper, config=config, work_dir=fixed, echo=lambda _: None)
    second = reproduce(paper, config=config, work_dir=fixed, echo=lambda _: None)
    assert first.work_dir != second.work_dir
    assert first.run_dir is not None and first.run_dir.parent == fixed


def test_negative_threshold_is_rejected(tmp_path, fake_nextflow):
    paper, _ = make_workspace(tmp_path)
    _write_manifest(
        paper,
        lambda data: data["analysis"]["expected_results"].update(
            {"metrics": {"overlap_de_genes": -1.0}}
        ),
    )
    lines: list[str] = []
    result = reproduce(
        paper, config=make_config(tmp_path, fake_nextflow), dry_run=True, echo=lines.append
    )
    assert result.exit_code == 2
    assert "must be in (0, 1]" in "\n".join(lines)


def test_checklist_shows_paper_threshold_overrides(tmp_path, fake_nextflow):
    paper, _ = make_workspace(tmp_path)
    _write_manifest(
        paper,
        lambda data: data["analysis"]["expected_results"].update(
            {"metrics": {"overlap_de_genes": 0.5}}
        ),
    )
    lines: list[str] = []
    reproduce(paper, config=make_config(tmp_path, fake_nextflow), dry_run=True, echo=lines.append)
    assert "paper thresholds: overlap_de_genes=0.5" in "\n".join(lines)


def test_threshold_override_outside_the_analysis_type_is_rejected(tmp_path, fake_nextflow):
    paper, _ = make_workspace(tmp_path)
    _write_manifest(
        paper,
        lambda data: data["analysis"]["expected_results"].update(
            {"metrics": {"overlap_taxa_genus": 0.5}}
        ),
    )
    lines: list[str] = []
    result = reproduce(
        paper, config=make_config(tmp_path, fake_nextflow), dry_run=True, echo=lines.append
    )
    assert result.exit_code == 2
    assert "unknown threshold override" in "\n".join(lines)


def test_smoke_run_ignores_broken_expected_results(tmp_path, fake_nextflow):
    paper, _ = make_workspace(tmp_path, smoke=True)
    (tmp_path / "paper" / "expected" / "log2fc.tsv").write_text(
        "gene\tlog2fc\nOs01g0100100\tNA\n", encoding="utf-8"
    )
    lines: list[str] = []
    result = reproduce(
        paper, config=make_config(tmp_path, fake_nextflow), dry_run=True, echo=lines.append
    )
    assert result.exit_code == 0, "\n".join(lines)


@pytest.mark.slow
def test_failed_run_keeps_the_previous_report(tmp_path, fake_nextflow, monkeypatch):
    monkeypatch.setenv("FAKE_GENE_A", "Os01g0100100")
    monkeypatch.setenv("FAKE_GENE_B", "Os01g0100200")
    paper, _ = make_workspace(tmp_path)
    out = tmp_path / "artifacts"
    config = make_config(tmp_path, fake_nextflow)
    first = reproduce(paper, config=config, out_dir=out, echo=lambda _: None)
    assert first.exit_code == 0
    report_before = (out / "report.md").read_text(encoding="utf-8")
    monkeypatch.setenv("FAKE_EXIT_CODE", "1")
    second = reproduce(paper, config=config, out_dir=out, echo=lambda _: None)
    assert second.exit_code == 1
    # The failed retry must not destroy the last successful evidence.
    assert (out / "report.md").read_text(encoding="utf-8") == report_before


def test_placeholder_nextflow_pin_blocks_the_run(tmp_path, fake_nextflow):
    paper, _ = make_workspace(tmp_path)
    _write_manifest(
        paper,
        lambda data: data["analysis"].update({"pipeline": "scaffold-todo"}),
    )
    registry = tmp_path / "references" / "registry.yaml"
    assert registry.exists()
    (tmp_path / "pipelines" / "scaffold-todo").mkdir(parents=True, exist_ok=True)
    (tmp_path / "pipelines" / "scaffold-todo" / "pipeline.yaml").write_text(
        yaml.safe_dump(
            {
                **PIPELINE,
                "name": "scaffold-todo",
                "nextflow": {"pipeline": "TODO/nf-core-pipeline", "revision": "TODO"},
            }
        ),
        encoding="utf-8",
    )
    lines: list[str] = []
    result = reproduce(
        paper, config=make_config(tmp_path, fake_nextflow), dry_run=True, echo=lines.append
    )
    assert result.exit_code == 2
    text = "\n".join(lines)
    assert "FAIL nextflow_pin" in text
    assert "TODO" in text


def test_reproduce_executes_a_one_step_plan_through_the_executor(
    tmp_path, fake_nextflow, monkeypatch
) -> None:
    """A reproduction is a stored one-step plan, not a hand-made launch."""
    from loom.store import SessionStore

    monkeypatch.setenv("FAKE_GENE_A", "Os01g0100100")
    monkeypatch.setenv("FAKE_GENE_B", "Os01g0100200")
    paper, _ = make_workspace(tmp_path)
    config = make_config(tmp_path, fake_nextflow)
    result = reproduce(paper, config=config, echo=lambda _: None)

    assert result.exit_code == 0
    work_dir = Path(result.work_dir)
    # The attempt lives in the executor layout: base/session/plan/step/attempt-N.
    assert work_dir.name == "attempt-1"
    assert work_dir.parent.name == "paper-pipeline"
    assert (work_dir / "params.yaml").is_file()
    # The reproduction left a durable plan revision and a verified RunRecord in
    # the deployment store -- the same session the server would have driven.
    store = SessionStore(config.db_path)
    try:
        with store.locked() as conn:
            plans = conn.execute("SELECT body_json FROM plans").fetchall()
            runs = conn.execute("SELECT * FROM runs").fetchall()
            session_ids = [
                row["session_id"] for row in conn.execute("SELECT session_id FROM sessions")
            ]
        sessions = [store.get_session(session_id) for session_id in session_ids]
    finally:
        store.close()
    assert len(sessions) == 1
    assert sessions[0] is not None
    assert sessions[0]["mode"] == "reproduce"
    assert sessions[0]["source"] == "reproduce"
    assert len(plans) == 1
    assert json.loads(plans[0]["body_json"])["created_by"] == "single"
    assert len(runs) == 1
    assert runs[0]["state"] == "succeeded"
    assert runs[0]["verification_state"] == "verified"
    assert runs[0]["work_dir"] == str(work_dir)


@pytest.mark.slow
def test_a_hung_pipeline_times_out_instead_of_hanging(tmp_path, fake_nextflow, monkeypatch) -> None:
    """`--timeout` bounds a reproduction (Task 6b fix).

    The CLI accepted a timeout and never used it, so a hung Nextflow blocked
    the reproduction forever. The cap must reach the step runner: the run fails
    as a timeout, the process is reaped, and the report says so.
    """
    monkeypatch.setenv("FAKE_HANG", "1")
    paper, _ = make_workspace(tmp_path)
    lines: list[str] = []

    started = time.monotonic()
    result = reproduce(
        paper,
        config=make_config(tmp_path, fake_nextflow),
        timeout_s=0.5,
        echo=lines.append,
    )
    elapsed = time.monotonic() - started

    assert result.exit_code == 1
    assert result.stage == "run"
    assert "timeout" in (result.error or "").lower()
    assert any("timeout" in line.lower() for line in lines)
    # The 0.5 s cap (not the 30 s sleep) ended the run.
    assert elapsed < 10


def test_the_reproduce_crate_carries_the_plan_run_and_frozen_outputs(
    tmp_path, fake_nextflow, monkeypatch
) -> None:
    """Spec 7: a reproduction crate is built from its plan/run evidence.

    The reproduce run already stores an ExecutionPlan and a verified RunRecord in
    run_root/run.db; the crate must carry those entities (plan, run, frozen output
    digests), not only params/files/verdict.
    """
    monkeypatch.setenv("FAKE_GENE_A", "Os01g0100100")
    monkeypatch.setenv("FAKE_GENE_B", "Os01g0100200")
    paper, _ = make_workspace(tmp_path)
    result = reproduce(paper, config=make_config(tmp_path, fake_nextflow), echo=lambda _: None)

    assert result.exit_code == 0, result.error
    crate_dir = Path(result.crate_path)
    graph = json.loads((crate_dir / "ro-crate-metadata.json").read_text())["@graph"]
    ids = {str(entity.get("@id")) for entity in graph}
    assert any(item.startswith("#plan-plan-") for item in ids)
    assert result.run_id is not None
    assert f"#run-{result.run_id}" in ids
    outputs = [entity for entity in graph if str(entity.get("@id")).startswith("data/runs/")]
    assert outputs and all(entity.get("sha256") for entity in outputs)
    # The facts document travels with the crate; no model text is evidence.
    assert (crate_dir / "agent-facts.json").is_file()
    manifest = json.loads((crate_dir / "reproduction.json").read_text())
    assert manifest["plan_id"].startswith("plan-")
    assert manifest["run_id"] == result.run_id
