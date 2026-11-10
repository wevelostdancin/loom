"""WP1 tests: selector — deterministic keyword ranking and the HITL shortlist.

Covers the top-3 candidates (keyword scoring, registry-order ties, limit) and
the ``hitl_pending`` structure for the human pipeline choice.
"""

from __future__ import annotations

from pathlib import Path

from loom.registry.index import RegistryIndex
from loom.selector import build_candidates, build_fallback, candidate_details

# --- fixtures -----------------------------------------------------------------

PIPELINE_TEMPLATE = """\
schema_version: 1
name: {name}
version: 1.0.0
description: {description}
analysis_type: {analysis_type}
organism_scope: [Oryza_sativa]
input_types: [{input_types}]
reference_required: false
nextflow:
  pipeline: nf-core/{nf}
  revision: "3.14.0"
thresholds:
{thresholds}
expected_outputs:
  - name: out
    path: results/out.tsv
    format: tsv
"""


def make_registry(tmp_path) -> RegistryIndex:
    """Two-pipeline registry: rnaseq-de-rice and metagenomics-16s."""
    root = tmp_path / "pipelines"
    for name, description, analysis_type, input_types, nf in (
        (
            "rnaseq-de-rice",
            "Differential expression RNA-seq for rice",
            "rnaseq_de",
            "fastq, counts_matrix",
            "rnaseq",
        ),
        (
            "metagenomics-16s",
            "16S rRNA amplicon metagenomics profiling",
            "metagenomics_16s",
            "fastq",
            "ampliseq",
        ),
    ):
        directory = root / name
        directory.mkdir(parents=True)
        (directory / "pipeline.yaml").write_text(
            PIPELINE_TEMPLATE.format(
                name=name,
                description=description,
                analysis_type=analysis_type,
                input_types=input_types,
                nf=nf,
                # Threshold keys must be metrics of this analysis_type (12).
                thresholds=(
                    "  overlap_taxa_genus: 0.8"
                    if analysis_type == "metagenomics_16s"
                    else "  overlap_de_genes: 0.8"
                ),
            ),
            encoding="utf-8",
        )
    return RegistryIndex(root)


# --- unit: fallback -------------------------------------------------------------


class TestFallback:
    def test_candidates_ranked_by_keyword_match(self, tmp_path) -> None:
        index = make_registry(tmp_path)

        candidates = build_candidates("16S metagenomics profiling of fastq reads", index)

        assert candidates[0] == "metagenomics-16s"
        assert "rnaseq-de-rice" in candidates

    def test_candidates_registry_order_on_tie(self, tmp_path) -> None:
        index = make_registry(tmp_path)

        candidates = build_candidates("do the thing with no keywords at all", index)

        # Zero scores everywhere → registry order (entries() sorted by name).
        assert candidates == ["metagenomics-16s", "rnaseq-de-rice"]

    def test_candidates_limit(self, tmp_path) -> None:
        index = make_registry(tmp_path)

        assert build_candidates("fastq task", index, limit=1) == ["metagenomics-16s"]

    def test_build_fallback_structure(self, tmp_path) -> None:
        index = make_registry(tmp_path)
        task = "16S amplicon profiling"

        pending = build_fallback(task, index)

        assert pending["type"] == "pipeline_choice"
        assert set(pending["content"]) == {"candidates", "candidate_details", "task"}
        assert pending["content"]["task"] == task
        assert pending["content"]["candidates"] == build_candidates(task, index)
        assert [detail["name"] for detail in pending["content"]["candidate_details"]] == (
            pending["content"]["candidates"]
        )

    def test_candidate_details_surface_sarek_blockers(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        details = candidate_details(RegistryIndex(repo_root / "pipelines"), ["sarek"])

        assert details[0]["reference_required"] is True
        assert details[0]["verdict_capable"] is False
        assert any("референс" in warning for warning in details[0]["warnings"])
