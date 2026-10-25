# qc-fastq

Self-contained FASTQ quality assessment. It requires **no reference** and no
external FastQC/MultiQC installation, so it is the first registry pipeline that
can run on real data before the production references are pinned.

Inputs (analysis.yaml):

    schema_version: 1
    pipeline: qc-fastq
    session: qc-1
    inputs:
      samplesheet: data/samplesheet.csv
    follow_up: null

The samplesheet is a CSV with at least `sample` and `fastq_1` columns.

Outputs under `results/`:

- `qc_summary.json` — top-level metrics consumed by the QC verdict:
  `reads_total`, `q30_fraction`, `per_base_quality`,
  `duplication_rate`, `adapter_contamination`;
- `qc_report.html` — human-readable per-sample table.

Verdicts: `qc_pass`, `qc_warn`, `qc_fail`, `qc_unverifiable`
(category: quality, never mixed with reproducibility).
