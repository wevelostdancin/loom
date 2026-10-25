# nf-core/rnaseq minimal local dataset

A deliberately tiny **real** nf-core run used as the second platform test after
the official `test` profile.

## Data

- 2 paired-end samples from the public GSE110004 / nf-core test-datasets:
  - `WT_REP1` (SRR6357070)
  - `RAP1_IAA_30M_REP1` (SRR6357076)
- Tiny FASTA + GTF from the pinned nf-core test-datasets commit
  `7f1614baeb0ddf66e60be78c3d9fa55440465ac8`.
- **~9.9 MB total**, 4 FASTQ files (~8.5 MB) and a 229 KB genome.
- The GTF is the same `genes_with_empty_tid.gtf.gz` used by nf-core's own
  test profile.

This is an execution/pipeline integration fixture, not a biological benchmark.

## Prepare and run

```bash
python examples/nfcore-rnaseq-mini/prepare_samplesheet.py
```

The generated samplesheet contains absolute FASTQ paths because Nextflow
resolves samplesheet rows from its launch directory.

Then, from the repository root, using the real `rnaseq-de-rice` manifest:

```bash
loom reproduce examples/nfcore-rnaseq-mini/paper.yaml --profile docker --timeout 3600
```

The run is `smoke: true`, so Loom does not claim a verdict; the point is to
prove the real pipeline on **local** inputs and a **local** reference genome.
For the next step, add a pinned non-smoke `reference` entry, expected results,
and enable DESeq2.

## Resource envelope

The paper caps the run at 2 CPUs and 2 GB. On an 8 GB M1 with a 4 GB Docker VM
this leaves headroom. Optional BBSplit, StringTie, Qualimap, RSeQC, dupRadar,
DESeq2-QC and bigWig steps are disabled. FastQC, trimming, STAR, featureCounts
and MultiQC remain enabled.

## Provenance

The source commit and data URLs are recorded in [paper.yaml](paper.yaml).
Checksums of the downloaded files are in `SHA256SUMS` (regenerate with
`shasum -a 256 data/reads/* data/reference/*`).
