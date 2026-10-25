# nf-core/rnaseq runbook (laptop-safe)

This runbook records the two real nf-core runs used to validate Loom without
straining an 8 GB M1 / 4 GB Docker VM.

## Prerequisites

- Docker Desktop running with **Docker socket** enabled.
- A Loom worker image built from the current Dockerfile (Nextflow + JVM +
  Docker CLI) and a host-shared checkout. The compose reproduce overlay mounts
  the checkout at the same absolute path on both sides and sets
  `NXF_HOME=${PWD}/.nxhome`, because Nextflow stages module `bin` files
  from `NXF_HOME` into sibling containers; a path only visible inside the
  worker would make Docker fail with `mounts denied`.

## 1. Official test profile

```bash
docker compose -f docker-compose.yml -f docker-compose.reproduce.yml \
  run --rm worker \
  loom reproduce papers/nfcore-rnaseq-smoke/paper.yaml \
  --profile test,docker --timeout 3600
```

The paper caps the run at 2 CPUs / 2 GB and skips optional heavy QC
(BBSplit, StringTie, Qualimap, RSeQC, dupRadar, DESeq2-QC, bigWig). FastQC,
TrimGalore, STAR, Salmon, Picard, featureCounts and MultiQC still run.

## 2. Minimal local real dataset

```bash
python examples/nfcore-rnaseq-mini/prepare_samplesheet.py
docker compose -f docker-compose.yml -f docker-compose.reproduce.yml \
  run --rm worker \
  loom reproduce examples/nfcore-rnaseq-mini/paper.yaml \
  --profile docker --timeout 3600
```

This uses two real paired-end samples from GSE110004 (nf-core test-datasets),
a 229 KB genome and a 200 KB GTF. Optional Java/R-heavy QC is disabled.

## Observed on this machine (2026-10-25)

| Run | Tasks | Peak task RSS | MultiQC | Exit |
|---|---:|---:|---|---:|
| Official test profile | 111 | 1024 MB | yes | 0 |
| Local 2-sample dataset | 45 | 939 MB | yes | 0 |

Nextflow itself stayed around 630–842 MB. The total footprint stayed below the
4 GB Docker VM limit; no OOM or swap thrash was observed.

## Known gaps before calling nf-core production-ready

- Both runs are `smoke: true`. Loom therefore does **not** compute a
  reproducibility verdict or write a Loom report; MultiQC, trace and work dir
  are the evidence. A production nf-core run needs a non-smoke paper with
  expected results, a pinned reference entry and a validated output layout.
- `rnaseq-de-rice` still needs its real expected outputs / DE mapping before a
  verdict can be computed. nf-core/rnaseq alone does not produce the current
  `results/differential/*.tsv` contract.
- The test and mini runs deliberately skip DESeq2-QC and other optional steps;
  production validation should enable them once memory is budgeted.
- The CI `docker` job builds the image but does not run nf-core yet; a nightly
  workflow with the same caps is the next step.

## Why this is laptop-safe

- No full genome, no human index, no full-size FASTQ.
- The largest dataset is ~10 MB on disk.
- CPU is capped at 2 and tasks at 2 GB.
- The observed peak task RSS is ~1 GB; total Docker memory stayed below 2 GB
  including the running Loom stack.
