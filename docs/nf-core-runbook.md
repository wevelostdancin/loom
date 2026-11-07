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

## Remote execution (Slurm / cloud)

Loom has no dispatcher of its own — remote execution is a Nextflow executor
profile. Two optional deployment settings select it:

| Variable | Effect | Default |
|---|---|---|
| `LOOM_NEXTFLOW_PROFILE` | value of `nextflow -profile` (e.g. `slurm`, `awsbatch`) | unset → `docker`, as before |
| `LOOM_NEXTFLOW_CONFIG` | extra `nextflow.config` with the remote executor profiles, passed as `nextflow -c <file> run ...` | unset → the pipeline's own config |

Every launch becomes `nextflow -c <config> run <pipeline> -profile <profile>
...`. A missing config file aborts the launch before Nextflow starts. A
manifest that pins `nextflow.profile` keeps its pin for that one pipeline
(`loom/registry/loader.py`, `NextflowSpec.profile`).

### Example nextflow.config

```groovy
profiles {
  slurm {
    process.executor = 'slurm'
    process.queue = 'compute'
    process.cpus = 8
    process.memory = '32 GB'
    process.time = '24h'
    executor.queueSize = 20
    executor.submitRateLimit = '10/1min'
  }
  awsbatch {
    process.executor = 'awsbatch'
    process.queue = 'my-batch-queue'
    workDir = 's3://my-bucket/loom-work'
    aws.region = 'eu-central-1'
  }
}
```

Keep the file OUTSIDE the repository (e.g. `/etc/loom/remote.config`) and point
`LOOM_NEXTFLOW_CONFIG` at it. Slurm/SGE/LSF work today: the worker must be able
to run `sbatch` and `LOOM_NEXTFLOW_WORK_DIR` must live on a shared filesystem.
Known limitation: cloud executors that need a cloud work dir (AWS Batch on S3)
are not usable yet — Loom passes its local attempt dir as `-work-dir` and keeps
launch.json / params / trace there.

### Credentials

Secrets never go into `nextflow.config` or the repository. Nextflow picks up
the standard environment variables:

- AWS Batch: `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` (or an instance
  profile), plus `AWS_REGION`.
- Slurm: no Loom-level credentials — the worker host must be a cluster member
  (or reach a submit node over SSH).

Pass them like the other deployment settings: compose loads the gitignored
`.env` through `env_file`, systemd uses `Environment=` / `EnvironmentFile=`
(mode 0600, outside the checkout). Never hardcode keys in `nextflow.config`
and never commit a secrets file.

### Checklist

1. `loom doctor` — the `nextflow` line shows the active profile and config file.
2. `nextflow -c /etc/loom/remote.config config -profile slurm nf-core/rnaseq`
   prints the resolved executor settings (queue, cpus, memory).
3. Start one small run and watch the scheduler (`squeue`); the attempt's
   `runner.log` records the full command line for the audit trail.
