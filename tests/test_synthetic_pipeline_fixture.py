"""Contract tests for the synthetic end-to-end fixture.

These tests do not launch Nextflow (that is the CI/real-run path); they prove
the fixture, manifest, reference checksum, samplesheet and expected results
are consistent, and that the deterministic pre-flight is runnable.
"""

from __future__ import annotations

import csv
from pathlib import Path

from loom.core.config import LoomConfig
from loom.registry.loader import load_analysis, load_pipeline
from loom.registry.paper import load_paper
from loom.registry.references import hash_tree, load_references, verify_registry
from loom.reproduce.plan import build_plan

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "synthetic-rnaseq"
PIPELINE = EXAMPLE / "registry" / "synthetic-rnaseq"


def test_manifest_is_a_local_legible_pipeline() -> None:
    spec = load_pipeline(PIPELINE / "pipeline.yaml")

    assert spec.name == "synthetic-rnaseq"
    assert spec.analysis_type.value == "rnaseq_de"
    assert spec.reference_required is True
    assert spec.nextflow.pipeline == "examples/synthetic-rnaseq/registry/synthetic-rnaseq/main.nf"
    assert (ROOT / spec.nextflow.pipeline).is_file()
    assert spec.nextflow.revision == "synthetic-v1"
    assert spec.thresholds == {"overlap_de_genes": 0.8, "log2fc_correlation": 0.9}
    output_paths = {entry.path for entry in spec.expected_outputs}
    assert "results/differential/de_genes.tsv" in output_paths
    assert "results/differential/all_genes.tsv" in output_paths


def test_reference_is_pinned_and_checksum_matches() -> None:
    entries = load_references(EXAMPLE / "references.yaml")

    assert verify_registry(entries) == []
    assert len(entries) == 1
    entry = entries[0]
    assert entry.sha256 == hash_tree(EXAMPLE / "data" / "reference")
    assert entry.params == {"fasta": "mini_transcriptome.fa"}
    assert (EXAMPLE / "data" / "reference" / "mini_transcriptome.fa").is_file()


def test_samplesheet_and_reads_exist() -> None:
    with (EXAMPLE / "data" / "samplesheet.csv").open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))

    assert [row["sample"] for row in rows] == ["C1", "C2", "C3", "S1", "S2", "S3"]
    assert {row["condition"] for row in rows} == {"control", "stress"}
    for row in rows:
        assert (EXAMPLE / "data" / row["fastq_1"]).is_file()
    read_bytes = sum(path.stat().st_size for path in (EXAMPLE / "data" / "reads").glob("*.fastq"))
    assert read_bytes < 5_000_000, "fixture must stay laptop-sized"


def test_expected_results_are_small_and_meaningful() -> None:
    de_genes = [
        line.strip()
        for line in (EXAMPLE / "expected" / "de_genes.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    with (EXAMPLE / "expected" / "log2fc.tsv").open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))

    assert len(de_genes) == 6
    assert len(rows) == 12
    assert {row["gene_id"] for row in rows} == {f"SYNTH_G{index:02d}" for index in range(1, 13)}
    assert set(de_genes) == {
        "SYNTH_G01",
        "SYNTH_G02",
        "SYNTH_G03",
        "SYNTH_G04",
        "SYNTH_G05",
        "SYNTH_G06",
    }


def test_paper_analysis_and_preflight_are_ready() -> None:
    analysis = load_analysis(EXAMPLE / "analysis.yaml")
    paper = load_paper(EXAMPLE / "paper.yaml")
    config = LoomConfig(
        registry_path=str(EXAMPLE / "registry"),
        references_path=str(EXAMPLE / "references.yaml"),
    )

    plan = build_plan(EXAMPLE / "paper.yaml", config=config)

    assert plan.ready, [check.detail for check in plan.blocking_problems]
    assert analysis.pipeline == "synthetic-rnaseq"
    assert paper.analysis.expected_results is not None
    assert paper.analysis.reference is not None


def test_pipeline_hash_resolves_the_repo_relative_script_from_a_nested_registry() -> None:
    """The fixture registry is nested under the repo root, not at it.

    The manifest pins a repo-relative script; a registry at
    examples/synthetic-rnaseq/registry must resolve it from the repository root
    instead of doubling the fixture path.
    """
    from loom.execution.compiler import pipeline_content_hash

    spec = load_pipeline(PIPELINE / "pipeline.yaml")
    digest = pipeline_content_hash(spec, registry_root=EXAMPLE / "registry")

    assert len(digest) == 64
