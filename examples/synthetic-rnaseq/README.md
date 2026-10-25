# Synthetic RNA-seq platform test

This is a deliberately tiny, deterministic RNA-seq-shaped fixture for testing
Loom end to end. It is **not** a biological benchmark and makes no scientific
claims. The data is 12 synthetic transcripts, six samples (three control and
three stress) and about 10k 35 bp reads.

## What it exercises

- the local Nextflow runner (real Nextflow, no Docker/aligner inside the run);
- the reference registry (a pinned, checksum-verified local reference);
- parameter and samplesheet validation;
- FASTQ QC, exact-k-mer quantification, a simplified DE table and an HTML
  report;
- expected-results parsing, both RNA-seq verdict metrics and the report;
- RO-Crate/provenance finalisation.

## Regenerate the fixture

From the repository root:

```bash
python examples/synthetic-rnaseq/generate_data.py
```

The generator is deterministic and rewrites `references.yaml` with the new
`hash_tree` checksum.

## Pre-flight and real run

Run from the repository root so the local pipeline and reference locator
resolve. Do not use the system references registry for this fixture:

```bash
export LOOM_REGISTRY_PATH=examples/synthetic-rnaseq/registry
export LOOM_REFERENCES_PATH=examples/synthetic-rnaseq/references.yaml
export LOOM_NEXTFLOW_PROFILE=local

loom references --registry "$LOOM_REFERENCES_PATH"
loom reproduce examples/synthetic-rnaseq/paper.yaml --dry-run
loom reproduce examples/synthetic-rnaseq/paper.yaml --profile local
```

The first command should report one pinned reference. The last command runs
the real pipeline, prints the verdict and writes `report.md`,
`reproduction.json` and `ro-crate-metadata.json` under
`examples/synthetic-rnaseq/runs/<session>/<timestamp>-<random>/`.

### Run inside the project image (no host JVM/Nextflow needed)

```bash
docker run --rm -v "$PWD:/workspace" -w /workspace \
  -e LOOM_REGISTRY_PATH=/workspace/examples/synthetic-rnaseq/registry \
  -e LOOM_REFERENCES_PATH=/workspace/examples/synthetic-rnaseq/references.yaml \
  --entrypoint bash loom:ci -lc \
  'PYTHONPATH=/workspace /app/.venv/bin/loom reproduce examples/synthetic-rnaseq/paper.yaml --profile local'
```

The image's Nextflow uses the local executor; no Docker socket is required for
this fixture.

## Expected result

The six genes with a non-zero true effect should be called DE. The pipeline is
expected to reproduce the expected gene set (overlap 1.0) and correlate the
twelve log2FC values well above the 0.9 threshold. The exact numbers depend on
the deterministic fixture but are stable.
