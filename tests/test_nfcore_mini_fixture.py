"""Contract checks for the tiny real nf-core/rnaseq local dataset."""

from __future__ import annotations

import hashlib
from pathlib import Path

from loom.registry.loader import load_pipeline
from loom.registry.paper import load_paper

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "nfcore-rnaseq-mini"


def test_dataset_is_small_and_has_checksums() -> None:
    data_files = sorted((EXAMPLE / "data" / "reads").glob("*.fastq.gz")) + sorted(
        (EXAMPLE / "data" / "reference").glob("*")
    )
    assert len(data_files) == 6
    assert sum(path.stat().st_size for path in data_files) < 15_000_000
    assert (EXAMPLE / "data" / "reference" / "genome.fasta").read_text().startswith(">I")
    checksums = {}
    for line in (EXAMPLE / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, relative = line.split(maxsplit=1)
        checksums[relative.strip()] = digest
    for path in data_files:
        relative = path.relative_to(EXAMPLE).as_posix()
        assert hashlib.sha256(path.read_bytes()).hexdigest() == checksums[relative]


def test_paper_uses_the_real_pipeline_with_local_inputs() -> None:
    paper = load_paper(EXAMPLE / "paper.yaml")
    pipeline = load_pipeline(ROOT / "pipelines" / "rnaseq-de-rice" / "pipeline.yaml")

    assert paper.smoke is True
    assert paper.analysis.pipeline == "rnaseq-de-rice"
    assert paper.analysis.inputs["input"] == "data/samplesheet.absolute.csv"
    assert (EXAMPLE / "data" / "reference" / "genome.fasta").is_file()
    assert (EXAMPLE / "data" / "reference" / "genes.gtf").is_file()
    assert pipeline.passthrough_params is True
    assert pipeline.nextflow.pipeline == "nf-core/rnaseq"
