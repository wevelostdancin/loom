# synthetic-rnaseq

A deliberately tiny, real Nextflow pipeline for exercising Loom on a laptop.

- 12 synthetic transcripts, six samples (3 control / 3 stress), ~10k 35 bp reads;
- QC -> exact-31-mer quantification -> simplified DE table -> HTML report;
- local executor, stdlib Python, no aligner or container per task;
- a pinned synthetic reference from `examples/synthetic-rnaseq/references.yaml`.

The fixture and commands live in [`examples/synthetic-rnaseq/README.md`](../../README.md).
This pipeline is a platform test fixture, not a biological benchmark.

## Why a local `.nf`

The runner accepts a repository-relative local Nextflow script and resolves it
to an absolute path before launching. Nextflow rejects `-revision` for local
scripts, so a local pipeline has no revision argument; the manifest still keeps
an explicit `synthetic-v1` marker for provenance and pre-flight checks.
